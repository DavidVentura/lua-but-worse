import string
import const_fold
from const_fold import Fix32
from ast_nodes import *
from ir_nodes import *


class IRLowering:
    """Lower Lua AST to C IR

    This pass converts high-level Lua constructs to a C-like IR that can be
    directly translated to C code.
    """

    def __init__(self, scopes: dict[int, Scope], global_scope: Scope, escaping_vars: set[VarInfo]):
        self.scopes = scopes
        self.global_scope = global_scope
        self.escaping_vars = escaping_vars
        self.c_functions: list[CFunctionDef] = []
        self.current_scope_id: Optional[int] = None
        self.next_temp = 0
        self.globals: list[str] = []
        self.no_return_builtins = {"printh", "set_tabvalue", "setmetatable", "foreach", "__internal_debug_assert_eq"}
        self.underscore_builtins = {"sqrt", "ceil", "sin", "cos", "atan2", "abs", "time"}
        # varargs runtime builtins take a TVSlice_t, so their arguments are packed like a regular CALL
        self.varargs_builtins = {"min": "_min", "max": "_max"}
        self.direct_call_builtins = {"flr", "shl", "shr", "printh", "setmetatable", "getmetatable", "all", "pairs", "ipairs", "add", "del", "foreach", "__internal_debug_assert_eq", "__internal_debug_tables_used", "tostring"} | self.underscore_builtins
        self.string_constants: dict[str, str] = {}  # value -> var_name mapping
        self.capture_indices: dict[tuple[int, str], str] = {}  # (scope_id, var_name) -> capture_idx_var
        self.captured_ptr_vars: dict[int, set[str]] = {}  # scope_id -> set of captured pointer var names

    def _get_string_constant(self, value: str) -> str:
        """Get or create a global variable name for a string constant"""
        if value in self.string_constants:
            return self.string_constants[value]

        # Create a safe variable name from the string
        # Use first few chars if alphanumeric, otherwise use generic name
        _safe_chars = ''.join(string.ascii_letters + string.digits + '_')
        safe_chars = ''.join(c if c in _safe_chars else '_' for c in value[:8])
        if not safe_chars:
            safe_chars = 'str'
        else:
         if not safe_chars[0].isalpha() and safe_chars[0] != '_':
            safe_chars = 'str'

        # Generate unique name
        idx = len(self.string_constants)
        var_name = f"__str_ct_{safe_chars}_{idx}"
        self.string_constants[value] = var_name
        return var_name

    def lower(self, ast: Block) -> tuple[list[str], list[CFunctionDef], set[str], dict[str, str]]:
        """Lower the entire AST to IR, returning (globals, functions, escaping_var_names, string_constants)"""
        self.current_scope_id = self.global_scope.scope_id

        main_body = self._lower_block(ast)
        main_func = CFunctionDef(
            name="_lua_main",
            params=[],
            body=main_body
        )
        self.c_functions.append(main_func)

        escaping_names = {v.c_name for v in self.escaping_vars}
        return (self.globals, self.c_functions, escaping_names, self.string_constants)

    def _new_temp(self) -> str:
        """Generate a new temporary variable name"""
        name = f"tmp_{self.next_temp}"
        self.next_temp += 1
        return name

    def _const_number(self, expr: Expr) -> Optional[Fix32]:
        """The value of expr if it is arithmetic on numeric literals only, None otherwise."""
        match expr:
            case Number(value):
                return const_fold.literal(value)
            case UnOp('-', operand):
                value = self._const_number(operand)
                return None if value is None else const_fold.negate(value)
            case BinOp(op, left, right) if op in const_fold.ARITHMETIC:
                left_value = self._const_number(left)
                right_value = self._const_number(right)
                if left_value is None or right_value is None:
                    return None
                return const_fold.ARITHMETIC[op](left_value, right_value)
        return None

    def _number_literal(self, value: Fix32) -> CLiteral:
        if value.fraction == 0:
            return CLiteral(f"TINT({value.integer})", TVALUE)
        return CLiteral(f"TFIX({value.integer}, 0x{value.fraction:04x})", TVALUE)

    def _capture_index_expr(self, var_info: VarInfo) -> CExpr:
        """Expression for the captured-cell index of var_info, as seen from the function being lowered.

        A variable declared in this function has its own _cap_idx_ local. A variable this function
        itself captured from an outer one only exists here as one of its own capture slots.
        """
        current_function = self._enclosing_function_scope(self.scopes[self.current_scope_id])
        if self._enclosing_function_scope(self.scopes[var_info.scope_id]) is current_function:
            key = (var_info.scope_id, var_info.name)
            assert key in self.capture_indices, f"captured variable {var_info.name} was never allocated a captured cell"
            return CVarRef(CVar(self.capture_indices[key], CType("uint16_t")))

        captures = list(current_function.captures)
        assert var_info in captures, f"{var_info.name} is neither declared in nor captured by the enclosing function"
        return CLiteral(f"_func->captured_indices[{captures.index(var_info)}]", CType("uint16_t"))

    def _enclosing_function_scope(self, scope: Scope) -> Scope:
        while not scope.is_function and scope.parent is not None:
            scope = scope.parent
        return scope

    def _set_closure_captures(self, closure_var: str, scope: Scope) -> list:
        return [
            CExprStmt(CFunctionCall("set_closure_arg", [
                CVarRef(CVar(closure_var, TVALUE)),
                CLiteral(str(idx), CType("uint8_t")),
                self._capture_index_expr(captured_var_info),
            ]), needs_cleanup=False)
            for idx, captured_var_info in enumerate(scope.captures)
        ]

    def _get_captured_vars_in_scope(self, scope_id: int) -> set[str]:
        """Get all variables from this scope that are captured by any descendant functions"""
        if scope_id is None:
            return set()

        captured_vars = set()

        # Look at ALL scopes (not just direct children) and see what they capture from this scope
        for other_scope_id, other_scope in self.scopes.items():
            if other_scope.is_function:  # Only check function scopes
                for captured_var in other_scope.captures:
                    if captured_var.scope_id == scope_id:
                        captured_vars.add(captured_var.name)

        return captured_vars

    def _function_local_scopes(self):
        """The current block scope and its parents, up to and including the enclosing function's scope"""
        scope = self.scopes.get(self.current_scope_id, self.global_scope)
        while True:
            yield scope
            if scope.is_function or scope.parent is None:
                return
            scope = scope.parent

    def _get_var_info(self, lua_name: str) -> VarInfo:
        """Look up VarInfo for a variable by its Lua name, from the innermost block outwards"""
        for scope in self._function_local_scopes():
            if lua_name in scope.vars:
                return scope.vars[lua_name]
        return self.global_scope.vars[lua_name]

    def _get_var_type(self, c_name: str) -> CType:
        """Get the type of a variable (TVALUE or TValue_t* for captured pointers)"""
        # c_names are unique within a function, so any enclosing block may have declared it
        for scope in self._function_local_scopes():
            if c_name in self.captured_ptr_vars.get(scope.scope_id, ()):
                return CType("TValue_t*")
        return TVALUE

    def _lower_block_in_scope(self, block, scope_id: Optional[int]) -> list:
        """Lower a block with its own scope current, so captured locals declared in it get captured cells"""
        if scope_id is None:
            return self._lower_block(block)
        prev_scope = self.current_scope_id
        self.current_scope_id = scope_id
        stmts = self._lower_block(block)
        self.current_scope_id = prev_scope
        return stmts

    def _in_global_function(self) -> bool:
        return self._enclosing_function_scope(self.scopes.get(self.current_scope_id, self.global_scope)) is self.global_scope

    def _make_for_loop(self, idx_var: str, idx_type: CType, start: str, end_var: str, op: str, body: list[CStmt]) -> CFor:
        """Helper to create a numeric for loop: for(type idx=start; idx op end_var; idx++)"""
        init_stmt = CDeclare(CVar(idx_var, idx_type), CLiteral(start, idx_type), direct_init=True)
        condition = CBinOp(op, CVarRef(CVar(idx_var, idx_type)), CVarRef(CVar(end_var, idx_type)))
        increment = CExprStmt(CLiteral(f"{idx_var}++", CType("void")), needs_cleanup=False)
        return CFor(init_stmt, condition, increment, body)

    def _needs_cleanup(self, expr: CExpr) -> bool:
        """Check if expression result needs GC cleanup"""
        if isinstance(expr, CFunctionCall):
            if expr.func_name in self.no_return_builtins:
                return False
            if expr.func_name == "CALL" and len(expr.args) > 0:
                first_arg = expr.args[0]
                if isinstance(first_arg, CVarRef) and first_arg.var.name in self.no_return_builtins:
                    return False
        return True

    def _get_captured_params(self, scope_id: int, params: list[str]) -> list[str]:
        """Get list of parameters that are captured by nested functions"""
        if scope_id is None:
            return []

        captured_params = []
        # Look at ALL function scopes to see what they capture from this scope
        for other_scope_id, other_scope in self.scopes.items():
            if other_scope.is_function:
                for captured_var in other_scope.captures:
                    if captured_var.scope_id == scope_id and captured_var.name in params:
                        if captured_var.name not in captured_params:
                            captured_params.append(captured_var.name)
        return captured_params

    def _generate_captured_param_setup(self, params: list[str], captured_params: list[str]) -> list[CStmt]:
        """Generate statements to move captured parameters into the captured arena"""
        stmts = []
        for i, param in enumerate(params):
            if param in captured_params:
                # This parameter is captured - extract from args and store in arena
                cap_idx_var = f"_cap_idx_{param}"
                self.capture_indices[(self.current_scope_id, param)] = cap_idx_var

                # Track that this variable is a pointer
                if self.current_scope_id not in self.captured_ptr_vars:
                    self.captured_ptr_vars[self.current_scope_id] = set()
                self.captured_ptr_vars[self.current_scope_id].add(param)

                # Extract parameter from args
                param_extract = CLiteral(f"(args.num > {i}) ? args.elems[{i}] : T_NULL", TVALUE)

                # uint16_t _cap_idx_param = _alloc_captured(extracted_param);
                stmts.append(CDeclare(
                    CVar(cap_idx_var, CType("uint16_t")),
                    CFunctionCall("_alloc_captured", [param_extract]),
                    direct_init=True
                ))

                # TValue_t* param = &_captured.captured[_cap_idx_param].value;
                ptr_expr = CLiteral(f"&_captured.captured[{cap_idx_var}].value", CType("TValue_t*"))
                stmts.append(CDeclare(
                    CVar(param, CType("TValue_t*")),
                    ptr_expr,
                    direct_init=True
                ))

        return stmts

    def _lower_block(self, block: Block) -> list[CStmt]:
        """Lower a block of statements"""
        stmts = []
        for stmt in block.stmts:
            stmts.extend(self._lower_stmt(stmt))
        return stmts

    def _lower_stmt(self, stmt: Stmt) -> list[CStmt]:
        """Lower a single statement to one or more C statements"""
        match stmt:
            case LocalDecl(names, values, resolved):
                stmts = []
                captured_vars = self._get_captured_vars_in_scope(self.current_scope_id)

                for i, lua_name in enumerate(names):
                    value = values[i] if i < len(values) else Nil()

                    # Get the c_name for this variable from the resolved VarInfo
                    var_info = resolved[i] if resolved else self._get_var_info(lua_name)
                    c_name = var_info.c_name

                    # Special handling for anonymous functions with captures
                    if isinstance(value, AnonymousFunction) and value.scope_id is not None:
                        scope = self.scopes[value.scope_id]
                        if scope.captures:
                            # This is a closure - handle it specially
                            anon_name = f"_anon_{self.next_temp}"
                            self.next_temp += 1

                            # Lower the function body
                            prev_scope = self.current_scope_id
                            self.current_scope_id = value.scope_id

                            # Handle captured parameters
                            captured_params = self._get_captured_params(value.scope_id, value.params)
                            param_setup = self._generate_captured_param_setup(value.params, captured_params)

                            func_body = param_setup + self._lower_block(value.body)
                            self.current_scope_id = prev_scope

                            # Create function def
                            func_def = CFunctionDef(
                                name=anon_name,
                                params=value.params,
                                body=func_body,
                                captures=[v.c_name for v in scope.captures],
                                captured_params=captured_params
                            )
                            self.c_functions.append(func_def)

                            # Generate closure creation (no GC - closures manage their own refcounting)
                            closure_expr = CLiteral(f"TCLOSURE({anon_name}, {len(scope.captures)})", TVALUE)
                            stmts.append(CDeclare(CVar(c_name, TVALUE), closure_expr, direct_init=True))

                            stmts.extend(self._set_closure_captures(c_name, scope))

                            continue

                    value_expr = self._lower_expr(value)

                    if lua_name in captured_vars:
                        # This variable is captured by nested functions
                        # Allocate in captured arena
                        cap_idx_var = f"_cap_idx_{c_name}"
                        self.capture_indices[(self.current_scope_id, lua_name)] = cap_idx_var

                        # Track that this variable is a pointer (use c_name)
                        if self.current_scope_id not in self.captured_ptr_vars:
                            self.captured_ptr_vars[self.current_scope_id] = set()
                        self.captured_ptr_vars[self.current_scope_id].add(c_name)

                        # uint16_t _cap_idx_varname = _alloc_captured(value);
                        stmts.append(CDeclare(
                            CVar(cap_idx_var, CType("uint16_t")),
                            CFunctionCall("_alloc_captured", [value_expr]),
                            direct_init=True
                        ))

                        # TValue_t* varname = &_captured.captured[_cap_idx_varname].value;
                        # Use CType("TValue_t*") so code generator knows it's a pointer
                        ptr_expr = CLiteral(f"&_captured.captured[{cap_idx_var}].value", CType("TValue_t*"))
                        stmts.append(CDeclare(
                            CVar(c_name, CType("TValue_t*")),
                            ptr_expr,
                            direct_init=True
                        ))
                    else:
                        # Regular local variable
                        stmts.append(CDeclare(CVar(c_name, TVALUE, CVarQualifier.GC), value_expr))
                return stmts

            case Assign(targets, values):
                stmts = []
                for i, target in enumerate(targets):
                    value = values[i] if i < len(values) else Nil()

                    # Special handling for anonymous functions with captures
                    if isinstance(value, AnonymousFunction) and value.scope_id is not None:
                        scope = self.scopes[value.scope_id]
                        if scope.captures:
                            # Generate the anonymous function
                            anon_name = f"_anon_{self.next_temp}"
                            self.next_temp += 1

                            # Lower function body
                            prev_scope = self.current_scope_id
                            self.current_scope_id = value.scope_id

                            # Handle captured parameters
                            captured_params = self._get_captured_params(value.scope_id, value.params)
                            param_setup = self._generate_captured_param_setup(value.params, captured_params)

                            func_body = param_setup + self._lower_block(value.body)
                            self.current_scope_id = prev_scope

                            # Create function def
                            func_def = CFunctionDef(
                                name=anon_name,
                                params=value.params,
                                body=func_body,
                                captures=[v.c_name for v in scope.captures],
                                captured_params=captured_params
                            )
                            self.c_functions.append(func_def)

                            num_captures = len(scope.captures)

                            # Generate assignment with TCLOSURE
                            closure_expr = CLiteral(f"TCLOSURE({anon_name}, {num_captures})", TVALUE)

                            # Determine target variable name for set_closure_arg calls
                            target_var_name = None
                            match target:
                                case NameRef(name, resolved):
                                    c_name = resolved.c_name if resolved else name
                                    if resolved and resolved.kind == VarKind.GLOBAL:
                                        if name not in self.globals:
                                            self.globals.append(name)
                                    var_type = self._get_var_type(c_name)
                                    stmts.append(CAssign(CVar(c_name, var_type), closure_expr))
                                    target_var_name = c_name

                                case TableAccess(table, key, is_dot):
                                    # For table assignments, we need to create a temp variable
                                    temp_var = f"_tmp{self.next_temp}"
                                    self.next_temp += 1
                                    stmts.append(CDeclare(CVar(temp_var, TVALUE, CVarQualifier.GC), closure_expr))
                                    target_var_name = temp_var

                                    # Then assign to table
                                    table_expr = self._lower_expr(table)
                                    key_expr = self._lower_expr(key)
                                    call = CFunctionCall("set_tabvalue", [table_expr, key_expr, CVarRef(CVar(temp_var, TVALUE))])
                                    stmts.append(CExprStmt(call, needs_cleanup=False))

                            stmts.extend(self._set_closure_captures(target_var_name, scope))

                            continue  # Skip normal processing

                    match target:
                        case NameRef(name, resolved):
                            c_name = resolved.c_name if resolved else name
                            if resolved and resolved.kind == VarKind.GLOBAL:
                                if name not in self.globals:
                                    self.globals.append(name)

                            value_expr = self._lower_expr(value)
                            var_type = self._get_var_type(c_name)
                            stmts.append(CAssign(CVar(c_name, var_type), value_expr))

                        case TableAccess(table, key, is_dot):
                            value_expr = self._lower_expr(value)
                            table_expr = self._lower_expr(table)
                            key_expr = self._lower_expr(key)
                            call = CFunctionCall("set_tabvalue", [table_expr, key_expr, value_expr])
                            stmts.append(CExprStmt(call, needs_cleanup=False))
                return stmts

            case CompoundAssign(target, op, value):
                # a += b  ->  a = a + b
                # t.x += b  ->  t.x = t.x + b
                match target:
                    case NameRef(name, resolved):
                        c_name = resolved.c_name if resolved else name
                        var_type = self._get_var_type(c_name)
                        left = CVarRef(CVar(c_name, var_type))
                        right = self._lower_expr(value)
                        result = self._lower_binop(op, left, right)
                        return [CAssign(CVar(c_name, var_type), result)]
                    case TableAccess(table, key, is_dot):
                        table_expr = self._lower_expr(table)
                        key_expr = self._lower_expr(key)
                        left = CFunctionCall("get_tabvalue", [table_expr, key_expr])
                        right = self._lower_expr(value)
                        result = self._lower_binop(op, left, right)
                        set_call = CFunctionCall("set_tabvalue", [table_expr, key_expr, result])
                        return [CExprStmt(set_call, needs_cleanup=False)]
                    case other:
                        raise ValueError(f"not handled: {other}")

            case FunctionDef(name_parts, is_method, params, body, scope_id):
                base_func_name = "_".join(name_parts)

                # Get captures from scope
                captures = []
                if scope_id is not None:
                    scope = self.scopes[scope_id]
                    captures = [v.c_name for v in scope.captures]

                # For local functions with captures, use a different C function name to avoid shadowing
                is_local = (not self._in_global_function() and len(name_parts) == 1)
                if is_local and captures:
                    func_name = f"{base_func_name}_fn"
                else:
                    func_name = base_func_name

                # Lower function body
                prev_scope = self.current_scope_id
                self.current_scope_id = scope_id

                # Handle captured parameters - move them to captured arena
                captured_params = self._get_captured_params(scope_id, params)
                param_setup = self._generate_captured_param_setup(params, captured_params)

                func_body = param_setup + self._lower_block(body)
                self.current_scope_id = prev_scope

                # Create function def
                func_def = CFunctionDef(
                    name=func_name,
                    params=params,
                    body=func_body,
                    captures=captures,
                    captured_params=captured_params
                )
                self.c_functions.append(func_def)

                # If function has dotted name (e.g., vector.new or vector:method),
                # generate assignment: table.key = TFUN(func_name)
                if len(name_parts) > 1:
                    # Build table access from all but last part
                    table = NameRef(name_parts[0])
                    for part in name_parts[1:-1]:
                        table = TableAccess(table, String(part), True)

                    # Key is the last part
                    key = String(name_parts[-1])

                    # Value is TFUN(func_name) or TCLOSURE if it has captures
                    if captures:
                        # For dotted names with captures, we need to create a temporary closure
                        stmts = []
                        temp = self._new_temp()

                        # Create the closure
                        closure_expr = CLiteral(f"TCLOSURE({func_name}, {len(captures)})", TVALUE)
                        stmts.append(CDeclare(CVar(temp, TVALUE), closure_expr, direct_init=True))

                        stmts.extend(self._set_closure_captures(temp, scope))

                        # Assign to table
                        table_expr = self._lower_expr(table)
                        key_expr = self._lower_expr(key)
                        call = CFunctionCall("set_tabvalue", [table_expr, key_expr, CVarRef(CVar(temp, TVALUE))])
                        stmts.append(CExprStmt(call, needs_cleanup=False))
                        return stmts
                    else:
                        func_value = CLiteral(f"TFUN({func_name})", TVALUE)

                    # Generate set_tabvalue call
                    table_expr = self._lower_expr(table)
                    key_expr = self._lower_expr(key)
                    call = CFunctionCall("set_tabvalue", [table_expr, key_expr, func_value])
                    return [CExprStmt(call, needs_cleanup=False)]

                # For simple named functions (not dotted), check if they need closure setup
                if len(name_parts) == 1 and captures:
                    # This is a local or global function with captures
                    # Determine if it's global or local
                    is_global = self._in_global_function()
                    var_name = base_func_name

                    stmts = []

                    if is_global:
                        # For global functions, we need to generate assignment to the global var
                        # The global variable declaration will be handled elsewhere
                        closure_expr = CLiteral(f"TCLOSURE({func_name}, {len(captures)})", TVALUE)
                        stmts.append(CAssign(CVar(var_name, TVALUE), closure_expr))
                    else:
                        # For local functions, declare the variable
                        closure_expr = CLiteral(f"TCLOSURE({func_name}, {len(captures)})", TVALUE)
                        stmts.append(CDeclare(CVar(var_name, TVALUE), closure_expr, direct_init=True))

                    stmts.extend(self._set_closure_captures(var_name, scope))

                    return stmts

                return []

            case If(condition, then_block, elseif_parts, else_block, then_scope_id, elseif_scope_ids, else_scope_id):
                cond_expr = self._lower_expr(condition)
                cond_expr = CFunctionCall("__bool_fast", [cond_expr])

                then_stmts = self._lower_block_in_scope(then_block, then_scope_id)

                # Start with the final else block (or empty)
                else_stmts = self._lower_block_in_scope(else_block, else_scope_id) if else_block else []

                # Build nested ifs from elseifs in reverse order
                elif_scopes = elseif_scope_ids or [None] * len(elseif_parts)
                for (elif_cond, elif_block), elif_scope_id in reversed(list(zip(elseif_parts, elif_scopes))):
                    elif_cond_expr = self._lower_expr(elif_cond)
                    elif_cond_expr = CFunctionCall("__bool_fast", [elif_cond_expr])
                    elif_then = self._lower_block_in_scope(elif_block, elif_scope_id)
                    else_stmts = [CIf(elif_cond_expr, elif_then, else_stmts)]

                return [CIf(cond_expr, then_stmts, else_stmts)]

            case While(condition, body, body_scope_id):
                cond_expr = self._lower_expr(condition)
                cond_expr = CFunctionCall("__bool_fast", [cond_expr])
                body_stmts = self._lower_block_in_scope(body, body_scope_id)
                return [CWhile(cond_expr, body_stmts)]

            case ForNum(var, start, stop, step, body, scope_id):
                # For now, lower to while loop with manual iteration
                # TODO: optimize to actual C for loop
                start_expr = self._lower_expr(start)
                stop_expr = self._lower_expr(stop)
                step_expr = self._lower_expr(step) if step else CLiteral("TNUM8(1)", TVALUE)

                # Check if loop variable is captured
                captured_vars = self._get_captured_vars_in_scope(scope_id) if scope_id else set()

                stmts = []

                # Declare loop variable (captured or regular)
                if var in captured_vars:
                    # Captured loop variable
                    cap_idx_var = f"_cap_idx_{var}"
                    self.capture_indices[(scope_id, var)] = cap_idx_var

                    # Track that this variable is a pointer
                    if scope_id not in self.captured_ptr_vars:
                        self.captured_ptr_vars[scope_id] = set()
                    self.captured_ptr_vars[scope_id].add(var)

                    stmts.append(CDeclare(
                        CVar(cap_idx_var, CType("uint16_t")),
                        CFunctionCall("_alloc_captured", [start_expr]),
                        direct_init=True
                    ))
                    ptr_expr = CLiteral(f"&_captured.captured[{cap_idx_var}].value", CType("TValue_t*"))
                    stmts.append(CDeclare(
                        CVar(var, CType("TValue_t*")),
                        ptr_expr,
                        direct_init=True
                    ))
                else:
                    # Regular loop variable
                    stmts.append(CDeclare(CVar(var, TVALUE, CVarQualifier.GC), start_expr))

                stop_var = self._new_temp()
                stmts.append(CDeclare(CVar(stop_var, TVALUE, CVarQualifier.GC), stop_expr))

                # Condition: var <= stop (or >= if step < 0)
                var_type = CType("TValue_t*") if var in captured_vars else TVALUE
                cond = CFunctionCall("_leq", [CVarRef(CVar(var, var_type)), CVarRef(CVar(stop_var, TVALUE))])
                cond = CFunctionCall("__bool_fast", [cond])

                body_stmts = self._lower_block_in_scope(body, scope_id)
                # Increment: var = var + step
                increment = CFunctionCall("_add", [CVarRef(CVar(var, var_type)), step_expr])
                body_stmts.append(CAssign(CVar(var, var_type), increment))

                stmts.append(CWhile(cond, body_stmts))
                # Wrap in a block to avoid variable redefinition across multiple loops
                return [CBlock(stmts)]

            case ForIn(vars, iterator, body, scope_id):
                is_kv_iterator = len(vars) > 1

                # Determine iterator type
                iter_func = None
                table_expr = iterator
                if isinstance(iterator, FunctionCall) and isinstance(iterator.func, NameRef):
                    iter_func = iterator.func.name
                    if iter_func in ("all", "pairs", "ipairs") and len(iterator.args) > 0:
                        table_expr = iterator.args[0]

                iter_var = "_iter"
                idx_var = "__i"
                stmts = []

                # TValue_t gc _iter = table;
                iter_expr = self._lower_expr(table_expr)
                stmts.append(CDeclare(CVar(iter_var, TVALUE, CVarQualifier.GC), iter_expr))

                if is_kv_iterator:
                    if iter_func == "pairs":
                        # pairs(t): iterate all internal slots
                        # Table_t* _tab = GETTAB(_iter);
                        tab_var = "_tab"
                        stmts.append(CDeclare(
                            CVar(tab_var, CType("Table_t", is_pointer=True)),
                            CFunctionCall("GETTAB", [CVarRef(CVar(iter_var, TVALUE))]),
                            direct_init=True
                        ))

                        # uint16_t max = _tab->kvp.len;
                        max_var = self._new_temp()
                        stmts.append(CDeclare(
                            CVar(max_var, CType("uint16_t")),
                            CLiteral(f"{tab_var}->kvp.len", CType("uint16_t")),
                            direct_init=True
                        ))

                        # Body: TValue_t k = _get_key_at(_tab, __i);
                        #       if(k.tag != NUL) { TValue_t v = _get_val_at(_tab, __i); ... }
                        for_body = []

                        # Declare key (no gc - just reading from table internal storage)
                        key_var = vars[0]
                        for_body.append(CDeclare(
                            CVar(key_var, TVALUE),
                            CLiteral(f"_get_key_at({tab_var}, {idx_var})", TVALUE),
                            direct_init=True
                        ))

                        # if(k.tag != NUL) { ... }
                        if_condition = CBinOp("!=",
                                             CFieldAccess(CVarRef(CVar(key_var, TVALUE)), "tag"),
                                             CLiteral("NUL", CType("int")))

                        if_body = []
                        # Declare value (no gc - just reading from table internal storage)
                        val_var = vars[1] if len(vars) > 1 else "_"
                        if_body.append(CDeclare(
                            CVar(val_var, TVALUE),
                            CLiteral(f"_get_val_at({tab_var}, {idx_var})", TVALUE),
                            direct_init=True
                        ))

                        # Original loop body
                        if_body.extend(self._lower_block_in_scope(body, scope_id))

                        for_body.append(CIf(if_condition, if_body, []))

                        stmts.append(self._make_for_loop(idx_var, CType("uint16_t"), "0", max_var, "<", for_body))
                    else:
                        # ipairs(t) with k,v: iterate sequential numeric keys
                        max_var = self._new_temp()
                        stmts.append(CDeclare(
                            CVar(max_var, CType("int16_t")),
                            CFunctionCall("_sequential_until", [CVarRef(CVar(iter_var, TVALUE))]),
                            direct_init=True
                        ))

                        # Body: TValue_t gc k = TNUM(__i); TValue_t gc v = get_tabvalue(_iter, k);
                        for_body = []
                        key_var = vars[0]
                        val_var = vars[1]

                        # k = TNUM(__i)
                        for_body.append(CDeclare(
                            CVar(key_var, TVALUE, CVarQualifier.GC),
                            CLiteral(f"TINT({idx_var})", TVALUE)
                        ))

                        # v = get_tabvalue(_iter, k)
                        for_body.append(CDeclare(
                            CVar(val_var, TVALUE, CVarQualifier.GC),
                            CFunctionCall("get_tabvalue", [CVarRef(CVar(iter_var, TVALUE)), CVarRef(CVar(key_var, TVALUE))])
                        ))

                        # Original loop body
                        for_body.extend(self._lower_block_in_scope(body, scope_id))

                        stmts.append(self._make_for_loop(idx_var, CType("int16_t"), "1", max_var, "<=", for_body))

                else:
                    # all(t) or ipairs(t): iterate sequential numeric keys
                    # int16_t max = _sequential_until(_iter);
                    max_var = self._new_temp()
                    stmts.append(CDeclare(
                        CVar(max_var, CType("int16_t")),
                        CFunctionCall("_sequential_until", [CVarRef(CVar(iter_var, TVALUE))]),
                        direct_init=True
                    ))

                    # Body: TValue_t gc item = get_tabvalue(_iter, TNUM(__i));
                    for_body = []
                    item_var = vars[0]
                    for_body.append(CDeclare(
                        CVar(item_var, TVALUE, CVarQualifier.GC),
                        CFunctionCall("get_tabvalue", [
                            CVarRef(CVar(iter_var, TVALUE)),
                            CLiteral(f"TINT({idx_var})", TVALUE)
                        ])
                    ))

                    # Original loop body
                    for_body.extend(self._lower_block_in_scope(body, scope_id))

                    stmts.append(self._make_for_loop(idx_var, CType("int16_t"), "1", max_var, "<=", for_body))

                return [CBlock(stmts)]

            case Return(values):
                if not values:
                    return [CReturn(CLiteral("T_NULL", TVALUE))]
                elif len(values) == 1:
                    return [CReturn(self._lower_expr(values[0]))]
                else:
                    # Multiple returns: create array
                    # TODO: handle multiple returns properly
                    return [CReturn(self._lower_expr(values[0]))]

            case ExprStmt(expr):
                lowered = self._lower_expr(expr)
                return [CExprStmt(lowered, needs_cleanup=self._needs_cleanup(lowered))]

            case FunctionCall(func, args):
                lowered = self._lower_expr(stmt)
                return [CExprStmt(lowered, needs_cleanup=self._needs_cleanup(lowered))]

            case MethodCall(obj, method, args):
                lowered = self._lower_expr(stmt)
                return [CExprStmt(lowered, needs_cleanup=self._needs_cleanup(lowered))]

        return []

    def _lower_expr(self, expr: Expr) -> CExpr:
        """Lower an expression to C IR"""
        match expr:
            case NameRef(name, resolved):
                c_name = resolved.c_name if resolved else name
                return CVarRef(CVar(c_name, self._get_var_type(c_name)))

            case Number(value):
                return self._number_literal(const_fold.literal(value))

            case String(value):
                # Use hoisted string constant
                var_name = self._get_string_constant(value)
                return CVarRef(CVar(var_name, TVALUE))

            case Bool(value):
                # Use compile-time constants T_TRUE/T_FALSE
                return CLiteral("T_TRUE" if value else "T_FALSE", TVALUE)

            case Nil():
                return CLiteral("T_NULL", TVALUE)

            case BinOp(op, left, right):
                constant = self._const_number(expr)
                if constant is not None:
                    return self._number_literal(constant)
                if op in const_fold.COMPARISON:
                    left_value = self._const_number(left)
                    right_value = self._const_number(right)
                    if left_value is not None and right_value is not None:
                        return CLiteral("T_TRUE" if const_fold.COMPARISON[op](left_value, right_value) else "T_FALSE", TVALUE)
                left_expr = self._lower_expr(left)
                right_expr = self._lower_expr(right)
                return self._lower_binop(op, left_expr, right_expr)

            case UnOp(op, operand):
                # Optimize unary minus on numeric literals at compile time
                constant = self._const_number(expr)
                if constant is not None:
                    return self._number_literal(constant)

                operand_expr = self._lower_expr(operand)
                return self._lower_unop(op, operand_expr)

            case TableConstructor(fields, size_hint):
                # After normalization, all tables are hoisted with fields=[]
                assert not fields, "Non-empty tables should be normalized away"
                size = str(size_hint) if size_hint is not None else "0"
                return CFunctionCall("make_table", [CLiteral(size, INT)])

            case TableAccess(table, key, is_dot):
                table_expr = self._lower_expr(table)
                key_expr = self._lower_expr(key)
                return CFunctionCall("get_tabvalue", [table_expr, key_expr])

            case FunctionCall(func, args):
                arg_exprs = [self._lower_expr(arg) for arg in args]

                if isinstance(func, NameRef) and func.name in self.varargs_builtins:
                    return CFunctionCall("CALL", [CLiteral(self.varargs_builtins[func.name], TVALUE)] + arg_exprs)

                if isinstance(func, NameRef) and func.name in self.direct_call_builtins:
                    func_name = f"_{func.name}" if func.name in self.underscore_builtins else func.name
                    return CFunctionCall(func_name, arg_exprs)

                func_expr = self._lower_expr(func)
                return CFunctionCall("CALL", [func_expr] + arg_exprs)

            case MethodCall(obj, method, args):
                obj_expr = self._lower_expr(obj)
                method_key = CLiteral(f'TSTR("{method}")', TVALUE)
                func_expr = CFunctionCall("get_tabvalue", [obj_expr, method_key])
                arg_exprs = [obj_expr] + [self._lower_expr(arg) for arg in args]
                return CFunctionCall("CALL", [func_expr] + arg_exprs)

            case AnonymousFunction(params, body, scope_id):
                # Generate unique name for anonymous function
                anon_name = f"_anon_{self.next_temp}"
                self.next_temp += 1

                # Get captures
                captures = []
                if scope_id is not None:
                    scope = self.scopes[scope_id]
                    captures = [v.c_name for v in scope.captures]

                # Lower function body
                prev_scope = self.current_scope_id
                self.current_scope_id = scope_id
                func_body = self._lower_block(body)
                self.current_scope_id = prev_scope

                # Create function def
                func_def = CFunctionDef(
                    name=anon_name,
                    params=params,
                    body=func_body,
                    captures=captures
                )
                self.c_functions.append(func_def)

                # Generate closure creation
                if not captures:
                    # No captures: TFUN(func_name)
                    return CLiteral(f"TFUN({anon_name})", TVALUE)
                else:
                    # Has captures - this should have been hoisted by normalizer
                    # But if we get here, error with a helpful message
                    raise AssertionError(f"Anonymous function with captures should have been hoisted by normalizer: {anon_name}")

        assert False, f"{expr} unhandled"

    def _lower_binop(self, op: str, left: CExpr, right: CExpr) -> CExpr:
        """Lower binary operation to runtime call"""
        op_map = {
            '+': '_add_fast',
            '-': '_sub_fast',
            '*': '_mult_fast',
            '/': '_div',
            '%': '_mod',
            '\\': '_floor_div',
            '^': '_pow',
            '..': '_concat',
            '==': '_equal_fast',
            '~=': '_notequal',
            '!=': '_notequal',
            '<': '_lt_fast',
            '<=': '_leq_fast',
            '>': '_gt_fast',
            '>=': '_geq_fast',
        }

        assert op in op_map, f"binary operator {op!r} has no runtime implementation"
        return CFunctionCall(op_map[op], [left, right])

    def _lower_unop(self, op: str, operand: CExpr) -> CExpr:
        """Lower unary operation to runtime call"""
        op_map = {
            '-': '_invert_sign',
            'not': '_not',
            '#': '_length',
        }

        assert op in op_map, f"unary operator {op!r} has no runtime implementation"
        return CFunctionCall(op_map[op], [operand])
