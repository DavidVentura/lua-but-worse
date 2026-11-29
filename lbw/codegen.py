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
from .resolve import FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef, Var, is_constant_glyph


class CodegenError(Exception):
    def __init__(self, message: str, line: int):
        super().__init__(f"line {line}: {message}")
        self.line = line


RT_DIR = Path(__file__).resolve().parent.parent / "rt"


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

    def value(self) -> str:
        return f"RT_BOOL_V({self.expr})" if self.is_cbool else self.expr

    def condition(self) -> str:
        return self.expr if self.is_cbool else f"rt_truthy({self.expr})"


@dataclass
class _Scope:
    slots: list[int] = field(default_factory=list)       # owned value slots declared in this scope
    boxes: list[str] = field(default_factory=list)       # box variables declared in this scope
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
        """Releases the temporaries allocated since `mark`; their values are no longer referenced."""
        while len(self.live_temps) > mark:
            slot = self.live_temps.pop()
            self.emit(f"rt_release(&r[{slot}]);")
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
        for slot in scope.slots:
            self.emit(f"rt_release(&r[{slot}]);")
        for box in scope.boxes:
            self.emit(f"if ({box}) {{ rt_box_decref({box}); {box} = NULL; }}")

    def declare(self, var: Var, initial: Optional[Operand]):
        """Brings a local into scope, initialized from `initial` (nil if None)."""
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

    def store_slot(self, slot: int, op: Operand):
        if op.temp is not None and op.temp != slot:
            # take the temporary's reference instead of copying it
            self.emit(f"rt_move(&r[{slot}], r[{op.temp}]); r[{op.temp}] = RT_NIL_V;")
        elif op.temp != slot:
            self.emit(f"rt_store(&r[{slot}], {op.value()});")

    # ---- variable access ----

    def read_var(self, var: Var) -> str:
        if id(var) in self.var_borrowed:
            return self.var_borrowed[id(var)]
        if id(var) in self.var_box:
            return f"{self.var_box[id(var)]}->v"
        if id(var) in self.var_slot:
            return f"r[{self.var_slot[id(var)]}]"
        raise AssertionError(f"local {var.name} has no storage in {self.c_name}")

    def var_lvalue(self, var: Var) -> str:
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
        self.push_scope()
        for i, var in enumerate(params):
            arg = f"(nargs > {i} ? args[{i}] : RT_NIL_V)"
            if not var.reassigned and not var.boxed:
                self.var_borrowed[id(var)] = f"p{i}"
                self.emit(f"rt_value p{i} = {arg};")
            else:
                self.declare(var, Operand(arg))
        body = node.body if node is not None else self.cart.chunk
        self.block_stmts(body)
        self.emit("goto exit;")
        self.indent -= 1
        self.emit("exit:")
        self.indent += 1
        # every value or box still held is released on the way out, whichever path got here
        self.emit(f"for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_release(&r[i]);")
        for box in self.boxes:
            self.emit(f"if ({box}) rt_box_decref({box});")
        self.scopes.pop()

        header = [f"static void {self.c_name}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint8_t nargs) {{"]
        if node is not None and node.name:
            header[0] = f"// {node.name} (line {node.line})\n" + header[0]
        prologue = [f"    rt_value r[{max(self.nslots, 1)}] = {{0}};"]
        prologue += [f"    rt_box* {box} = NULL;" for box in self.boxes]
        prologue += ["    (void)self; (void)out; (void)nout; (void)args; (void)nargs;"]
        return header + prologue + self.lines + ["    return;", "}"]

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
        mark = self.temps_mark()
        op = self.expr(e)
        if op.is_cbool and mark == self.temps_mark():
            return op.condition()
        c = self.new_label("c")
        self.emit(f"bool {c} = {op.condition()};")
        self.release_temps(mark)
        return c

    def assign(self, targets, values):
        if len(targets) == 1:
            ops = self.expr_list(values, 1)
            self.store_target(targets[0], ops[0])
            return
        # Lua evaluates every value before assigning any target
        lvalues = [self.prepare_target(t) for t in targets]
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

    def prepare_target(self, target: ast.Expr):
        """Evaluates the table and key of an index target ahead of the assignment."""
        if isinstance(target, ast.Index):
            return ("index", self.hold(self.expr(target.obj)), self.hold(self.expr(target.key)))
        return ("name", target)

    def hold(self, op: Operand) -> Operand:
        # a later expression could reassign the variable an operand refers to, so keep our own reference
        # constants, borrowed parameters and copied upvalues can't change underneath us
        if op.temp is not None or op.is_cbool or op.expr.startswith("RT_") or re.fullmatch(r"p\d+|self->up\[\d+\]\.v", op.expr):
            return op
        slot = self.temp()
        self.emit(f"rt_store(&r[{slot}], {op.expr});")
        return Operand(f"r[{slot}]", temp=slot)

    def store_prepared(self, lv, op: Operand):
        if lv[0] == "index":
            self.emit(f"rt_setindex({lv[1].value()}, {lv[2].value()}, {op.value()});")
        else:
            self.store_target(lv[1], op)

    def store_target(self, target: ast.Expr, op: Operand):
        if isinstance(target, ast.Index):
            obj = self.expr(target.obj)
            key = self.expr(target.key)
            self.emit(f"rt_setindex({obj.value()}, {key.value()}, {op.value()});")
            return
        binding = self.cart.res.binding(target)
        match binding:
            case LocalRef(var):
                if id(var) in self.var_slot:
                    self.store_slot(self.var_slot[id(var)], op)
                else:
                    self.emit(f"rt_store({self.var_lvalue(var)}, {op.value()});")
            case UpvalueRef(var, index):
                # only boxed captures are ever assigned
                assert var.boxed, f"assignment to unboxed upvalue {var.name}"
                self.emit(f"rt_store(&self->up[{index}].box->v, {op.value()});")
            case GlobalRef(name):
                gi = self.cart.global_index(name)
                if op.temp is not None:
                    self.emit(f"rt_move(&G[{gi}], r[{op.temp}]); r[{op.temp}] = RT_NIL_V;")
                else:
                    self.emit(f"rt_store(&G[{gi}], {op.value()});")

    def compound_assign(self, target: ast.Expr, op: str, value: ast.Expr):
        if isinstance(target, ast.Index):
            obj = self.hold(self.expr(target.obj))
            key = self.hold(self.expr(target.key))
            current = self.temp()
            self.emit(f"rt_index(&r[{current}], {obj.value()}, {key.value()});")
            result = self.binop(op, Operand(f"r[{current}]", temp=current), self.expr(value), value.line)
            self.emit(f"rt_setindex({obj.value()}, {key.value()}, {result.value()});")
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
            op = self.expr(e)
            label = self.new_label(name)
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
        elif values and isinstance(values[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
            ops = [self.expr(v) for v in values[:-1]]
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
            first = None
            slots = [self.temp() for _ in range(missing)]
            for a, b in zip(slots, slots[1:]):
                if b != a + 1:
                    # temporaries reused from the free list aren't contiguous; take fresh ones
                    slots = self.contiguous_temps(missing)
                    break
            self.call(last, f"&r[{slots[0]}]", str(missing))
            ops += [Operand(f"r[{x}]", temp=x) for x in slots]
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
                return Operand(f"RT_STR_V(K[{self.cart.const_str(value)}])")
            case ast.Vararg():
                base = len(self.info.params)
                return Operand(f"(nargs > {base} ? args[{base}] : RT_NIL_V)")
            case ast.Name(_, name):
                return self.name(e)
            case ast.Index(_, obj, key):
                o = self.expr(obj)
                k = self.expr(key)
                slot = self.temp()
                self.emit(f"rt_index(&r[{slot}], {o.value()}, {k.value()});")
                return Operand(f"r[{slot}]", temp=slot)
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
            case GlobalRef(name):
                if is_constant_glyph(self.cart.res, name):
                    return Operand(self.number(GLYPH_GLOBALS[name] << 16))
                if self.cart.is_builtin(name):
                    slot = self.temp()
                    self.emit(f"rt_closure_static(&r[{slot}], {self.cart.builtin_wrapper(name)}, &{self.cart.builtin_wrapper(name)}_cache);")
                    return Operand(f"r[{slot}]", temp=slot)
                return Operand(f"G[{self.cart.global_index(name)}]")
        raise AssertionError(f"unhandled binding {binding!r}")

    def call(self, e, out: str, nout: str):
        if isinstance(e, ast.MethodCall):
            obj = self.hold(self.expr(e.obj))
            name = f"RT_STR_V(K[{self.cart.const_str(e.method.encode())}])"
            arr, count, fixed = self.args(e.args)
            self.emit(f"rt_method_call({out}, {nout}, {obj.value()}, {name}, {arr}, {count});")
            self.release_expanded(arr, fixed, count)
            return
        callee = None
        if isinstance(e.func, ast.Name):
            binding = self.cart.res.binding(e.func)
            if isinstance(binding, GlobalRef) and self.cart.is_builtin(binding.name):
                callee = self.cart.builtin_symbol(binding.name)
        f = None if callee else self.hold(self.expr(e.func))
        arr, count, fixed = self.args(e.args)
        if callee:
            self.emit(f"{callee}({out}, {nout}, {arr}, {count});")
        else:
            self.emit(f"rt_call({out}, {nout}, {f.value()}, {arr}, {count});")
        self.release_expanded(arr, fixed, count)

    def args(self, args) -> tuple[str, str, Optional[int]]:
        """A C array of argument values, its length, and where expanded values start (None if nothing expanded).

        A trailing call or vararg expands into the array, and the array owns those values."""
        if not args:
            return "NULL", "0", None
        if isinstance(args[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
            # each argument must stay valid while the later ones are evaluated
            ops = [self.hold(self.expr(a)) for a in args[:-1]]
            arr, count = self.expand_last(ops, args[-1])
            return arr, count, len(ops)
        ops = [self.expr(a) for a in args]
        if len(ops) > 1:
            ops = [self.hold(o) for o in ops[:-1]] + [ops[-1]]
        arr = self.new_label("a")
        self.emit(f"rt_value {arr}[{len(ops)}] = {{{', '.join(o.value() for o in ops)}}};")
        return arr, str(len(ops)), None

    def expand_last(self, ops: list[Operand], last: ast.Expr) -> tuple[str, str]:
        """An array of ops followed by every value of `last`; the expanded values are owned by the array."""
        arr = self.new_label("x")
        count = self.new_label("n")
        fixed = len(ops)
        self.emit(f"rt_value {arr}[{fixed} + RT_MRET_MAX];")
        for i, o in enumerate(ops):
            self.emit(f"{arr}[{i}] = {o.value()};")
        if isinstance(last, ast.Vararg):
            base = len(self.info.params)
            self.emit(f"uint8_t {count} = {fixed} + (nargs > {base} ? nargs - {base} : 0);")
            self.emit(f"for (uint8_t k = {fixed}; k < {count}; k++) {{ {arr}[k] = args[{base} + k - {fixed}]; rt_incref({arr}[k]); }}")
            return arr, count
        self.call(last, "NULL", "RT_MULTRET")
        # take the results out of the shared buffer before anything else can overwrite it
        self.emit(f"uint8_t {count} = {fixed} + rt_mret_n;")
        self.emit(f"for (uint8_t k = 0; k < rt_mret_n; k++) {{ {arr}[{fixed} + k] = rt_mret[k]; rt_mret[k] = RT_NIL_V; }}")
        self.emit("rt_mret_n = 0;")
        return arr, count

    def release_expanded(self, arr: str, fixed: Optional[int], count: str):
        if fixed is None:
            return
        self.emit(f"for (uint8_t k = {fixed}; k < {count}; k++) rt_release(&{arr}[k]);")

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
            n += 1
            is_last = i == len(e.fields) - 1
            if is_last and isinstance(f.value, (ast.Call, ast.MethodCall, ast.Vararg)):
                arr, count = self.expand_last([], f.value)
                self.emit(f"rt_table_setlist({t}, {n}, {arr}, {count});")
                self.release_expanded(arr, 0, count)
                continue
            mark = self.temps_mark()
            v = self.expr(f.value)
            self.emit(f"rt_rawset({t}, RT_INT({n}), {v.value()});")
            self.release_temps(mark)
        return Operand(t, temp=slot)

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

    def binop_expr(self, e: ast.BinOp) -> Operand:
        folded = self.fold(e)
        if folded is not None and not isinstance(folded, ast.BinOp):
            return self.expr(folded)
        if e.op in ("and", "or"):
            return self.logical(e)
        if e.op == "..":
            parts = []
            self.flatten_concat(e, parts)
            ops = [self.hold(self.expr(p)) for p in parts]
            arr = self.new_label("cat")
            self.emit(f"rt_value {arr}[{len(ops)}] = {{{', '.join(o.value() for o in ops)}}};")
            slot = self.temp()
            self.emit(f"rt_concat(&r[{slot}], {arr}, {len(ops)});")
            return Operand(f"r[{slot}]", temp=slot)
        left = self.expr(e.left)
        if not isinstance(e.right, (ast.Number, ast.String, ast.Nil, ast.Bool, ast.Name)):
            left = self.hold(left)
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
                 source_name: str):
        self.chunk = chunk
        self.source_name = source_name
        self.extra_headers = extra_headers
        self.res = res
        self.builtins = builtins            # pico-8 name -> C symbol
        self.consts: dict[bytes, int] = {}
        self.globals: dict[str, int] = {}
        self.function_names: dict[int, str] = {}
        self.used_wrappers: set[str] = set()
        self.functions_out: list[list[str]] = []

    def const_str(self, value: bytes) -> int:
        if value not in self.consts:
            self.consts[value] = len(self.consts)
        return self.consts[value]

    def global_index(self, name: str) -> int:
        if name not in self.globals:
            self.globals[name] = len(self.globals)
        return self.globals[name]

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
        # before the declarations are written: the entry code may need builtin wrappers too
        entry_lines = self.entry_points(entry_c_name, len(self.consts))

        out = ["// generated by lbw; do not edit", "#include <string.h>", "#include \"rt.h\"", "#include \"builtins.h\""] + [f"#include \"{h}\"" for h in self.extra_headers] + [""]
        consts = sorted(self.consts.items(), key=lambda kv: kv[1])
        out.append(f"static uint16_t K[{max(len(consts), 1)}];")
        out.append(f"static rt_value G[{max(len(self.globals), 1)}];")
        out.append(f"static const rt_const_str K_SRC[{max(len(consts), 1)}] = {{")
        for value, _ in consts:
            out.append(f"    {{{self.c_string(value)}, {len(value)}}},")
        if not consts:
            out.append("    {\"\", 0},")
        out.append("};")
        for info_id, name in self.function_names.items():
            out.append(f"static void {name}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint8_t nargs);")
            out.append(f"static uint32_t {name}_cache;")
        for name in sorted(self.used_wrappers):
            w = f"bw_{self.global_safe(name)}"
            out.append(f"static uint32_t {w}_cache;")
            out.append(f"static void {w}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint8_t nargs) {{ (void)self; {self.builtins[name]}(out, nout, args, nargs); }}")
        out.append("")
        for body in bodies:
            out.extend(body)
            out.append("")
        out.extend(entry_lines)
        return "\n".join(out) + "\n"

    def entry_points(self, entry_c_name: str, nconsts: int) -> list[str]:
        lines = [
            "static void run_main(void) {",
            f"    rt_register_const_strs(K_SRC, {nconsts}, K);",
        ] + [
            # a cart that redefines a builtin reads the original first (`_pal = pal`), so the global starts as it
            f"    rt_closure_static(&G[{gi}], {self.builtin_wrapper(name)}, &{self.builtin_wrapper(name)}_cache);"
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]) if name in self.builtins
        ] + [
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
            "static void call_global(const char* name) {",
        ]
        for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]):
            if name.isidentifier():
                lines.append(f"    if (strcmp(name, \"{name}\") == 0) {{ rt_value f = RT_NIL_V; rt_store(&f, G[{gi}]); rt_call(NULL, 0, f, NULL, 0); rt_release(&f); return; }}")
        lines += [
            "    rt_error(\"no global function '%s'\", name);",
            "}",
            "",
            "#include \"cart.h\"",
            f"const rt_cart* {entry_c_name}(void) {{",
            "    static const rt_cart cart = {run_main, has_entry, call_entry, call_global};",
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
             entry_c_name: str = "cart_exports", source_name: str = "cart.lua") -> str:
    return CartGen(chunk, res, builtins, extra_headers, source_name).generate(entry_c_name)
