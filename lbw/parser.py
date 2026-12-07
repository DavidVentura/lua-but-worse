"""Recursive-descent parser for the PICO-8 dialect of Lua."""
from typing import Optional

from . import ast, p8scii
from .fix32 import literal
from .lexer import Kind, TextToken, Token, tokenize

# binary operators by precedence, lowest first; Lua 5.3's order with ^^ in the place of binary ~
BINARY_PRECEDENCE = [
    ({"or"}, False),
    ({"and"}, False),
    ({"<", ">", "<=", ">=", "~=", "!=", "=="}, False),
    ({"|"}, False),
    ({"^^", "~"}, False),
    ({"&"}, False),
    ({"<<", ">>", ">>>", "<<>", ">><"}, False),
    ({".."}, True),
    ({"+", "-"}, False),
    ({"*", "/", "\\", "%"}, False),
]
UNARY_OPS = {"not", "#", "-", "~", "@", "%", "$"}
# pico-8 also takes Lua 5.3's binary ~ for its xor, ^^
BINARY_ALIASES = {"~": "^^"}
# binds tighter than unary operators on its left: -x^2 is -(x^2)
POW_PRECEDENCE = len(BINARY_PRECEDENCE) + 1
UNARY_PRECEDENCE = len(BINARY_PRECEDENCE)

COMPOUND_OPS = {
    "+=": "+", "-=": "-", "*=": "*", "/=": "/", "\\=": "\\", "%=": "%", "^=": "^", "..=": "..",
    "|=": "|", "&=": "&", "^^=": "^^", "<<=": "<<", ">>=": ">>", ">>>=": ">>>", "<<>=": "<<>", ">><=": ">><",
}

BLOCK_END = {"end", "else", "elseif", "until"}


class ParseError(Exception):
    def __init__(self, message: str, line: int):
        super().__init__(f"line {line}: {message}")
        self.line = line


class Parser:
    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0
        # where the tokens end for now: the '?' print shorthand's arguments end at the end of their line
        self.limit = len(tokens) - 1
        self.end = tokens[-1]

    # ---- token helpers ----

    @property
    def tok(self) -> Token:
        return self.tokens[self.pos] if self.pos < self.limit else self.end

    def peek(self, offset: int = 1) -> Token:
        at = self.pos + offset
        return self.tokens[at] if at < self.limit else self.end

    def advance(self) -> Token:
        t = self.tok
        if t.kind != Kind.EOF:
            self.pos += 1
        return t

    def operator(self) -> Optional[str]:
        t = self.tok
        if t.kind == Kind.OP or t.kind == Kind.KEYWORD:
            return t.value
        return None

    def check(self, value: str) -> bool:
        return self.operator() == value

    def accept(self, value: str) -> bool:
        if self.check(value):
            self.advance()
            return True
        return False

    def expect(self, value: str, context: str) -> Token:
        if not self.check(value):
            raise ParseError(f"expected '{value}' {context}, got {self._describe(self.tok)}", self.tok.line)
        return self.advance()

    def expect_name(self, context: str) -> str:
        t = self.tok
        if t.kind != Kind.NAME:
            raise ParseError(f"expected a name {context}, got {self._describe(t)}", t.line)
        self.advance()
        return t.value

    @staticmethod
    def _describe(t: Token) -> str:
        if t.kind == Kind.EOF:
            return "end of file"
        if t.kind == Kind.STRING:
            return "a string"
        return f"'{t.value}'"

    def at_block_end(self) -> bool:
        t = self.tok
        return t.kind == Kind.EOF or (t.kind == Kind.KEYWORD and t.value in BLOCK_END)

    # ---- blocks and statements ----

    def chunk(self) -> ast.Block:
        block = self.block()
        if self.tok.kind != Kind.EOF:
            raise ParseError(f"unexpected {self._describe(self.tok)}", self.tok.line)
        return block

    def block(self) -> ast.Block:
        stmts: list[ast.Stmt] = []
        while not self.at_block_end():
            if self.check("return"):
                stmts.append(self.return_stmt())
                break
            stmt = self.statement()
            if stmt is not None:
                stmts.append(stmt)
        return ast.Block(tuple(stmts))

    def line_block(self, line_of: Token) -> ast.Block:
        """Statements up to the end of the line, for shorthand if/while bodies."""
        stmts: list[ast.Stmt] = []
        while not self.tok.newline_before and not self.at_block_end() and not self.check("else"):
            if self.check("return"):
                stmts.append(self.return_stmt(line_bound=True))
                break
            stmt = self.statement()
            if stmt is not None:
                stmts.append(stmt)
        if not stmts:
            raise ParseError("shorthand statement without a body", line_of.line)
        return ast.Block(tuple(stmts))

    def return_stmt(self, line_bound: bool = False) -> ast.Return:
        line = self.advance().line
        values: tuple[ast.Expr, ...] = ()
        # in a shorthand body the line ends the statement; elsewhere, as in Lua, line breaks don't matter
        ends_here = self.at_block_end() or self.check(";") or (line_bound and (self.tok.newline_before or self.check("else")))
        if not ends_here:
            values = tuple(self.expr_list())
        self.accept(";")
        return ast.Return(line, values)

    def statement(self) -> Optional[ast.Stmt]:
        t = self.tok
        line = t.line
        if self.accept(";"):
            return None
        if t.kind == Kind.KEYWORD:
            kw = t.value
            if kw == "if":
                return self.if_stmt()
            if kw == "while":
                return self.while_stmt()
            if kw == "do":
                self.advance()
                body = self.block()
                self.expect("end", "to close 'do'")
                return ast.Do(line, body)
            if kw == "for":
                return self.for_stmt()
            if kw == "repeat":
                self.advance()
                body = self.block()
                self.expect("until", "to close 'repeat'")
                return ast.Repeat(line, body, self.expr())
            if kw == "function":
                return self.function_stmt()
            if kw == "local":
                return self.local_stmt()
            if kw == "break":
                self.advance()
                return ast.Break(line)
            if kw == "goto":
                self.advance()
                return ast.Goto(line, self.expect_name("after 'goto'"))
        if self.check("::"):
            self.advance()
            name = self.expect_name("in label")
            self.expect("::", "to close the label")
            return ast.Label(line, name)
        if self.check("?"):
            call = self.print_shorthand()
            return ast.CallStmt(call.line, call)
        return self.expr_stmt()

    def print_shorthand(self) -> ast.Call:
        # pico-8 rewrites `?` to `print(` and closes it at the end of the line, so the shorthand is also an
        # expression, `w = ?s, 0, -100` takes print's result, nothing may follow its arguments on the line, and an
        # expression it is in goes on after them on the next line: `x = ?s` then `-3` on the next is print(s) - 3
        line = self.advance().line
        line_end = next(i for i in range(self.pos, len(self.tokens))
                        if self.tokens[i].newline_before or self.tokens[i].kind == Kind.EOF)
        outer = self.limit, self.end
        self.limit, self.end = min(line_end, self.limit), TextToken(Kind.EOF, "", self.tokens[line_end].line, True)
        try:
            args = tuple(self.expr_list())
            stopped = self.pos
        finally:
            self.limit, self.end = outer
        if stopped < line_end:
            raise ParseError(f"unexpected {self._describe(self.tok)} after the '?' print shorthand's arguments",
                             self.tok.line)
        return ast.Call(line, ast.Name(line, "print"), args)

    def if_stmt(self) -> ast.If:
        if_tok = self.advance()
        cond = self.expr()
        # pico-8 also takes `do` for `then`
        if not (self.check("then") or self.check("do")):
            return self.shorthand_if(if_tok, cond)
        self.advance()
        clauses = [(cond, self.block())]
        orelse = None
        while True:
            if self.accept("elseif"):
                c = self.expr()
                if not self.accept("do"):
                    self.expect("then", "after 'elseif' condition")
                clauses.append((c, self.block()))
            elif self.accept("else"):
                orelse = self.block()
                self.expect("end", "to close 'if'")
                break
            else:
                self.expect("end", "to close 'if'")
                break
        return ast.If(if_tok.line, tuple(clauses), orelse)

    def shorthand_if(self, if_tok: Token, cond: ast.Expr) -> ast.If:
        # pico-8's `if (cond) stmt [else stmt]`: the condition must be parenthesized and the body is the rest of the line
        if not isinstance(cond, ast.Paren) or self.tok.newline_before:
            raise ParseError("expected 'then' after 'if' condition", if_tok.line)
        body = self.line_block(if_tok)
        orelse = None
        if self.check("else") and not self.tok.newline_before:
            else_tok = self.advance()
            orelse = self.line_block(else_tok)
        return ast.If(if_tok.line, ((cond.expr, body),), orelse)

    def while_stmt(self) -> ast.While:
        while_tok = self.advance()
        cond = self.expr()
        if self.accept("do"):
            body = self.block()
            self.expect("end", "to close 'while'")
            return ast.While(while_tok.line, cond, body)
        if not isinstance(cond, ast.Paren) or self.tok.newline_before:
            raise ParseError("expected 'do' after 'while' condition", while_tok.line)
        return ast.While(while_tok.line, cond.expr, self.line_block(while_tok))

    def for_stmt(self) -> ast.Stmt:
        line = self.advance().line
        first = self.expect_name("after 'for'")
        if self.accept("="):
            start = self.expr()
            self.expect(",", "after the 'for' start value")
            stop = self.expr()
            step = self.expr() if self.accept(",") else None
            self.expect("do", "after the 'for' range")
            body = self.block()
            self.expect("end", "to close 'for'")
            return ast.NumericFor(line, first, start, stop, step, body)
        names = [first]
        while self.accept(","):
            names.append(self.expect_name("in 'for' variable list"))
        self.expect("in", "after the 'for' variables")
        exprs = tuple(self.expr_list())
        self.expect("do", "after the 'for' iterator")
        body = self.block()
        self.expect("end", "to close 'for'")
        return ast.GenericFor(line, tuple(names), exprs, body)

    def function_stmt(self) -> ast.Assign:
        line = self.advance().line
        name = self.expect_name("after 'function'")
        target: ast.Target = ast.Name(line, name)
        full_name = name
        method = None
        while (sep := self.operator()) in (".", ":"):
            self.advance()
            part = self.expect_name(f"after '{sep}' in function name")
            full_name += sep + part
            if sep == ":":
                method = part
                target = ast.Index(line, target, ast.String(line, p8scii.encode(part)))
                break
            target = ast.Index(line, target, ast.String(line, p8scii.encode(part)))
        func = self.function_body(line, full_name, is_method=method is not None)
        return ast.Assign(line, (target,), (func,))

    def local_stmt(self) -> ast.Stmt:
        line = self.advance().line
        if self.accept("function"):
            name = self.expect_name("after 'local function'")
            return ast.LocalFunction(line, name, self.function_body(line, name, is_method=False))
        names = [self.expect_name("after 'local'")]
        while self.accept(","):
            names.append(self.expect_name("in 'local' name list"))
        values = tuple(self.expr_list()) if self.accept("=") else ()
        return ast.Local(line, tuple(names), values)

    def expr_stmt(self) -> ast.Stmt:
        line = self.tok.line
        first = self.suffixed_expr()
        if self.check("=") or self.check(","):
            targets = [first]
            while self.accept(","):
                targets.append(self.suffixed_expr())
            assigned = tuple(self._assignable(target) for target in targets)
            self.expect("=", "in assignment")
            return ast.Assign(line, assigned, tuple(self.expr_list()))
        compound = self.operator() if self.tok.kind == Kind.OP else None
        if compound in COMPOUND_OPS:
            target = self._assignable(first)
            self.advance()
            return ast.CompoundAssign(line, target, COMPOUND_OPS[compound], self.expr())
        if isinstance(first, (ast.Call, ast.MethodCall)):
            return ast.CallStmt(line, first)
        raise ParseError("syntax error: expected a statement", line)

    @staticmethod
    def _assignable(target: ast.Expr) -> ast.Target:
        if not isinstance(target, (ast.Name, ast.Index)):
            raise ParseError("cannot assign to this expression", target.line)
        return target

    # ---- expressions ----

    def expr_list(self) -> list[ast.Expr]:
        exprs = [self.expr()]
        while self.accept(","):
            exprs.append(self.expr())
        return exprs

    def expr(self, min_level: int = 0) -> ast.Expr:
        left = self.unary_expr()
        while True:
            binary = self._binary_op()
            if binary is None or binary[1] < min_level:
                return left
            op, level, right_assoc = binary
            line = self.advance().line
            right = self.expr(level if right_assoc else level + 1)
            left = ast.BinOp(line, BINARY_ALIASES.get(op, op), left, right)

    def _binary_op(self) -> Optional[tuple[str, int, bool]]:
        op = self.operator()
        if op is None:
            return None
        for level, (ops, right_assoc) in enumerate(BINARY_PRECEDENCE):
            if op in ops:
                return op, level, right_assoc
        return None

    def unary_expr(self) -> ast.Expr:
        line = self.tok.line
        op = self.operator()
        if op in UNARY_OPS:
            self.advance()
            operand = self.expr(UNARY_PRECEDENCE)
            return ast.UnOp(line, op, operand)
        return self.pow_expr()

    def pow_expr(self) -> ast.Expr:
        base = self.simple_expr()
        if self.check("^"):
            line = self.advance().line
            # right-associative, and the exponent may itself start with a unary operator
            exponent = self.unary_expr()
            return ast.BinOp(line, "^", base, exponent)
        return base

    def simple_expr(self) -> ast.Expr:
        t = self.tok
        line = t.line
        if t.kind == Kind.NUMBER:
            self.advance()
            return ast.Number(line, literal(t.value).bits)
        if t.kind == Kind.STRING:
            self.advance()
            return ast.String(line, t.value)
        if t.kind == Kind.KEYWORD:
            if t.value == "nil":
                self.advance()
                return ast.Nil(line)
            if t.value in ("true", "false"):
                self.advance()
                return ast.Bool(line, t.value == "true")
            if t.value == "function":
                self.advance()
                return self.function_body(line, None, is_method=False)
        if self.check("..."):
            self.advance()
            return ast.Vararg(line)
        if self.check("{"):
            return self.table()
        if self.check("?"):
            return self.print_shorthand()
        return self.suffixed_expr()

    def primary_expr(self) -> ast.Expr:
        t = self.tok
        if t.kind == Kind.NAME:
            self.advance()
            return ast.Name(t.line, t.value)
        if self.check("("):
            self.advance()
            inner = self.expr()
            self.expect(")", "to close '('")
            return ast.Paren(t.line, inner)
        raise ParseError(f"unexpected {self._describe(t)}", t.line)

    def suffixed_expr(self) -> ast.Expr:
        e = self.primary_expr()
        while True:
            t = self.tok
            if self.check("."):
                self.advance()
                name = self.expect_name("after '.'")
                e = ast.Index(t.line, e, ast.String(t.line, p8scii.encode(name)))
            elif self.check("["):
                self.advance()
                key = self.expr()
                self.expect("]", "to close '['")
                e = ast.Index(t.line, e, key)
            elif self.check(":"):
                self.advance()
                method = self.expect_name("after ':'")
                e = ast.MethodCall(t.line, e, method, self.call_args())
            elif self.check("(") or self.check("{") or t.kind == Kind.STRING:
                e = ast.Call(t.line, e, self.call_args())
            else:
                return e

    def call_args(self) -> tuple[ast.Expr, ...]:
        t = self.tok
        if t.kind == Kind.STRING:
            self.advance()
            return (ast.String(t.line, t.value),)
        if self.check("{"):
            return (self.table(),)
        self.expect("(", "to start call arguments")
        if self.accept(")"):
            return ()
        args = tuple(self.expr_list())
        self.expect(")", "to close call arguments")
        return args

    def table(self) -> ast.Table:
        line = self.expect("{", "to start a table").line
        fields = []
        while not self.check("}"):
            t = self.tok
            if self.check("["):
                self.advance()
                key = self.expr()
                self.expect("]", "to close table key")
                self.expect("=", "after table key")
                fields.append(ast.TableField(key, self.expr()))
            elif t.kind == Kind.NAME and self.peek().kind == Kind.OP and self.peek().value == "=":
                self.advance()
                self.advance()
                fields.append(ast.TableField(ast.String(t.line, p8scii.encode(t.value)), self.expr()))
            else:
                fields.append(ast.TableField(None, self.expr()))
            if not (self.accept(",") or self.accept(";")):
                break
        self.expect("}", "to close the table")
        return ast.Table(line, tuple(fields))

    def function_body(self, line: int, name: Optional[str], is_method: bool) -> ast.Function:
        self.expect("(", "to start the parameter list")
        params = ["self"] if is_method else []
        is_vararg = False
        if not self.check(")"):
            while True:
                if self.accept("..."):
                    is_vararg = True
                    break
                params.append(self.expect_name("in parameter list"))
                if not self.accept(","):
                    break
        self.expect(")", "to close the parameter list")
        body = self.block()
        self.expect("end", "to close the function")
        return ast.Function(line, tuple(params), is_vararg, body, name)


def parse(src: str) -> ast.Block:
    return Parser(tokenize(src)).chunk()
