from compiler import create_parser
from ast_builder import ASTBuilder
from scope_resolver import ScopeResolver
from capture_detector import CaptureDetector
from escape_analyzer import EscapeAnalyzer
from ast_normalizer import ASTNormalizer
from ir_lowering import IRLowering
from code_generator import CCodeGenerator


def generate_code(lua_code: str) -> str:
    """Helper to run full pipeline and return generated C code"""
    parser = create_parser()
    tree = parser.parse(lua_code)
    builder = ASTBuilder()
    ast = builder.transform(tree)

    resolver = ScopeResolver(ast)
    scopes, global_scope = resolver.analyze()

    detector = CaptureDetector(scopes, global_scope)
    detector.analyze(ast)

    analyzer = EscapeAnalyzer(scopes, global_scope)
    analyzer.analyze(ast)

    normalizer = ASTNormalizer(scopes, global_scope)
    ast = normalizer.normalize(ast)

    lowering = IRLowering(scopes, global_scope, analyzer.escaping_vars)
    globals, functions, escaping_names, string_constants = lowering.lower(ast)

    codegen = CCodeGenerator()
    return codegen.generate(globals, functions, escaping_names, string_constants)


def test_simple_local():
    code = """
local x = 5
"""
    result = generate_code(code)

    # Should have headers
    assert '#include "lua.h"' in result
    assert '#include "lua_table.h"' in result
    assert '#include "lua_math.h"' in result

    # Should have main function
    assert 'TValue_t _lua_main(TVSlice_t args)' in result

    # Should have variable declaration
    assert 'TValue_t gc x = T_NULL;' in result
    assert '_set(&x, TINT(5));' in result


def test_function_with_params():
    code = """
function add(a, b)
    return a + b
end
"""
    result = generate_code(code)

    # Should have forward declaration
    assert 'TValue_t add(TVSlice_t args);' in result

    # Should have function definition
    assert 'TValue_t add(TVSlice_t args)' in result

    # Should extract parameters
    assert 'TValue_t a = (args.num > 0) ? args.elems[0] : T_NULL;' in result
    assert 'TValue_t b = (args.num > 1) ? args.elems[1] : T_NULL;' in result

    # Should have addition
    assert '_add_fast(' in result

    # Should have return
    assert 'return' in result


def test_binary_operations():
    code = """
local x = g + 10
local y = x * 2
"""
    result = generate_code(code)

    # Should have _add call
    assert '_add_fast(' in result

    # Should have _mult call
    assert '_mult_fast(' in result


def test_numeric_literal_arithmetic_is_folded():
    code = """
local x = 5 + 10 * 2
local y = -(1 / 2)
local z = 3 < 4
"""
    result = generate_code(code)

    assert '_set(&x, TINT(25));' in result
    assert '_set(&y, TFIX(-1, 0x8000));' in result
    assert '_set(&z, T_TRUE);' in result
    assert '_add_fast(' not in result
    assert '_lt_fast(' not in result


def test_if_statement():
    code = """
if x then
    y = 1
else
    y = 2
end
"""
    result = generate_code(code)

    # Should have if statement with __bool
    assert 'if (__bool_fast(' in result
    assert '} else {' in result


def test_while_loop():
    code = """
while x do
    y = y + 1
end
"""
    result = generate_code(code)

    # Should have while loop
    assert 'while (__bool_fast(' in result


def test_function_call():
    code = """
foo(1, 2, 3)
"""
    result = generate_code(code)

    # Should have CALL with TVSlice_t packing
    assert 'CALL(' in result
    assert 'TVSlice_t' in result


def test_comparison():
    code = """
local x = a < b
"""
    result = generate_code(code)

    # Should use _lt
    assert '_lt_fast(' in result


def test_table_access():
    code = """
local x = t[5]
"""
    result = generate_code(code)

    # Should use get_tabvalue
    assert 'get_tabvalue(' in result


def test_string_literal():
    code = """
local s = "hello"
"""
    result = generate_code(code)

    # Strings are hoisted into a static table registered by _lua_main
    assert 'static const TValue_t __str_ct_hello_0 = {.tag = STR, .str_idx = 0};' in result
    assert 'CONSTSTR("hello"),' in result
    assert '_store_const_strs(__str_consts, 1);' in result
    assert '__str_ct_hello' in result


def test_boolean_literal():
    code = """
local t = true
local f = false
"""
    result = generate_code(code)

    # Should use T_TRUE and T_FALSE
    assert 'T_TRUE' in result
    assert 'T_FALSE' in result


def test_nil_literal():
    code = """
local n = nil
"""
    result = generate_code(code)

    # Should use T_NULL
    assert 'T_NULL' in result


def test_multiple_functions():
    code = """
function foo()
    return 1
end

function bar()
    return 2
end
"""
    result = generate_code(code)

    # Should have both forward declarations
    assert 'TValue_t foo(TVSlice_t args);' in result
    assert 'TValue_t bar(TVSlice_t args);' in result

    # Should have both function definitions
    assert 'TValue_t foo(TVSlice_t args) {' in result
    assert 'TValue_t bar(TVSlice_t args) {' in result


def test_table_initialization():
    code = """
local u = {a=123}
"""
    result = generate_code(code)

    # After normalization: table created with size hint, field set separately
    # Should create temp table with size hint of 1 (one field in constructor)
    assert 'TTAB(make_table(1))' in result

    # Should set field value on temp variable (string is now hoisted)
    assert 'set_tabvalue(_tmp0, __str_ct_a' in result
    assert 'TINT(123))' in result

    # Should assign temp to u
    assert '_set(&u, _tmp0);' in result


def test_table_array_initialization():
    code = """
local t = {1, 2, 3}
"""
    result = generate_code(code)

    # After normalization: table created with size hint, elements set separately
    assert 'TTAB(make_table(3))' in result

    # Should set array elements with numeric keys on temp variable
    assert 'set_tabvalue(_tmp0, TINT(1), TINT(1))' in result
    assert 'set_tabvalue(_tmp0, TINT(2), TINT(2))' in result
    assert 'set_tabvalue(_tmp0, TINT(3), TINT(3))' in result

    # Should assign temp to t
    assert '_set(&t, _tmp0);' in result


def test_table_mixed_initialization():
    code = """
local m = {10, 20, x=30}
"""
    result = generate_code(code)

    # After normalization: table created with size hint
    assert 'TTAB(make_table(3))' in result

    # Should set both array and named fields on temp variable
    assert 'set_tabvalue(_tmp0, TINT(1), TINT(10))' in result
    assert 'set_tabvalue(_tmp0, TINT(2), TINT(20))' in result
    # String "x" is now hoisted
    assert 'set_tabvalue(_tmp0, __str_ct_x' in result
    assert 'TINT(30))' in result

    # Should assign temp to m
    assert '_set(&m, _tmp0);' in result


def test_table_in_function_call():
    code = """
foo({x=1})
"""
    result = generate_code(code)

    # After normalization: table created with size hint, field set, then passed to function
    assert 'TTAB(make_table(1))' in result
    # String "x" is now hoisted
    assert 'set_tabvalue(_tmp0, __str_ct_x' in result
    assert 'TINT(1))' in result
    # The temp variable should be passed to the function call
    assert 'CALL(foo' in result
