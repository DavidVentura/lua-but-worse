"""C code generation.

Every function gets a fixed array of owned value slots `r[]` for its locals and temporaries, zeroed (nil) on
entry. Expressions are evaluated into temporaries with one runtime call each; a temporary is released as soon
as the statement or condition that used it is done. Leaving a scope releases the slots and boxes declared in
it, and the function epilogue releases whatever is still held, so every exit path is leak-free by construction.

Parameters that are never assigned are read straight from `args` (borrowed, never released), and numeric for
loops count with raw fixed-point integers.
"""
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import ast
from .fix32 import ARITHMETIC, COMPARISON, Fix32, negate
from .lexer import GLYPH_GLOBALS
from .summaries import UNKNOWN, direct_callee, result_counts, single_result_builtin
from .types import NUM, SCALAR, TypeAnalysis, escaping_functions, infer_summaries, only
from .layout import layout
from .resumable import resumable_functions
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef, Var, is_constant_glyph


class CodegenError(Exception):
    def __init__(self, message: str, line: int):
        super().__init__(f"line {line}: {message}")
        self.line = line


RT_DIR = Path(__file__).resolve().parent.parent / "rt"

# a C local the generator declared, one per line: type, name, array size, initializer
_DECLARATION = re.compile(r"^(rt_value\*|rt_value|rt_closure\*|rt_box\*|int32_t|int64_t|bool|uint16_t)\s+(\w+)(\[[^\]]*\])?(?:\s*=\s*(.*))?;$")
_LOOP_DECLARATION = re.compile(r"^for \((int64_t|int32_t|uint16_t) (\w+) =")
# string and character literals, which renaming must leave alone
_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)\'')


def _split_initializer(init: str) -> list[str]:
    """The items of a `{a, b(c, d), ...}` initializer."""
    assert init.startswith("{") and init.endswith("}"), init
    items, depth, current = [], 0, ""
    for ch in init[1:-1]:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            items.append(current.strip())
            current = ""
            continue
        current += ch
    if current.strip():
        items.append(current.strip())
    return items


def _frame_access(line: str, names: set[str]) -> str:
    """The line with each of the function's locals read through its frame."""
    if line.lstrip().startswith("#line"):
        return line
    pattern = re.compile(r"(?<![\w.>])(" + "|".join(sorted(names, key=len, reverse=True)) + r")\b")
    parts = []
    last = 0
    for m in _LITERAL.finditer(line):
        parts.append(pattern.sub(r"F->\1", line[last:m.start()]))
        parts.append(m.group(0))
        last = m.end()
    parts.append(pattern.sub(r"F->\1", line[last:]))
    return "".join(parts)


def builtin_names(header: Path, macro: str) -> list[str]:
    """Names in an `#define MACRO(X) X(a) X(b) ...` list; the C headers are the single source of truth."""
    text = header.read_text()
    m = re.search(rf"#define\s+{macro}\(X\)((?:[^\n]*\\\n)*[^\n]*)", text)
    if m is None:
        raise ValueError(f"{header} has no {macro}(X) list")
    return re.findall(r"X\((\w+)\)", m.group(1))


ENTRY_POINTS = ("_init", "_update", "_update60", "_draw")
MAX_INLINE_ARGS = 32


@dataclass
class Operand:
    """A value usable as a borrowed input: a C expression of type rt_value, or a C bool for conditions."""
    expr: str
    is_cbool: bool = False
    # a temporary slot this operand owns; it may be moved out of instead of copied
    temp: Optional[int] = None
    # read without taking a reference: valid only until user code runs or the source table changes
    borrowed: bool = False
    # a cart string constant: its index, which is also its string handle (rt_register_cart_strs)
    const_str: Optional[int] = None
    # never a reference (nil, a boolean or a number), so it can be copied without counting
    scalar: bool = False

    def value(self) -> str:
        return f"RT_BOOL_V({self.expr})" if self.is_cbool else self.expr

    def condition(self) -> str:
        return self.expr if self.is_cbool else f"rt_truthy({self.expr})"


@dataclass
class _Scope:
    slots: list[int] = field(default_factory=list)       # owned value slots declared in this scope
    boxes: list[str] = field(default_factory=list)       # box variables declared in this scope
    # temporaries used in this scope that may still hold a value
    dirty_temps: set[int] = field(default_factory=set)
    is_loop: bool = False
    labels: dict[str, str] = field(default_factory=dict)


class FunctionGen:
    def __init__(self, cart: "CartGen", info: FunctionInfo, c_name: str):
        self.cart = cart
        self.info = info
        self.c_name = c_name
        self.lines: list[str] = []
        self.indent = 1
        self.nslots = 0
        self.free_temps: list[int] = []
        self.live_temps: list[int] = []
        self.var_slot: dict[int, int] = {}          # id(Var) -> slot
        self.var_box: dict[int, str] = {}           # id(Var) -> C box variable
        self.var_borrowed: dict[int, str] = {}      # id(Var) -> C expression of a borrowed value
        self.boxes: list[str] = []
        self.scopes: list[_Scope] = []
        self.label_ids = 0
        self.numeric: set[int] = set()              # ids of locals proven to hold only numbers
        self.var_num: dict[int, str] = {}           # id(Var) -> C int32 expression of a numeric local
        self.scalar: set[int] = set()               # ids of other locals that never hold a reference
        self.var_scalar: dict[int, str] = {}        # id(Var) -> C rt_value variable of such a local
        # a function that may yield keeps its state in a heap frame and can re-enter at its suspension points
        self.resumable = id(info) in cart.resumable
        self.resume_points = 0

    # ---- output ----

    def emit(self, line: str):
        self.lines.append("    " * self.indent + line)

    def open(self, line: str):
        self.emit(line + " {")
        self.indent += 1

    def close(self, suffix: str = ""):
        self.indent -= 1
        self.emit("}" + suffix)

    def new_label(self, hint: str) -> str:
        self.label_ids += 1
        return f"L{self.label_ids}_{hint}"

    # ---- slots ----

    def new_slot(self) -> int:
        self.nslots += 1
        return self.nslots - 1

    def temp(self) -> int:
        slot = self.free_temps.pop() if self.free_temps else self.new_slot()
        self.live_temps.append(slot)
        return slot

    def temps_mark(self) -> int:
        return len(self.live_temps)

    def release_temps(self, mark: int):
        """Frees the temporaries allocated since `mark` for reuse.

        Their values are released when the enclosing scope ends rather than now: every write into a slot
        releases what it held, so reusing a temporary can't leak, and one release per temporary per scope is
        far less code than one per statement."""
        while len(self.live_temps) > mark:
            slot = self.live_temps.pop()
            self.scopes[-1].dirty_temps.add(slot)
            self.free_temps.append(slot)

    # ---- scopes ----

    def push_scope(self, is_loop: bool = False) -> _Scope:
        scope = _Scope(is_loop=is_loop)
        self.scopes.append(scope)
        return scope

    def pop_scope(self):
        scope = self.scopes.pop()
        self.release_scope(scope)

    def release_scope(self, scope: _Scope):
        live = set(self.live_temps)
        for slot in sorted(scope.dirty_temps - live):
            self.emit(f"rt_release(&r[{slot}]);")
        for slot in scope.slots:
            self.emit(f"rt_release(&r[{slot}]);")
        for box in scope.boxes:
            self.emit(f"if ({box}) {{ rt_box_decref({box}); {box} = NULL; }}")

    def declare(self, var: Var, initial: Optional[Operand]):
        """Brings a local into scope, initialized from `initial` (nil if None)."""
        if not var.boxed and id(var) in self.scalar:
            # it never holds a reference, so it's a plain C value: nothing to count, nothing to release
            name = f"s{len(self.var_scalar)}"
            self.var_scalar[id(var)] = name
            self.emit(f"rt_value {name} = {initial.value() if initial else 'RT_NIL_V'};")
            return
        if var.boxed:
            box = f"b{len(self.boxes)}"
            self.boxes.append(box)
            self.var_box[id(var)] = box
            self.emit(f"{box} = rt_box_new({initial.value() if initial else 'RT_NIL_V'});")
            self.scopes[-1].boxes.append(box)
            return
        slot = self.new_slot()
        self.var_slot[id(var)] = slot
        self.scopes[-1].slots.append(slot)
        if initial is not None:
            self.store_slot(slot, initial)

    def declare_num(self, var: Var, value: str):
        """Brings a numeric local into scope as a raw fixed-point C variable: no slot, no reference counting."""
        name = f"n{len(self.var_num)}"
        self.var_num[id(var)] = name
        self.emit(f"int32_t {name} = {value};")

    def store_slot(self, slot: int, op: Operand):
        if op.temp is not None and op.temp != slot:
            # take the temporary's reference instead of copying it
            self.emit(f"rt_move(&r[{slot}], r[{op.temp}]); r[{op.temp}] = RT_NIL_V;")
        elif op.temp != slot:
            self.emit(f"rt_store(&r[{slot}], {op.value()});")

    # ---- variable access ----

    def read_var(self, var: Var) -> str:
        if id(var) in self.var_scalar:
            return self.var_scalar[id(var)]
        if id(var) in self.var_num:
            return f"RT_NUM_BITS({self.var_num[id(var)]})"
        if id(var) in self.var_borrowed:
            return self.var_borrowed[id(var)]
        if id(var) in self.var_box:
            return f"{self.var_box[id(var)]}->v"
        if id(var) in self.var_slot:
            return f"r[{self.var_slot[id(var)]}]"
        raise AssertionError(f"local {var.name} has no storage in {self.c_name}")

    def var_lvalue(self, var: Var) -> str:
        if id(var) in self.var_scalar:
            return f"&{self.var_scalar[id(var)]}"
        if id(var) in self.var_box:
            return f"&{self.var_box[id(var)]}->v"
        if id(var) in self.var_slot:
            return f"&r[{self.var_slot[id(var)]}]"
        raise AssertionError(f"local {var.name} is not assignable in {self.c_name}")

    def upvalue_expr(self, index: int, var: Var) -> str:
        return f"self->up[{index}].box->v" if var.boxed else f"self->up[{index}].v"

    # ---- function body ----

    def generate(self) -> list[str]:
        node = self.info.node
        params = list(self.info.params)
        body = node.body if node is not None else self.cart.chunk
        self.types = TypeAnalysis(self.cart.res, self.cart.is_builtin, self.cart.type_summaries,
                                  self.cart.known_globals).analyze(
            body, lambda stmt: self.cart.res.declarations[id(stmt)], params,
            self.cart.type_summaries.params.get(id(self.info)))
        self.numeric = self.types.numeric_vars()
        self.scalar = self.types.scalar_vars()
        self.push_scope()
        for i, var in enumerate(params):
            arg = f"(nargs > {i} ? args[{i}] : RT_NIL_V)"
            if id(var) in self.numeric:
                # every caller passes a number here, so it's there and needs no check
                self.declare_num(var, f"args[{i}].num.bits")
            elif not var.boxed and id(var) in self.scalar:
                self.declare(var, Operand(arg))
            elif not var.reassigned and not var.boxed:
                self.var_borrowed[id(var)] = f"p{i}"
                self.emit(f"rt_value p{i} = {arg};")
            else:
                self.declare(var, Operand(arg))
        self.block_stmts(body)
        # falling off the end returns no values, which the caller's result slots must reflect
        self.emit("rt_return(out, nout, NULL, 0);")
        self.emit("goto exit;")
        self.indent -= 1
        self.emit("exit:")
        self.indent += 1
        # every value or box still held is released on the way out, whichever path got here
        self.emit(f"for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_release(&r[i]);")
        for box in self.boxes:
            self.emit(f"if ({box}) rt_box_decref({box});")
        self.scopes.pop()

        header = [f"static void {self.c_name}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {{"]
        if node is not None and node.name:
            header[0] = f"// {node.name} (line {node.line})\n" + header[0]
        if self.resumable:
            if node is not None and node.is_vararg:
                raise CodegenError("a function with ... can't yield: its varargs wouldn't survive a resume", node.line)
            return self.resumable_function(header)
        prologue = [f"    rt_value r[{max(self.nslots, 1)}] = {{0}};"]
        prologue += [f"    rt_box* {box} = NULL;" for box in self.boxes]
        prologue += ["    (void)self; (void)out; (void)nout; (void)args; (void)nargs;"]
        return header + prologue + self.lines + ["    return;", "}"]

    def resumable_function(self, header: list[str]) -> list[str]:
        """The function with every C local moved into a heap frame, so it can return at a suspension point and
        later re-enter there with all its state; its slots and boxes are what the frame owns."""
        frame = f"{self.c_name}_frame"
        fields = [f"rt_value r[{max(self.nslots, 1)}];"] + [f"rt_box* {box};" for box in self.boxes]
        names = {"r", *self.boxes}
        exit_at = self.lines.index("exit:") if "exit:" in self.lines else len(self.lines)
        body = []
        for i, line in enumerate(self.lines):
            stripped = line.strip()
            m = _DECLARATION.match(stripped) if i < exit_at else None
            loop = _LOOP_DECLARATION.match(stripped) if i < exit_at else None
            if m:
                ctype, name, dims, init = m.groups()
                names.add(name)
                fields.append(f"{ctype} {name}{dims or ''};")
                indent = line[:len(line) - len(stripped)]
                if init is None:
                    continue
                if dims:
                    items = _split_initializer(init)
                    body += [f"{indent}{name}[{k}] = {item};" for k, item in enumerate(items)]
                else:
                    body.append(f"{indent}{name} = {init};")
                continue
            if loop:
                ctype, name = loop.groups()
                names.add(name)
                fields.append(f"{ctype} {name};")
                line = line.replace(f"for ({ctype} {name} =", f"for ({name} =", 1)
            body.append(line)
        body = [_frame_access(line, names) for line in body]

        out = [f"typedef struct {{", "    rt_frame base;"] + [f"    {f}" for f in fields] + [f"}} {frame};", ""]
        out += [f"static void {self.c_name}_release(rt_frame* frame) {{",
                f"    {frame}* F = ({frame}*)frame;",
                f"    for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_release(&F->r[i]);"]
        out += [f"    if (F->{box}) rt_box_decref(F->{box});" for box in self.boxes]
        out += ["}", ""]
        prologue = [f"    {frame}* F = rt_frame_enter(sizeof({frame}), {self.c_name}, self, {self.c_name}_release);",
                    "    (void)self; (void)out; (void)nout; (void)args; (void)nargs;",
                    "    if (F->base.resumed) {",
                    "        F->base.resumed = false;",
                    "        switch (F->base.resume_at) {"]
        prologue += [f"            case {k}: goto resume_{k};" for k in range(1, self.resume_points + 1)]
        prologue += ["        }", "    }"]
        return out + header + prologue + body + ["    rt_frame_leave(F);", "    return;", "}"]

    # ---- statements ----

    def block(self, block: ast.Block, is_loop: bool = False):
        self.push_scope(is_loop)
        self.block_stmts(block)
        self.pop_scope()

    def block_stmts(self, block: ast.Block):
        scope = self.scopes[-1]
        for stmt in block.stmts:
            if isinstance(stmt, ast.Label):
                scope.labels[stmt.name] = self.new_label("lbl")
        for stmt in block.stmts:
            self.stmt(stmt)

    def stmt(self, s: ast.Stmt):
        mark = self.temps_mark()
        # debuggers and sanitizer backtraces then point at the cart's Lua source
        self.lines.append(f'#line {s.line} "{self.cart.source_name}"')
        match s:
            case ast.Local(_, _, values):
                vars_ = self.cart.res.declarations[id(s)]
                if any(id(v) in self.numeric for v in vars_):
                    self.local_with_numbers(vars_, values)
                else:
                    ops = self.expr_list(values, len(vars_))
                    for var, op in zip(vars_, ops):
                        self.declare(var, op)
            case ast.LocalFunction(_, _, func):
                (var,) = self.cart.res.declarations[id(s)]
                # declared before the closure is created, so the function can capture itself
                self.declare(var, None)
                op = self.function_expr(func)
                if var.boxed:
                    self.emit(f"rt_store(&{self.var_box[id(var)]}->v, {op.value()});")
                else:
                    self.store_slot(self.var_slot[id(var)], op)
            case ast.Assign(_, targets, values):
                self.assign(targets, values)
            case ast.CompoundAssign(_, target, op, value):
                self.compound_assign(target, op, value)
            case ast.CallStmt(_, call):
                self.call(call, "NULL", "0")
            case ast.Do(_, body):
                self.block(body)
            case ast.While(_, cond, body):
                self.open("for (;;)")
                c = self.condition(cond)
                self.emit(f"if (!({c})) break;")
                self.block(body, is_loop=True)
                self.close()
            case ast.Repeat(_, body, cond):
                self.open("for (;;)")
                self.push_scope(is_loop=True)
                self.block_stmts(body)
                c = self.condition(cond)
                # the body's locals are visible in the condition, so release them after it
                done = self.new_label("until")
                self.emit(f"bool {done} = {c};")
                self.pop_scope()
                self.emit(f"if ({done}) break;")
                self.close()
            case ast.If(_, clauses, orelse):
                self.if_stmt(list(clauses), orelse)
            case ast.NumericFor():
                self.numeric_for(s)
            case ast.GenericFor():
                self.generic_for(s)
            case ast.Return(_, values):
                self.return_stmt(values)
            case ast.Break():
                for scope in reversed(self.scopes):
                    self.release_scope(scope)
                    if scope.is_loop:
                        break
                self.emit("break;")
            case ast.Goto(_, label):
                target = self.cart.res.goto_targets[id(s)]
                for scope in reversed(self.scopes):
                    if label in scope.labels:
                        self.emit(f"goto {scope.labels[label]};")
                        break
                    self.release_scope(scope)
                else:
                    raise CodegenError(f"no label '{label}'", s.line)
            case ast.Label(_, name):
                self.indent -= 1
                self.emit(f"{self.scopes[-1].labels[name]}:;")
                self.indent += 1
            case _:
                raise AssertionError(f"unhandled statement {s!r}")
        self.release_temps(mark)

    def local_with_numbers(self, vars_, values):
        # a numeric local always has its own value expression: the analysis rules out nil and expansions
        pending = []
        for i, v in enumerate(values):
            if i < len(vars_) and id(vars_[i]) in self.numeric:
                tmp = self.new_label("v")
                self.emit(f"int32_t {tmp} = {self.num(v)};")
                pending.append(("num", tmp))
            elif i < len(vars_):
                pending.append(("val", self.hold_owned(self.expr(v))))
            else:
                self.expr(v)
        for i, var in enumerate(vars_):
            if i >= len(pending):
                self.declare(var, None)
            elif pending[i][0] == "num":
                self.declare_num(var, pending[i][1])
            else:
                slot = pending[i][1]
                self.declare(var, Operand(f"r[{slot}]", temp=slot))

    def if_stmt(self, clauses, orelse):
        cond, body = clauses[0]
        c = self.condition(cond)
        self.open(f"if ({c})")
        self.block(body)
        if len(clauses) == 1 and orelse is None:
            self.close()
            return
        self.close(" else {")
        self.indent += 1
        if len(clauses) > 1:
            self.if_stmt(clauses[1:], orelse)
        else:
            self.block(orelse)
        self.close()

    def condition(self, e: ast.Expr) -> str:
        """Evaluates e into a C bool variable, releasing the temporaries it needed."""
        inner = e.expr if isinstance(e, ast.Paren) else e
        if isinstance(inner, ast.BinOp) and inner.op in ("and", "or"):
            # as a condition only truthiness matters, so short-circuit on C bools without materializing values
            c = self.new_label("c")
            self.emit(f"bool {c} = {self.condition(inner.left)};")
            self.open(f"if ({c if inner.op == 'and' else '!' + c})")
            self.emit(f"{c} = {self.condition(inner.right)};")
            self.close()
            return c
        if isinstance(inner, ast.UnOp) and inner.op == "not":
            return f"!({self.condition(inner.operand)})"
        mark = self.temps_mark()
        op = self.expr(e)
        if op.is_cbool and mark == self.temps_mark():
            return op.condition()
        c = self.new_label("c")
        self.emit(f"bool {c} = {op.condition()};")
        self.release_temps(mark)
        return c

    def numeric_target(self, target: ast.Expr) -> Optional[str]:
        if isinstance(target, ast.Name):
            binding = self.cart.res.binding(target)
            if isinstance(binding, LocalRef) and id(binding.var) in self.var_num:
                return self.var_num[id(binding.var)]
        return None

    def assign(self, targets, values):
        if len(targets) == 1 and self.numeric_target(targets[0]):
            self.emit(f"{self.numeric_target(targets[0])} = {self.num(values[0])};")
            for extra in values[1:]:
                self.expr(extra)
            return
        if len(targets) == 1:
            ops = self.expr_list(values, 1)
            self.store_target(targets[0], ops[0])
            return
        if any(self.numeric_target(t) for t in targets):
            # numbers computed into C temporaries first, as Lua evaluates every value before assigning
            lvalues = [self.prepare_target(t, values) for t in targets]
            computed = []
            for i, t in enumerate(targets):
                if i >= len(values):
                    computed.append(Operand("RT_NIL_V"))
                elif self.numeric_target(t):
                    tmp = self.new_label("v")
                    self.emit(f"int32_t {tmp} = {self.num(values[i])};")
                    computed.append(tmp)
                else:
                    slot = self.hold_owned(self.expr(values[i]))
                    computed.append(Operand(f"r[{slot}]", temp=slot))
            for extra in values[len(targets):]:
                self.expr(extra)
            for t, lv, c in zip(targets, lvalues, computed):
                if isinstance(c, str):
                    self.emit(f"{self.numeric_target(t)} = {c};")
                else:
                    self.store_prepared(lv, c)
            return
        # Lua evaluates every value before assigning any target
        lvalues = [self.prepare_target(t, values) for t in targets]
        ops = self.expr_list(values, len(targets))
        held = []
        for op in ops:
            if op.temp is None:
                slot = self.temp()
                self.emit(f"rt_store(&r[{slot}], {op.value()});")
                op = Operand(f"r[{slot}]", temp=slot)
            held.append(op)
        for lv, op in zip(lvalues, held):
            self.store_prepared(lv, op)

    def prepare_target(self, target: ast.Expr, values):
        """Evaluates the table and key of an index target ahead of the assignment."""
        if isinstance(target, ast.Index):
            obj = self.hold(self.expr(target.obj), [target.key, *values])
            return ("index", obj, self.hold(self.expr(target.key), values))
        return ("name", target)

    def hold(self, op: Operand, later=None) -> Operand:
        """Keeps op valid while the `later` expressions are evaluated (None: assume they may run any code).

        Only globals and boxed variables can be reassigned by other code; locals, parameters, constants and
        copied upvalues can't change while an expression is evaluated, as Lua has no assignment expressions."""
        mutable = op.borrowed or op.expr.startswith("G[") or "->v" in op.expr and "self->up" not in op.expr or ".box->v" in op.expr
        if op.temp is not None or op.is_cbool or not mutable:
            return op
        if later is not None and all(self.is_pure(e) for e in later):
            return op
        if op.scalar:
            # no reference to keep: a plain copy holds it
            v = self.new_label("h")
            self.emit(f"rt_value {v} = {op.expr};")
            return Operand(v)
        slot = self.temp()
        self.emit(f"rt_store(&r[{slot}], {op.expr});")
        return Operand(f"r[{slot}]", temp=slot)

    @staticmethod
    def is_pure(e: ast.Expr) -> bool:
        """Evaluating e can't run user code (calls, metamethods), so it can't reassign any variable."""
        match e:
            case ast.Nil() | ast.Bool() | ast.Number() | ast.String() | ast.Vararg() | ast.Name() | ast.Function():
                return True
            case ast.Paren(_, inner):
                return FunctionGen.is_pure(inner)
        return False

    def site(self, key: Operand) -> Optional[int]:
        """A numbered access site for a constant string key, which is how fields are read and set: the runtime
        finds its key and cache from the number (rt_register_sites), so the site passes nothing else."""
        if key.const_str is None:
            return None
        self.cart.site_keys.append(key.const_str)
        return len(self.cart.site_keys) - 1

    def get(self, obj: Operand, key: Operand) -> str:
        site = self.site(key)
        return f"rt_get_site({obj.value()}, {site})" if site is not None else f"rt_get({obj.value()}, {key.value()})"

    def setindex(self, obj: Operand, key: Operand, value: Operand):
        site = self.site(key)
        if site is not None:
            self.emit(f"rt_setindex_site({obj.value()}, {site}, {value.value()});")
        else:
            self.emit(f"rt_setindex({obj.value()}, {key.value()}, {value.value()});")

    def store_prepared(self, lv, op: Operand):
        if lv[0] == "index":
            self.setindex(lv[1], lv[2], op)
        else:
            self.store_target(lv[1], op)

    def store_target(self, target: ast.Expr, op: Operand):
        if isinstance(target, ast.Index):
            obj = self.expr(target.obj)
            key = self.expr(target.key)
            self.setindex(obj, key, op)
            return
        binding = self.cart.res.binding(target)
        match binding:
            case LocalRef(var):
                if id(var) in self.var_scalar:
                    self.emit(f"{self.var_scalar[id(var)]} = {op.value()};")
                elif id(var) in self.var_slot:
                    self.store_slot(self.var_slot[id(var)], op)
                else:
                    self.emit(f"rt_store({self.var_lvalue(var)}, {op.value()});")
            case UpvalueRef(var, index):
                # only boxed captures are ever assigned
                assert var.boxed, f"assignment to unboxed upvalue {var.name}"
                self.emit(f"rt_store(&self->up[{index}].box->v, {op.value()});")
            case EnvRef(env, name):
                self.setindex(self.env_operand(env), self.env_key(name), op)
            case GlobalRef("_ENV"):
                raise CodegenError("assigning the global _ENV isn't supported; declare a local _ENV instead", target.line)
            case GlobalRef(name) if only(self.cart.type_summaries.globals.get(name, 0), SCALAR):
                # it never holds a reference, so neither the old value nor the new one is counted
                self.emit(f"G[{self.cart.global_index(name)}] = {op.value()};")
            case GlobalRef(name):
                gi = self.cart.global_index(name)
                if op.temp is not None:
                    self.emit(f"rt_move(&G[{gi}], r[{op.temp}]); r[{op.temp}] = RT_NIL_V;")
                else:
                    self.emit(f"rt_store(&G[{gi}], {op.value()});")

    def compound_assign(self, target: ast.Expr, op: str, value: ast.Expr):
        if self.numeric_target(target):
            self.emit(f"{self.numeric_target(target)} = {self.num(ast.BinOp(value.line, op, target, value))};")
            return
        if isinstance(target, ast.Index):
            obj = self.hold(self.expr(target.obj))
            key = self.hold(self.expr(target.key))
            current = self.temp()
            self.emit(f"rt_store(&r[{current}], {self.get(obj, key)});")
            result = self.binop(op, Operand(f"r[{current}]", temp=current), self.expr(value), value.line)
            self.setindex(obj, key, result)
            return
        current = self.expr(target)
        result = self.binop(op, current, self.expr(value), value.line)
        self.store_target(target, result)

    def numeric_for(self, s: ast.NumericFor):
        (var,) = self.cart.res.declarations[id(s)]
        bounds = []
        for e, name in ((s.start, "start"), (s.stop, "limit"), (s.step, "step")):
            if e is None:
                bounds.append("0x10000")
                continue
            label = self.new_label(name)
            if self.is_num(e):
                self.emit(f"int32_t {label} = {self.num(e)};")
            else:
                op = self.expr(e)
                self.emit(f"int32_t {label} = rt_tonumber_arith({op.value()}, \"'for' {name}\").bits;")
            bounds.append(label)
        start, limit, step = bounds
        i = self.new_label("i")
        # 64-bit counter: stepping past a limit near the edge of the 16.16 range must not wrap around
        self.open(f"for (int64_t {i} = {start}; {step} > 0 ? {i} <= {limit} : {i} >= {limit}; {i} += {step})")
        self.push_scope(is_loop=True)
        number = f"RT_NUM_BITS((int32_t){i})"
        if not var.reassigned and not var.boxed:
            # numbers hold no references, so the loop variable needs no slot
            self.var_borrowed[id(var)] = number
            self.var_num[id(var)] = f"((int32_t){i})"
        elif id(var) in self.numeric:
            self.declare_num(var, f"(int32_t){i}")
        else:
            self.declare(var, Operand(number))
        self.block(s.body)
        self.pop_scope()
        self.close()

    def generic_for(self, s: ast.GenericFor):
        vars_ = self.cart.res.declarations[id(s)]
        f, state, control = (self.hold_owned(op) for op in self.expr_list(s.exprs, 3))
        self.open("for (;;)")
        self.push_scope(is_loop=True)
        results = [self.new_slot() for _ in vars_]
        # the iterator writes into consecutive slots
        for a, b in zip(results, results[1:]):
            assert b == a + 1
        self.scopes[-1].slots.extend(results)
        args = self.new_label("it")
        self.emit(f"rt_value {args}[2] = {{r[{state}], r[{control}]}};")
        self.emit(f"rt_call(&r[{results[0]}], {len(results)}, r[{f}], {args}, 2);")
        self.emit(f"if (r[{results[0]}].tag == RT_NIL) {{ {' '.join(f'rt_release(&r[{x}]);' for x in results)} break; }}")
        self.emit(f"rt_store(&r[{control}], r[{results[0]}]);")
        for var, slot in zip(vars_, results):
            if var.boxed:
                self.declare(var, Operand(f"r[{slot}]"))
            else:
                self.var_slot[id(var)] = slot
        self.block(s.body)
        self.pop_scope()
        self.close()

    def hold_owned(self, op: Operand) -> int:
        """A slot owning op's value, kept until the enclosing statement's temporaries are released."""
        if op.temp is not None:
            return op.temp
        slot = self.temp()
        self.emit(f"rt_store(&r[{slot}], {op.value()});")
        return slot

    def return_stmt(self, values):
        if len(values) == 1 and isinstance(values[0], (ast.Call, ast.MethodCall)):
            # a tail call writes straight into our caller's result slots
            self.call(values[0], "out", "nout")
        elif values and self.fixed_results(values[-1]) != UNKNOWN:
            # a trailing call known to return n values gives just those: nothing to expand
            ops = [self.hold(self.expr(v), values[i + 1:]) for i, v in enumerate(values[:-1])]
            ops += self.call_into_temps(values[-1], self.fixed_results(values[-1]))
            arr = self.new_label("ret")
            self.emit(f"rt_value {arr}[{max(len(ops), 1)}] = {{{', '.join(o.value() for o in ops) or 'RT_NIL_V'}}};")
            self.emit(f"rt_return(out, nout, {arr}, {len(ops)});")
        elif values and isinstance(values[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
            ops = [self.hold(self.expr(v), values[i + 1:]) for i, v in enumerate(values[:-1])]
            arr, count = self.expand_last(ops, values[-1])
            self.emit(f"rt_return(out, nout, {arr}, {count});")
            self.release_expanded(arr, len(ops), count)
        else:
            ops = [self.expr(v) for v in values]
            if ops:
                arr = self.new_label("ret")
                self.emit(f"rt_value {arr}[{len(ops)}] = {{{', '.join(o.value() for o in ops)}}};")
                self.emit(f"rt_return(out, nout, {arr}, {len(ops)});")
            else:
                self.emit("rt_return(out, nout, NULL, 0);")
        self.emit("goto exit;")

    # ---- expressions ----

    def expr_list(self, exprs, want: int) -> list[Operand]:
        """Exactly `want` operands; a call or vararg in last position supplies the missing values."""
        if not exprs:
            return [Operand("RT_NIL_V") for _ in range(want)]
        ops = [self.expr(e) for e in exprs[:-1]]
        last = exprs[-1]
        missing = want - len(ops)
        if missing > 1 and isinstance(last, (ast.Call, ast.MethodCall)):
            ops += self.call_into_temps(last, missing)
        elif missing > 1 and isinstance(last, ast.Vararg):
            base = len(self.info.params)
            for k in range(missing):
                ops.append(Operand(f"(nargs > {base + k} ? args[{base + k}] : RT_NIL_V)"))
        else:
            ops.append(self.expr(last))
        ops = ops[:want] if want else ops
        while len(ops) < want:
            ops.append(Operand("RT_NIL_V"))
        return ops

    def call_into_temps(self, call: ast.Expr, n: int) -> list[Operand]:
        """The call's first n results, in temporaries; none, with the call run for its effects, when n is 0."""
        if n == 0:
            self.call(call, "NULL", "0")
            return []
        slots = [self.temp() for _ in range(n)]
        for a, b in zip(slots, slots[1:]):
            if b != a + 1:
                # temporaries reused from the free list aren't contiguous; take fresh ones
                slots = self.contiguous_temps(n)
                break
        self.call(call, f"&r[{slots[0]}]", str(n))
        return [Operand(f"r[{x}]", temp=x) for x in slots]

    def contiguous_temps(self, n: int) -> list[int]:
        slots = [self.new_slot() for _ in range(n)]
        self.live_temps.extend(slots)
        return slots

    def expr(self, e: ast.Expr) -> Operand:
        match e:
            case ast.Nil():
                return Operand("RT_NIL_V")
            case ast.Bool(_, v):
                return Operand("RT_TRUE_V" if v else "RT_FALSE_V")
            case ast.Number(_, bits):
                return Operand(self.number(bits))
            case ast.String(_, value):
                index = self.cart.const_str(value)
                return Operand(f"RT_STR_V({index})", const_str=index)
            case ast.Vararg():
                base = len(self.info.params)
                return Operand(f"(nargs > {base} ? args[{base}] : RT_NIL_V)")
            case ast.Name(_, name):
                return self.name(e)
            case ast.Index(_, obj, key):
                o = self.hold(self.expr(obj), [key])
                k = self.expr(key)
                v = self.new_label("v")
                self.emit(f"rt_value {v} = {self.get(o, k)};")
                return Operand(v, borrowed=True, scalar=self.types.is_scalar(e))
            case ast.Call() | ast.MethodCall():
                slot = self.temp()
                self.call(e, f"&r[{slot}]", "1")
                return Operand(f"r[{slot}]", temp=slot)
            case ast.Function():
                return self.function_expr(e)
            case ast.Table():
                return self.table(e)
            case ast.BinOp(_, op, left, right):
                return self.binop_expr(e)
            case ast.UnOp(_, op, operand):
                return self.unop(e)
            case ast.Paren(_, inner):
                return self.expr(inner)
        raise AssertionError(f"unhandled expression {e!r}")

    def number(self, bits: int) -> str:
        if bits & 0xFFFF == 0 and -32768 <= bits >> 16 < 32768:
            return f"RT_INT({bits >> 16})"
        return f"RT_NUM_BITS(0x{bits & 0xFFFFFFFF:08x})"

    def name(self, e: ast.Name) -> Operand:
        binding = self.cart.res.binding(e)
        match binding:
            case LocalRef(var):
                return Operand(self.read_var(var))
            case UpvalueRef(var, index):
                return Operand(self.upvalue_expr(index, var))
            case EnvRef(env, name):
                v = self.new_label("v")
                self.emit(f"rt_value {v} = {self.get(self.env_operand(env), self.env_key(name))};")
                return Operand(v, borrowed=True)
            case GlobalRef("_ENV"):
                return Operand("ENV")
            case GlobalRef(name) if name in self.cart.type_summaries.globals:
                return Operand(f"G[{self.cart.global_index(name)}]",
                               scalar=only(self.cart.type_summaries.globals[name], SCALAR))
            case GlobalRef(name):
                if is_constant_glyph(self.cart.res, name):
                    return Operand(self.number(GLYPH_GLOBALS[name] << 16))
                if self.cart.is_builtin(name):
                    slot = self.temp()
                    self.emit(f"rt_closure_static(&r[{slot}], {self.cart.builtin_wrapper(name)}, &{self.cart.builtin_wrapper(name)}_cache);")
                    return Operand(f"r[{slot}]", temp=slot)
                return Operand(f"G[{self.cart.global_index(name)}]")
        raise AssertionError(f"unhandled binding {binding!r}")

    def env_operand(self, env) -> Operand:
        match env:
            case LocalRef(var):
                return Operand(self.read_var(var))
            case UpvalueRef(var, index):
                return Operand(self.upvalue_expr(index, var))
        raise AssertionError(f"unhandled _ENV binding {env!r}")

    def env_key(self, name: str) -> Operand:
        index = self.cart.const_str(name.encode())
        return Operand(f"RT_STR_V({index})", const_str=index)

    def call(self, e, out: str, nout: str):
        if isinstance(e, ast.MethodCall):
            # the method is user code: it could drop the last other reference to its receiver or arguments
            obj = self.hold(self.expr(e.obj))
            name = f"RT_STR_V({self.cart.const_str(e.method.encode())})"
            arr, count, fixed = self.args(e.args, owned=True)
            if self.resumable:
                self.suspension_point(f"rt_rmethod_call({out}, {nout}, {obj.value()}, {name}, {arr}, {count})")
            else:
                self.emit(f"rt_method_call({out}, {nout}, {obj.value()}, {name}, {arr}, {count});")
            self.release_expanded(arr, fixed, count)
            return
        callee = None
        if isinstance(e.func, ast.Name):
            binding = self.cart.res.binding(e.func)
            if isinstance(binding, GlobalRef) and binding.name == "yield" and self.cart.is_builtin("yield"):
                # the analysis made every function that calls yield resumable
                assert self.resumable
                arr, count, fixed = self.args(e.args)
                self.suspension_point(f"rt_yield_point({out}, {nout}, {arr}, {count})")
                self.release_expanded(arr, fixed, count)
                return
            if isinstance(binding, GlobalRef) and self.cart.is_builtin(binding.name):
                callee = self.cart.builtin_symbol(binding.name)
            elif isinstance(binding, GlobalRef) and binding.name in self.cart.known_globals:
                info = self.cart.known_globals[binding.name]
                arr, count, fixed = self.args(e.args, owned=True)
                # a direct call within the cart: no global lookup, and no trip through rt_call in the firmware
                self_arg = f"rt_closure_get(G[{self.cart.global_index(binding.name)}])" if info.upvalues else "NULL"
                if id(info) in self.cart.resumable:
                    assert self.resumable
                    self.suspension_point(f"rt_rcall_static({self.cart.function_name(info)}, {self_arg}, {out}, {nout}, {arr}, {count})")
                else:
                    self.emit(f"{self.cart.function_name(info)}({self_arg}, {out}, {nout}, {arr}, {count});")
                self.release_expanded(arr, fixed, count)
                return
        # a Lua function could reassign the variable holding itself or its arguments, so those are owned;
        # builtins and console functions run no user code that could, and take their arguments borrowed
        f = None if callee else self.hold(self.expr(e.func))
        arr, count, fixed = self.args(e.args, owned=callee is None)
        if callee:
            self.emit(f"{callee}({out}, {nout}, {arr}, {count});")
        elif self.resumable:
            self.suspension_point(f"rt_rcall({out}, {nout}, {f.value()}, {arr}, {count})")
        else:
            self.emit(f"rt_call({out}, {nout}, {f.value()}, {arr}, {count});")
        self.release_expanded(arr, fixed, count)

    def suspension_point(self, call: str):
        """A call that may suspend this function: it then records where to resume and returns; resuming jumps
        back here and makes the call again, which re-enters the suspended callee instead of starting it."""
        self.resume_points += 1
        k = self.resume_points
        # the empty statement lets the label precede a declaration
        self.lines.append(f"resume_{k}:;")
        self.emit(f"if ({call}) {{ F->base.resume_at = {k}; return; }}")

    def args(self, args, owned: bool = False) -> tuple[str, str, Optional[int]]:
        """A C array of argument values, its length, and where expanded values start (None if nothing expanded).

        A trailing call or vararg expands into the array, and the array owns those values. With `owned`, every
        argument that could otherwise change during the call is copied into a temporary first."""
        if not args:
            return "NULL", "0", None
        results = self.fixed_results(args[-1])
        if results != UNKNOWN:
            # a trailing call known to return n values adds just those: nothing to expand
            ops = [self.hold(self.expr(a), None if owned else args[i + 1:]) for i, a in enumerate(args[:-1])]
            ops += self.call_into_temps(args[-1], results)
            arr = self.new_label("a")
            self.emit(f"rt_value {arr}[{max(len(ops), 1)}] = {{{', '.join(o.value() for o in ops) or 'RT_NIL_V'}}};")
            return arr, str(len(ops)), None
        if isinstance(args[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
            # each argument must stay valid while the later ones are evaluated
            ops = [self.hold(self.expr(a), None if owned else args[i + 1:]) for i, a in enumerate(args[:-1])]
            arr, count = self.expand_last(ops, args[-1])
            return arr, count, len(ops)
        ops = []
        for i, a in enumerate(args):
            ops.append(self.hold(self.expr(a), None if owned else args[i + 1:]))
        arr = self.new_label("a")
        self.emit(f"rt_value {arr}[{len(ops)}] = {{{', '.join(o.value() for o in ops)}}};")
        return arr, str(len(ops)), None

    def fixed_results(self, e: ast.Expr) -> int:
        """How many values a call always gives, or UNKNOWN: from the summary of a function the cart calls
        directly, or for builtins that always return one."""
        return self.cart.call_result_count(e)

    def expand_last(self, ops: list[Operand], last: ast.Expr) -> tuple[str, str]:
        """An array of ops followed by every value of `last`; the expanded values are owned by the array.

        The ops are written after `last` runs, so they must already be held against it. The array is
        `<arr>_in` on the stack when the values fit, else on the heap; release_expanded frees either."""
        arr = self.new_label("x")
        count = self.new_label("n")
        fixed = len(ops)
        self.emit(f"rt_value {arr}_in[{fixed} + RT_EXPAND_INLINE];")
        self.emit(f"uint16_t {count};")
        if isinstance(last, ast.Vararg):
            base = len(self.info.params)
            self.emit(f"rt_value* {arr} = rt_expand_values({arr}_in, {fixed}, nargs > {base} ? args + {base} : NULL, "
                      f"nargs > {base} ? nargs - {base} : 0, &{count});")
        else:
            self.call(last, "NULL", "RT_MULTRET")
            # take the results out of the shared buffer before anything else can overwrite it
            self.emit(f"rt_value* {arr} = rt_expand_results({arr}_in, {fixed}, &{count});")
        for i, o in enumerate(ops):
            self.emit(f"{arr}[{i}] = {o.value()};")
        return arr, count

    def release_expanded(self, arr: str, fixed: Optional[int], count: str):
        if fixed is None:
            return
        self.emit(f"rt_expand_end({arr}, {arr}_in, {fixed}, {count});")

    def function_expr(self, node: ast.Function) -> Operand:
        info = self.cart.res.function(node)
        c_name = self.cart.function_name(info)
        slot = self.temp()
        if not info.upvalues:
            self.emit(f"rt_closure_static(&r[{slot}], {c_name}, &{c_name}_cache);")
            return Operand(f"r[{slot}]", temp=slot)
        boxed_mask = sum(1 << i for i, v in enumerate(info.upvalues) if v.boxed)
        if len(info.upvalues) > 32:
            raise CodegenError("a closure captures more than 32 variables", node.line)
        self.emit(f"rt_move(&r[{slot}], rt_closure_new({c_name}, {len(info.upvalues)}, 0x{boxed_mask:x}u));")
        c = self.new_label("cl")
        self.emit(f"rt_closure* {c} = rt_closure_get(r[{slot}]);")
        for i, var in enumerate(info.upvalues):
            if var.func is self.info:
                if var.boxed:
                    box = self.var_box[id(var)]
                    self.emit(f"rt_box_incref({box}); {c}->up[{i}].box = {box};")
                else:
                    value = self.read_var(var)
                    self.emit(f"{c}->up[{i}].v = {value}; rt_incref({value});")
            else:
                j = self.info.upvalues.index(var)
                if var.boxed:
                    self.emit(f"rt_box_incref(self->up[{j}].box); {c}->up[{i}].box = self->up[{j}].box;")
                else:
                    self.emit(f"{c}->up[{i}].v = self->up[{j}].v; rt_incref(self->up[{j}].v);")
        return Operand(f"r[{slot}]", temp=slot)

    def table(self, e: ast.Table) -> Operand:
        keys = [f.key.value for f in e.fields if isinstance(f.key, ast.String)]
        if keys and len(keys) == len(e.fields) and len(set(keys)) == len(keys) and len(keys) <= 192:
            return self.table_from_layout(e, keys)
        positional = [f for f in e.fields if f.key is None]
        keyed = len(e.fields) - len(positional)
        slot = self.temp()
        self.emit(f"rt_move(&r[{slot}], rt_table_new({len(positional)}, {keyed}));")
        t = f"r[{slot}]"
        n = 0
        for i, f in enumerate(e.fields):
            if f.key is not None:
                mark = self.temps_mark()
                k = self.expr(f.key)
                v = self.expr(f.value)
                self.emit(f"rt_rawset({t}, {k.value()}, {v.value()});")
                self.release_temps(mark)
                continue
            is_last = i == len(e.fields) - 1
            results = self.fixed_results(f.value) if is_last else UNKNOWN
            if results != UNKNOWN and results != 1:
                # a trailing call known to return n values adds exactly those elements
                for op in self.call_into_temps(f.value, results):
                    n += 1
                    self.emit(f"rt_rawset({t}, RT_INT({n}), {op.value()});")
                continue
            n += 1
            if is_last and results != 1 and isinstance(f.value, (ast.Call, ast.MethodCall, ast.Vararg)):
                arr, count = self.expand_last([], f.value)
                self.emit(f"rt_table_setlist({t}, {n}, {arr}, {count});")
                self.release_expanded(arr, 0, count)
                continue
            mark = self.temps_mark()
            v = self.expr(f.value)
            self.emit(f"rt_rawset({t}, RT_INT({n}), {v.value()});")
            self.release_temps(mark)
        return Operand(t, temp=slot)

    def table_from_layout(self, e: ast.Table, keys: list[bytes]) -> Operand:
        """A constructor of only constant string keys: the compiler already knows each key's slot, so the table
        is built by placing keys and values there, with no hashing or probing."""
        kidx = [self.cart.const_str(k) for k in keys]
        cap, slots = layout(kidx)
        n = len(self.cart.layouts)
        self.cart.layouts += [
            f"static const uint8_t LS{n}[] = {{{', '.join(map(str, slots))}}};",
            f"static const uint16_t LK{n}[] = {{{', '.join(map(str, kidx))}}};",
            f"static const rt_layout LAYOUT{n} = {{{cap}, {len(keys)}, LS{n}, LK{n}}};",
        ]
        # each value must stay valid while the later ones are evaluated
        values = [f.value for f in e.fields]
        ops = [self.hold(self.expr(v), values[i + 1:]) for i, v in enumerate(values)]
        arr = self.new_label("a")
        self.emit(f"rt_value {arr}[{len(ops)}] = {{{', '.join(o.value() for o in ops)}}};")
        slot = self.temp()
        self.emit(f"rt_move(&r[{slot}], rt_table_from_layout(&LAYOUT{n}, K, {arr}));")
        return Operand(f"r[{slot}]", temp=slot)

    def fold(self, e: ast.Expr) -> Optional[ast.Expr]:
        """Constant-folds number and string literal operations."""
        if isinstance(e, ast.Paren):
            inner = self.fold(e.expr)
            return inner if inner is not None else None
        if isinstance(e, (ast.Number, ast.String, ast.Bool, ast.Nil)):
            return e
        if isinstance(e, ast.UnOp) and e.op == "-":
            x = self.fold(e.operand)
            if isinstance(x, ast.Number):
                return ast.Number(e.line, negate(Fix32(x.bits)).bits)
        if isinstance(e, ast.BinOp):
            a, b = self.fold(e.left), self.fold(e.right)
            if isinstance(a, ast.Number) and isinstance(b, ast.Number):
                if e.op in ARITHMETIC and not (e.op in ("/", "%", "\\") and b.bits == 0):
                    return ast.Number(e.line, ARITHMETIC[e.op](Fix32(a.bits), Fix32(b.bits)).bits)
                if e.op in COMPARISON:
                    return ast.Bool(e.line, COMPARISON[e.op](Fix32(a.bits), Fix32(b.bits)))
            if e.op == ".." and isinstance(a, ast.String) and isinstance(b, ast.String):
                return ast.String(e.line, a.value + b.value)
        if isinstance(e, ast.Name):
            binding = self.cart.res.binding(e)
            if isinstance(binding, GlobalRef) and is_constant_glyph(self.cart.res, binding.name):
                return ast.Number(e.line, GLYPH_GLOBALS[binding.name] << 16)
        return None

    def is_num(self, e: ast.Expr) -> bool:
        return self.types.is_num(e)

    def num(self, e: ast.Expr, op: str = "arith") -> str:
        """A C int32 expression with the fixed-point bits of e, which must be provably numeric or, as an operand
        of `op`, something arithmetic turns into a number or an error (nil, a boolean, a string)."""
        folded = self.fold(e)
        if isinstance(folded, ast.Number):
            return f"((int32_t)0x{folded.bits & 0xFFFFFFFF:08x})"
        match e:
            case ast.Paren(_, inner):
                return self.num(inner, op)
            case ast.Name():
                binding = self.cart.res.binding(e)
                if isinstance(binding, LocalRef) and id(binding.var) in self.var_num:
                    return self.var_num[id(binding.var)]
            case ast.UnOp(_, "-", operand):
                return f"rt_nneg({self.num(operand, '-')})"
            case ast.BinOp(_, bop, left, right) if bop in ("+", "-", "*"):
                a = self.num(left, bop)
                b = self.num(right, bop)
                return f"rt_n{ {'+': 'add', '-': 'sub', '*': 'mul'}[bop] }({a}, {b})"
            case ast.BinOp(_, bop, left, right) if bop in ("/", "%", "\\", "^"):
                op = bop
                a = self.num(left, bop)
                b = self.num(right, bop)
                code = "\\\\" if op == "\\" else op
                return f"rt_narith('{code}', {a}, {b})"
        # bitwise operators and numeric builtins go through the runtime, whose result is known to be a number
        value = self.expr(e)
        if not only(self.types.type_of(e), NUM):
            # nil, a boolean or a string: arithmetic converts it or raises Lua's error, after checking once
            op_name = op.replace("\\", "\\\\")
            return f"rt_tonumber_arith({value.value()}, \"{op_name}\").bits"
        if value.expr.startswith("G["):
            # read where Lua reads it: a call later in the expression could change the global
            v = self.new_label("g")
            self.emit(f"int32_t {v} = {value.value()}.num.bits;")
            return v
        return f"{value.value()}.num.bits"

    def binop_expr(self, e: ast.BinOp) -> Operand:
        folded = self.fold(e)
        if folded is not None and not isinstance(folded, ast.BinOp):
            return self.expr(folded)
        if e.op in ("+", "-", "*", "/", "%", "\\", "^") and self.is_num(e):
            return Operand(f"RT_NUM_BITS({self.num(e)})")
        if e.op in ("<", "<=", ">", ">=", "==", "~=", "!=") and self.is_num(e.left) and self.is_num(e.right):
            a = self.num(e.left)
            b = self.num(e.right)
            c_op = "!=" if e.op in ("~=", "!=") else e.op
            return Operand(f"({a} {c_op} {b})", is_cbool=True)
        if e.op in ("and", "or"):
            return self.logical(e)
        if e.op == "..":
            parts = []
            self.flatten_concat(e, parts)
            ops = [self.hold(self.expr(p), parts[i + 1:]) for i, p in enumerate(parts)]
            arr = self.new_label("cat")
            self.emit(f"rt_value {arr}[{len(ops)}] = {{{', '.join(o.value() for o in ops)}}};")
            slot = self.temp()
            self.emit(f"rt_concat(&r[{slot}], {arr}, {len(ops)});")
            return Operand(f"r[{slot}]", temp=slot)
        left = self.hold(self.expr(e.left), [e.right])
        right = self.expr(e.right)
        return self.binop(e.op, left, right, e.line)

    def flatten_concat(self, e: ast.Expr, parts: list):
        folded = self.fold(e)
        if folded is not None and not isinstance(folded, ast.BinOp):
            parts.append(folded)
            return
        if isinstance(e, ast.BinOp) and e.op == "..":
            self.flatten_concat(e.left, parts)
            self.flatten_concat(e.right, parts)
            return
        parts.append(e)

    def binop(self, op: str, left: Operand, right: Operand, line: int) -> Operand:
        a, b = left.value(), right.value()
        if op in ("==", "~=", "!="):
            eq = f"rt_eq_fast({a}, {b})"
            return Operand(eq if op == "==" else f"!{eq}", is_cbool=True)
        if op in ("<", "<="):
            return Operand(f"rt_{'lt' if op == '<' else 'le'}_fast({a}, {b})", is_cbool=True)
        if op in (">", ">="):
            return Operand(f"rt_{'lt' if op == '>' else 'le'}_fast({b}, {a})", is_cbool=True)
        slot = self.temp()
        out = f"&r[{slot}]"
        if op == "+":
            self.emit(f"rt_add({out}, {a}, {b});")
        elif op == "-":
            self.emit(f"rt_sub({out}, {a}, {b});")
        elif op in ("*", "/", "%", "^", "\\"):
            self.emit(f"rt_arith({out}, '{op if op != chr(92) else chr(92) * 2}', {a}, {b});")
        elif op in ("&", "|", "^^", "<<", ">>", ">>>", "<<>", ">><"):
            code = {"&": "&", "|": "|", "^^": "^", "<<": "<", ">>": ">", ">>>": "l", "<<>": "L", ">><": "R"}[op]
            self.emit(f"rt_bitop({out}, '{code}', {a}, {b});")
        elif op == "..":
            self.emit(f"rt_concat({out}, (rt_value[2]){{{a}, {b}}}, 2);")
        else:
            raise CodegenError(f"unsupported operator '{op}'", line)
        return Operand(f"r[{slot}]", temp=slot)

    def logical(self, e: ast.BinOp) -> Operand:
        if self.types.is_scalar(e):
            # whichever side it gives, it's no reference: a plain C value, nothing to count or release
            v = self.new_label("v")
            left = self.expr(e.left)
            self.emit(f"rt_value {v} = {left.value()};")
            self.open(f"if ({'' if e.op == 'and' else '!'}rt_truthy({v}))")
            mark = self.temps_mark()
            right = self.expr(e.right)
            self.emit(f"{v} = {right.value()};")
            self.release_temps(mark)
            self.close()
            return Operand(v)
        slot = self.temp()
        left = self.expr(e.left)
        self.emit(f"rt_store(&r[{slot}], {left.value()});")
        test = f"rt_truthy(r[{slot}])" if e.op == "and" else f"!rt_truthy(r[{slot}])"
        self.open(f"if ({test})")
        mark = self.temps_mark()
        right = self.expr(e.right)
        self.emit(f"rt_store(&r[{slot}], {right.value()});")
        self.release_temps(mark)
        self.close()
        return Operand(f"r[{slot}]", temp=slot)

    def unop(self, e: ast.UnOp) -> Operand:
        folded = self.fold(e)
        if folded is not None:
            return self.expr(folded)
        if e.op == "-" and self.is_num(e.operand):
            return Operand(f"RT_NUM_BITS({self.num(e)})")
        x = self.expr(e.operand)
        if e.op == "not":
            return Operand(f"!({x.condition()})", is_cbool=True)
        slot = self.temp()
        out = f"&r[{slot}]"
        if e.op == "-":
            self.emit(f"rt_unm({out}, {x.value()});")
        elif e.op == "#":
            self.emit(f"rt_len({out}, {x.value()});")
        elif e.op == "~":
            self.emit(f"rt_bnot({out}, {x.value()});")
        elif e.op in ("@", "%", "$"):
            size = {"@": 1, "%": 2, "$": 4}[e.op]
            self.emit(f"rt_peek_op({out}, {size}, {x.value()});")
        else:
            raise CodegenError(f"unsupported unary operator '{e.op}'", e.line)
        return Operand(f"r[{slot}]", temp=slot)


class CartGen:
    def __init__(self, chunk: ast.Block, res: Resolution, builtins: dict[str, str], extra_headers: list[str],
                 source_name: str, test_hooks: bool):
        self.chunk = chunk
        self.test_hooks = test_hooks
        self.source_name = source_name
        self.extra_headers = extra_headers
        self.res = res
        self.builtins = builtins            # pico-8 name -> C symbol
        self.consts: dict[bytes, int] = {}
        self.globals: dict[str, int] = {}
        self.function_names: dict[int, str] = {}
        self.used_wrappers: set[str] = set()
        self.site_keys: list[int] = []      # access sites with a constant string key: each one's key, by site
        self.layouts: list[str] = []        # file-scope definitions of constructor layouts
        self.functions_out: list[list[str]] = []
        defined = self.defined_once()
        self.known_globals = self.find_known_globals(defined)
        # the global _ENV is a table only for carts that name it
        self.uses_env = any(isinstance(b, GlobalRef) and b.name == "_ENV" for b in res.bindings.values())
        self.resumable = resumable_functions(res, self.function_bodies(), self.known_globals, self.is_builtin)
        self.result_counts = result_counts(res, self.function_bodies(), self.known_globals, self.is_builtin)
        escaping = escaping_functions(res, chunk, self.known_globals, ENTRY_POINTS, self.uses_env)
        self.type_summaries = infer_summaries(res, self.function_bodies(), self.known_globals, self.is_builtin,
                                              escaping, self.call_result_count, chunk, self.uses_env,
                                              defined.get("_init"))

    def defined_once(self) -> dict[str, FunctionInfo]:
        """Globals whose only assignment is a top-level `function name()`: they always hold that function, once
        it's defined."""
        assignments: dict[str, int] = {}

        def count(node):
            if isinstance(node, (list, tuple)):
                for x in node:
                    count(x)
                return
            if isinstance(node, (ast.Assign, ast.CompoundAssign)):
                for t in (node.targets if isinstance(node, ast.Assign) else (node.target,)):
                    if isinstance(t, ast.Name) and isinstance(self.res.binding(t), GlobalRef):
                        assignments[t.name] = assignments.get(t.name, 0) + 1
            if hasattr(node, "__dataclass_fields__"):
                for f in node.__dataclass_fields__:
                    count(getattr(node, f))

        count(self.chunk.stmts)
        defined = {}
        for stmt in self.chunk.stmts:
            if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and len(stmt.values) == 1):
                continue
            target, value = stmt.targets[0], stmt.values[0]
            if isinstance(target, ast.Name) and isinstance(value, ast.Function) \
                    and assignments.get(target.name) == 1 and target.name not in self.builtins:
                defined[target.name] = self.res.function(value)
        return defined

    def find_known_globals(self, defined: dict[str, FunctionInfo]) -> dict[str, FunctionInfo]:
        """The functions defined once (defined_once) that the cart calls directly by name.

        A call that runs before the definition would find nil in pico-8; calling the function directly instead
        only differs for carts that error."""
        # only functions something calls directly gain from a direct entry; others would just carry a wrapper
        direct_calls: set[str] = set()

        def calls(node):
            if isinstance(node, (list, tuple)):
                for x in node:
                    calls(x)
                return
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and isinstance(self.res.binding(node.func), GlobalRef):
                direct_calls.add(node.func.name)
            if hasattr(node, "__dataclass_fields__"):
                for f in node.__dataclass_fields__:
                    calls(getattr(node, f))

        calls(self.chunk.stmts)
        return {name: info for name, info in defined.items() if name in direct_calls}

    def const_str(self, value: bytes) -> int:
        if value not in self.consts:
            self.consts[value] = len(self.consts)
        return self.consts[value]

    def global_index(self, name: str) -> int:
        if name not in self.globals:
            self.globals[name] = len(self.globals)
        return self.globals[name]

    def call_result_count(self, e: ast.Expr) -> int:
        """How many values a call always gives, or UNKNOWN (summaries.UNKNOWN)."""
        callee = direct_callee(self.res, e, self.known_globals)
        if callee is not None:
            return self.result_counts[id(callee)]
        return 1 if single_result_builtin(self.res, e, self.is_builtin) else UNKNOWN

    def is_builtin(self, name: str) -> bool:
        # a cart may define its own function under a builtin's name
        return name in self.builtins and name not in self.res.assigned_globals

    def builtin_symbol(self, name: str) -> str:
        return self.builtins[name]

    def builtin_wrapper(self, name: str) -> str:
        self.used_wrappers.add(name)
        return f"bw_{self.global_safe(name)}"

    @staticmethod
    def global_safe(name: str) -> str:
        return "".join(c if c.isalnum() or c == "_" else f"_{ord(c):x}" for c in name)

    def function_bodies(self) -> list[tuple[FunctionInfo, ast.Block]]:
        bodies = []
        pending = [self.res.main]
        while pending:
            info = pending.pop()
            bodies.append((info, info.node.body if info.node is not None else self.chunk))
            pending.extend(info.children)
        return bodies

    def function_name(self, info: FunctionInfo) -> str:
        key = id(info)
        if key not in self.function_names:
            base = info.node.name if info.node is not None and info.node.name else "anon"
            self.function_names[key] = f"f{len(self.function_names)}_{self.global_safe(base.replace('.', '_').replace(':', '_'))}"
        return self.function_names[key]

    def generate(self, entry_c_name: str) -> str:
        bodies = []
        pending = [self.res.main]
        main_name = "cart_main"
        self.function_names[id(self.res.main)] = main_name
        while pending:
            info = pending.pop()
            gen = FunctionGen(self, info, self.function_name(info))
            bodies.append(gen.generate())
            pending.extend(info.children)
        # before the constants are counted: the _ENV table names every global by a cart string
        env_lines = self.env_support() if self.uses_env else []
        # before the declarations are written: the entry code may need builtin wrappers too
        entry_lines = self.entry_points(entry_c_name, len(self.consts))

        out = ["// generated by lbw; do not edit", "#include <string.h>", "#include \"rt.h\"", "#include \"builtins.h\""] + [f"#include \"{h}\"" for h in self.extra_headers] + [""]
        consts = sorted(self.consts.items(), key=lambda kv: kv[1])
        out.append(f"static uint16_t K[{max(len(consts), 1)}];")
        out.append(f"static rt_value G[{max(len(self.globals), 1)}];")
        if self.uses_env:
            # the global _ENV as a table, and the globals only ever named through it
            out.append("static rt_value ENV, ENV_REST;")
        out.append(f"static rt_icache IC[{max(len(self.site_keys), 1)}] = {{{', '.join(f'{{.key = {k}}}' for k in self.site_keys) or '{0}'}}};")
        out += self.layouts
        out.append(f"static const rt_const_str K_SRC[{max(len(consts), 1)}] = {{")
        for value, _ in consts:
            out.append(f"    {{{self.c_string(value)}, {len(value)}}},")
        if not consts:
            out.append("    {\"\", 0},")
        out.append("};")
        for info_id, name in self.function_names.items():
            out.append(f"static void {name}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);")
            out.append(f"static uint32_t {name}_cache;")
        for name in sorted(self.used_wrappers):
            w = f"bw_{self.global_safe(name)}"
            out.append(f"static uint32_t {w}_cache;")
            out.append(f"static void {w}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {{ (void)self; {self.builtins[name]}(out, nout, args, nargs); }}")
        out.append("")
        for body in bodies:
            out.extend(body)
            out.append("")
        out.extend(env_lines)
        out.extend(entry_lines)
        return "\n".join(out) + "\n"

    def env_support(self) -> list[str]:
        """The global _ENV: a table whose metamethods reach the globals' slots by name.

        The compiler resolved globals to slots, so _ENV maps each cart string that names one to its slot.
        Builtins the cart calls directly and global functions it calls without a lookup can be read but not
        replaced, since those calls wouldn't see the new value; names the cart never uses as globals live in
        a table of their own."""
        for name in list(self.globals):
            self.const_str(name.encode())
        index_key = self.const_str(b"__index")
        newindex_key = self.const_str(b"__newindex")
        entries = {}
        for name, gi in self.globals.items():
            kind = "ENV_FIXED" if name in self.known_globals else "ENV_SLOT"
            entries[self.consts[name.encode()]] = f"{{{kind}, {gi}}}"
        # names can be built at runtime (forlorn splits them out of strings), so every builtin is reachable
        builtins = sorted(n for n in self.builtins if n not in self.globals and self.is_builtin(n))
        for name in builtins:
            self.const_str(name.encode())
        for i, name in enumerate(builtins):
            entries[self.consts[name.encode()]] = f"{{ENV_BUILTIN, {i}}}"
        wrappers = [self.builtin_wrapper(n) for n in builtins]
        lines = [
            "enum { ENV_NONE, ENV_SLOT, ENV_FIXED, ENV_BUILTIN };",
            "typedef struct { uint8_t kind; uint16_t index; } env_name;",
            f"static const env_name ENV_NAMES[{len(self.consts)}] = {{",
        ] + [f"    [{k}] = {v}," for k, v in sorted(entries.items())] + [
            "};",
            f"static const rt_fn ENV_BUILTIN_FN[{max(len(wrappers), 1)}] = {{{', '.join(wrappers) or 'NULL'}}};",
            f"static uint32_t* const ENV_BUILTIN_CACHE[{max(len(wrappers), 1)}] = {{{', '.join(f'&{w}_cache' for w in wrappers) or 'NULL'}}};",
            "static uint32_t env_index_cache, env_newindex_cache;",
            "",
            "// cart strings are handles 0..K-1, so a key's handle finds its entry",
            "static env_name env_name_of(rt_value key) {",
            "    if (key.tag != RT_STR || key.idx >= sizeof(ENV_NAMES) / sizeof(ENV_NAMES[0])) return (env_name){ENV_NONE, 0};",
            "    return ENV_NAMES[key.idx];",
            "}",
            "",
            "static void env_index(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {",
            "    env_name n = env_name_of(args[1]);",
            "    if (n.kind == ENV_SLOT || n.kind == ENV_FIXED) {",
            "        rt_return(out, nout, &G[n.index], 1);",
            "        return;",
            "    }",
            "    rt_value v = RT_NIL_V;",
            "    if (n.kind == ENV_BUILTIN) {",
            "        rt_closure_static(&v, ENV_BUILTIN_FN[n.index], ENV_BUILTIN_CACHE[n.index]);",
            "    } else {",
            "        rt_rawget(&v, ENV_REST, args[1]);",
            "    }",
            "    rt_return(out, nout, &v, 1);",
            "    rt_release(&v);",
            "}",
            "",
            "static void env_newindex(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {",
            "    env_name n = env_name_of(args[1]);",
            "    if (n.kind == ENV_FIXED || n.kind == ENV_BUILTIN) {",
            '        rt_error("_ENV: %.*s is called directly by the compiled cart and can\'t be replaced", rt_str_len(args[1]), rt_str_data(args[1]));',
            "    }",
            "    if (n.kind == ENV_SLOT) {",
            "        rt_store(&G[n.index], args[2]);",
            "    } else {",
            "        rt_rawset(ENV_REST, args[1], args[2]);",
            "    }",
            "    rt_return(out, nout, NULL, 0);",
            "}",
            "",
            "// after a restart the runtime is fresh, so the old tables are already gone",
            "static void env_init(void) {",
            "    ENV_REST = rt_table_new(0, 0);",
            "    ENV = rt_table_new(0, 0);",
            "    rt_value meta = rt_table_new(0, 2);",
            "    rt_value f = RT_NIL_V;",
            "    rt_closure_static(&f, env_index, &env_index_cache);",
            f"    rt_rawset(meta, RT_STR_V({index_key}), f);",
            "    rt_closure_static(&f, env_newindex, &env_newindex_cache);",
            f"    rt_rawset(meta, RT_STR_V({newindex_key}), f);",
            "    rt_release(&f);",
            "    rt_setmetatable(ENV, meta);",
            "    rt_release(&meta);",
            "}",
            "",
        ]
        return lines

    def entry_points(self, entry_c_name: str, nconsts: int) -> list[str]:
        # a cart that redefines a builtin reads the original first (`_pal = pal`), so the global starts as it;
        # built first, since naming a wrapper is what makes it one the reset below must clear
        seeding = [
            f"    rt_closure_static(&G[{gi}], {self.builtin_wrapper(name)}, &{self.builtin_wrapper(name)}_cache);"
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]) if name in self.builtins
        ]
        lines = [
            "static void run_main(void) {",
            # a restarted cart runs again from nothing: the runtime was reset, so these point at freed objects
            "    memset(G, 0, sizeof(G));",
            # the sites keep their keys; only what they found is forgotten
            f"    for (uint16_t i = 0; i < {max(len(self.site_keys), 1)}; i++) IC[i].cap = 0;",
        ] + [f"    {name}_cache = 0;" for name in self.function_names.values()
        ] + [f"    {w}_cache = 0;" for w in sorted(f"bw_{self.global_safe(n)}" for n in self.used_wrappers)
        ] + (["    env_index_cache = 0;", "    env_newindex_cache = 0;"] if self.uses_env else []) + [
            f"    rt_register_cart_strs(K_SRC, {nconsts}, K);",
            "    rt_register_sites(IC);",
        ] + (["    env_init();"] if self.uses_env else []) + seeding + [
            "    cart_main(NULL, NULL, 0, NULL, 0);",
            "}",
            "",
            "// the engine calls these by index: 0=_init 1=_update 2=_update60 3=_draw",
            "static rt_value* entry_global(uint8_t entry) {",
            "    switch (entry) {",
        ]
        for i, name in enumerate(ENTRY_POINTS):
            if name in self.globals:
                lines.append(f"        case {i}: return &G[{self.globals[name]}];")
        lines += [
            "    }",
            "    return NULL;",
            "}",
            "",
            "static bool has_entry(uint8_t entry) {",
            "    rt_value* g = entry_global(entry);",
            "    return g != NULL && g->tag != RT_NIL;",
            "}",
            "",
            "static void call_entry(uint8_t entry) {",
            "    rt_value* g = entry_global(entry);",
            "    rt_value f = RT_NIL_V;",
            "    // the cart may replace the function while it runs",
            "    rt_store(&f, *g);",
            "    rt_call(NULL, 0, f, NULL, 0);",
            "    rt_release(&f);",
            "}",
            "",
        ]
        if self.test_hooks:
            # tests call main() by name; carts on the console only need the entry points
            lines.append("static void call_global(const char* name) {")
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]):
                if name.isidentifier():
                    lines.append(f"    if (strcmp(name, \"{name}\") == 0) {{ rt_value f = RT_NIL_V; rt_store(&f, G[{gi}]); rt_call(NULL, 0, f, NULL, 0); rt_release(&f); return; }}")
            lines += ["    rt_error(\"no global function '%s'\", name);", "}", ""]
        lines += [
            "#include \"cart.h\"",
            f"const rt_cart* {entry_c_name}(void) {{",
            f"    static const rt_cart cart = {{run_main, has_entry, call_entry, {'call_global' if self.test_hooks else 'NULL'}}};",
            "    return &cart;",
            "}",
        ]
        return lines

    @staticmethod
    def c_string(value: bytes) -> str:
        out = '"'
        for b in value:
            if b == ord('"'):
                out += '\\"'
            elif b == ord("\\"):
                out += "\\\\"
            elif 32 <= b < 127 and b != ord("?"):
                out += chr(b)
            else:
                # octal escapes, which unlike \x stop after three digits
                out += f"\\{b:03o}"
        return out + '"'


def generate(chunk: ast.Block, res: Resolution, builtins: dict[str, str], extra_headers: list[str],
             entry_c_name: str = "cart_exports", source_name: str = "cart.lua", test_hooks: bool = False) -> str:
    return CartGen(chunk, res, builtins, extra_headers, source_name, test_hooks).generate(entry_c_name)
