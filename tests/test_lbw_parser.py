import pytest

from lbw import ast
from lbw.fix32 import literal
from lbw.lexer import LexError, tokenize
from lbw.parser import ParseError, parse


def sexpr(node) -> str:
    """Compact rendering of the tree, so tests state the expected structure in one line."""
    match node:
        case ast.Block(stmts):
            return " ".join(sexpr(s) for s in stmts)
        case ast.Nil():
            return "nil"
        case ast.Bool(_, v):
            return "true" if v else "false"
        case ast.Number(_, bits):
            return str(bits >> 16) if bits & 0xFFFF == 0 else f"0x{bits & 0xFFFFFFFF:08x}"
        case ast.String(_, v):
            return repr(v.decode("utf-8", "backslashreplace"))
        case ast.Vararg():
            return "..."
        case ast.Name(_, n):
            return n
        case ast.Index(_, o, k):
            return f"(idx {sexpr(o)} {sexpr(k)})"
        case ast.Call(_, f, args):
            return f"(call {sexpr(f)}{''.join(' ' + sexpr(a) for a in args)})"
        case ast.MethodCall(_, o, m, args):
            return f"(method {sexpr(o)} {m}{''.join(' ' + sexpr(a) for a in args)})"
        case ast.Function(_, params, vararg, body, _):
            ps = list(params) + (["..."] if vararg else [])
            return f"(fn ({' '.join(ps)}) {sexpr(body)})"
        case ast.Table(_, fields):
            return "{" + " ".join((f"[{sexpr(f.key)}]=" if f.key else "") + sexpr(f.value) for f in fields) + "}"
        case ast.BinOp(_, op, l, r):
            return f"({op} {sexpr(l)} {sexpr(r)})"
        case ast.UnOp(_, op, x):
            return f"({op}u {sexpr(x)})"
        case ast.Paren(_, e):
            return f"(paren {sexpr(e)})"
        case ast.Local(_, names, values):
            return f"(local {' '.join(names)}{''.join(' ' + sexpr(v) for v in values)})"
        case ast.LocalFunction(_, n, f):
            return f"(localfn {n} {sexpr(f)})"
        case ast.Assign(_, ts, vs):
            return f"(= {' '.join(sexpr(t) for t in ts)} : {' '.join(sexpr(v) for v in vs)})"
        case ast.CompoundAssign(_, t, op, v):
            return f"({op}= {sexpr(t)} {sexpr(v)})"
        case ast.CallStmt(_, c):
            return sexpr(c)
        case ast.Do(_, b):
            return f"(do {sexpr(b)})"
        case ast.While(_, c, b):
            return f"(while {sexpr(c)} [{sexpr(b)}])"
        case ast.Repeat(_, b, c):
            return f"(repeat {sexpr(b)} {sexpr(c)})"
        case ast.If(_, clauses, orelse):
            parts = [f"{sexpr(c)} [{sexpr(b)}]" for c, b in clauses]
            return f"(if {' '.join(parts)}{' else [' + sexpr(orelse) + ']' if orelse else ''})"
        case ast.NumericFor(_, v, a, b, step, body):
            return f"(for {v} {sexpr(a)} {sexpr(b)}{' ' + sexpr(step) if step else ''} [{sexpr(body)}])"
        case ast.GenericFor(_, names, exprs, body):
            return f"(forin {' '.join(names)} : {' '.join(sexpr(e) for e in exprs)} [{sexpr(body)}])"
        case ast.Return(_, vs):
            return f"(return{''.join(' ' + sexpr(v) for v in vs)})"
        case ast.Break():
            return "(break)"
        case ast.Goto(_, l):
            return f"(goto {l})"
        case ast.Label(_, n):
            return f"(label {n})"
    raise AssertionError(f"unhandled {node!r}")


def p(src: str) -> str:
    return sexpr(parse(src))


@pytest.mark.parametrize("src, expected", [
    ("x = 1 + 2 * 3", "(= x : (+ 1 (* 2 3)))"),
    ("x = (1 + 2) * 3", "(= x : (* (paren (+ 1 2)) 3))"),
    ("x = 2 ^ 3 ^ 2", "(= x : (^ 2 (^ 3 2)))"),
    ("x = -2 ^ 2", "(= x : (-u (^ 2 2)))"),
    ("x = 2 ^ -1", "(= x : (^ 2 (-u 1)))"),
    ("x = a .. b .. c", "(= x : (.. a (.. b c)))"),
    ("x = a or b and c", "(= x : (or a (and b c)))"),
    ("x = not a == b", "(= x : (== (notu a) b))"),
    ("x = a < b == c", "(= x : (== (< a b) c))"),
    ("x = 1 + 2 .. 3", "(= x : (.. (+ 1 2) 3))"),
    ("x = a | b ^^ c & d << 1", "(= x : (| a (^^ b (& c (<< d 1)))))"),
    # Lua 5.3's binary ~ is the same xor
    ("x = a | b ~ c & d", "(= x : (| a (^^ b (& c d))))"),
    ("x = a ~ ~b", "(= x : (^^ a (~u b)))"),
    ("x = a \\ b % c", "(= x : (% (\\ a b) c))"),
    ("x = #t + 1", "(= x : (+ (#u t) 1))"),
    ("x = @0x5f00 + $a", "(= x : (+ (@u 24320) ($u a)))"),
    ("x = a != b", "(= x : (!= a b))"),
    ("x = 1..2", "(= x : (.. 1 2))"),
])
def test_precedence(src, expected):
    assert p(src) == expected


@pytest.mark.parametrize("src, expected", [
    ("if (a) b = 1", "(if a [(= b : 1)])"),
    ("if (a) b = 1 c = 2\nd = 3", "(if a [(= b : 1) (= c : 2)]) (= d : 3)"),
    ("if (a) b() else c()", "(if a [(call b)] else [(call c)])"),
    ("if (a) return\nx = 1", "(if a [(return)]) (= x : 1)"),
    ("if (a) return 5\nx = 1", "(if a [(return 5)]) (= x : 1)"),
    ("if (a) and b then c() end", "(if (and (paren a) b) [(call c)])"),
    ("while (a) a -= 1", "(while a [(-= a 1)])"),
    ("if a then b() elseif c then d() else e() end", "(if a [(call b)] c [(call d)] else [(call e)])"),
    ("if a do b() elseif c do d() end", "(if a [(call b)] c [(call d)])"),
    ("if (a) do b() end", "(if (paren a) [(call b)])"),
    ("if a then x=10else x=2end", "(if a [(= x : 10)] else [(= x : 2)])"),
])
def test_shorthand_and_if(src, expected):
    assert p(src) == expected


def test_shorthand_if_needs_parens():
    with pytest.raises(ParseError):
        parse("if a b = 1")


@pytest.mark.parametrize("src, expected", [
    ("?\"hi\", 1, 2", "(call print 'hi' 1 2)"),
    ("?a\nprinth(a)", "(call print a) (call printh a)"),
    ("local w = ?\"hi\", 0, -100", "(local w (call print 'hi' 0 (-u 100)))"),
    ("w = 1 + ?\"hi\", 0, -100 -- the shorthand's arguments run to the end of the line",
     "(= w : (+ 1 (call print 'hi' 0 (-u 100))))"),
    # and an expression the shorthand is in goes on after them on the next line, as pico-8 0.2.7 runs it
    ("x = ?\"ab\"\n-3", "(= x : (- (call print 'ab') 3))"),
    ("f(?\"abc\"\n-3, 7, 8)", "(call f (- (call print 'abc') 3) 7 8)"),
    ("y = ??\"q\"", "(= y : (call print (call print 'q')))"),
    ("x += 1", "(+= x 1)"),
    ("t.n ..= \"s\"", "(..= (idx t 'n') 's')"),
    ("a, b = b, a", "(= a b : b a)"),
    ("local a, b", "(local a b)"),
    ("function v.new(x) return x end", "(= (idx v 'new') : (fn (x) (return x)))"),
    ("function v:len() return self end", "(= (idx v 'len') : (fn (self) (return self)))"),
    ("local function f(...) return ... end", "(localfn f (fn (...) (return ...)))"),
    ("o:m(1)", "(method o m 1)"),
    ("f\"s\" f{1}", "(call f 's') (call f {1})"),
    ("t = {1, x=2, [3]=4,}", "(= t : {1 ['x']=2 [3]=4})"),
    ("for i=1,10,2 do end", "(for i 1 10 2 [])"),
    ("for k, v in pairs(t) do end", "(forin k v : (call pairs t) [])"),
    ("repeat x = x + 1 until x > 3", "(repeat (= x : (+ x 1)) (> x 3))"),
    ("::top:: goto top", "(label top) (goto top)"),
    # a name's glyphs are P8SCII in the string it indexes with, as in a literal
    ("h.⧗drop = 16", "(= (idx h '\\\\x93drop') : 16)"),
    ("btn(⬅️)", "(call btn ⬅)"),
])
def test_statements(src, expected):
    assert p(src) == expected


@pytest.mark.parametrize("src", ["?\"hi\" x = 1", "w = (?\"hi\")", "t = {?\"hi\"}"])
def test_print_shorthand_ends_its_line(src):
    with pytest.raises(ParseError):
        parse(src)


def test_return_must_end_block():
    with pytest.raises(ParseError):
        parse("return 1 x = 2")


def test_number_literals():
    assert literal("0x0.7fff").bits == 0x7fff
    assert literal("0b1.1").bits == 0x18000
    assert literal("65535").bits == -1 << 16
    assert literal("0x1e").bits == 0x1e << 16


def test_string_escapes():
    (call,) = parse('print("\\^w\\#1\\n\\65\\x41")').stmts
    assert call.call.args[0].value == bytes([6, ord("w"), 2, ord("1"), 10, 65, 0x41])


def test_long_strings_and_comments():
    assert p("--[[ comment\nspanning ]] x = [[a\nb]]") == "(= x : 'a\\nb')"
    assert p("x = 1 // c-style comment\ny = 2") == "(= x : 1) (= y : 2)"


def test_line_numbers():
    tokens = tokenize("a\n\n--[[\n]]\nb")
    assert [(t.value, t.line) for t in tokens[:2]] == [("a", 1), ("b", 5)]


def test_errors_have_lines():
    with pytest.raises(ParseError, match="line 2"):
        parse("x = 1\ny = = 2")
    with pytest.raises(LexError, match="line 1"):
        parse('x = "unfinished')


def test_decimal_escapes_stop_at_glyphs_that_look_like_digits():
    # P8SCII writes control bytes as superscripts, which Python counts as digits
    strings = [t.value for t in tokenize('x="\\0¹\\12³"') if isinstance(t.value, bytes)]
    assert strings == [b"\x00\x01\x0c\x03"]


# pico-8 has no exponent literals: `1e2` is the number 1 then the name `e2`, which can't follow it
@pytest.mark.parametrize("source", ["x = 1e2", "x = 1.5e1", "x = 2e-1"])
def test_exponent_literals_are_syntax_errors(source):
    with pytest.raises(ParseError):
        parse(source)
