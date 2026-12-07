from dataclasses import dataclass, field
from functools import cache
from itertools import repeat
from typing import Iterable, Iterator, Optional

from . import ir
from .builtin_facts import Builtin, Retains
from .calls import Callees, call_components
from .flow_facts import FunctionFacts, operation_key
from .layout import MAX_KEYS
from .resolve import LocalRef


@dataclass(frozen=True)
class Parameter:
    index: int


@dataclass(frozen=True)
class Allocation:
    site: int
    path: tuple[int, ...] = ()
    # origins are hashed at every set operation, and a dataclass would hash the call path each time
    hashed: int = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "hashed", hash((self.site, self.path)))

    def __hash__(self) -> int:
        return self.hashed


@dataclass(frozen=True)
class External:
    pass


@dataclass(frozen=True)
class Variadic:
    pass


@dataclass(frozen=True)
class Projection:
    owner: "Origin"
    key: Optional[bytes | int]
    # a dataclass would hash the whole chain of owners each time
    hashed: int = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "hashed", hash((self.owner, self.key)))

    def __hash__(self) -> int:
        return self.hashed


Origin = Parameter | Allocation | External | Projection | Variadic
Origins = frozenset[Origin]
EXTERNAL = External()
VARIADIC = Variadic()
EMPTY: Origins = frozenset()
FOREIGN: Origins = frozenset({EXTERNAL})


@dataclass(frozen=True)
class Object:
    # None: an allocation a callee stores elsewhere, which no storage at the call can hold
    expression: Optional[int]
    region: tuple[int, ...]
    fields: int


@dataclass
class FunctionStorage:
    objects: dict[Allocation, Object] = field(default_factory=dict)
    contents: dict[Origin, dict[Optional[bytes | int], Origins]] = field(default_factory=dict)
    results: Origins = EMPTY
    retained: Origins = FOREIGN
    local: dict[int, int] = field(default_factory=dict)
    # objects that outlive the iteration of the loop building them while staying in the frame, and the sites of
    # those that nothing else keeps, which take new storage each time they're built
    lingering: Origins = EMPTY
    arena: dict[int, int] = field(default_factory=dict)
    returned: frozenset[int] = frozenset()
    # the sites of the objects that can hold one the frame keeps: only those nothing retains and no caller can
    # reach, wherever they are placed themselves, as anything else holding it would outlive it
    frame_holders: frozenset[int] = frozenset()
    result_fields: int = 0
    disabled: bool = False
    # IR value -> what it can be, once the analysis has settled
    values: dict[ir.Value, Origins] = field(default_factory=dict)
    # what a caller can reach, once found: every call of the function asks, at each round of its caller
    visible: Optional[Origins] = field(default=None, compare=False, repr=False)
    # by owner, its keys grouped by the set they hold, once found: a call writes the keys holding one set together
    grouped: dict[Origin, tuple[tuple[Origins, tuple[Optional[bytes | int], ...]], ...]] = \
        field(default_factory=dict, compare=False, repr=False)

    def reach_from_outside(self, params: int) -> Origins:
        """What the function's results and its `params` parameters reach, once its analysis is done."""
        if self.visible is None:
            self.visible = self.reach(self.results | frozenset(Parameter(i) for i in range(params)))
        return self.visible

    def held_by(self, owner: Origin) -> tuple[tuple[Origins, tuple[Optional[bytes | int], ...]], ...]:
        """What owner's keys hold, once the analysis is done, each set with the keys holding it."""
        found = self.grouped.get(owner)
        if found is None:
            keys: dict[int, tuple[Origins, list[Optional[bytes | int]]]] = {}
            for key, values in self.contents.get(owner, {}).items():
                keys.setdefault(id(values), (values, []))[1].append(key)
            found = self.grouped[owner] = tuple((values, tuple(held)) for values, held in keys.values())
        return found

    def cyclic(self, candidates: Iterable[Origin]) -> set[Origin]:
        """The candidates that what they hold leads back to, found by the strongly connected components of what
        holds what (Tarjan's), as following what each one reaches on its own goes through the others again."""
        def successors(origin: Origin) -> set[Origin]:
            # fields often hold the very same set, taken in once
            return set().union(*{id(values): values for values in self.contents.get(origin, {}).values()}.values())

        order: dict[Origin, int] = {}
        low: dict[Origin, int] = {}
        stack: list[Origin] = []
        on_stack: set[Origin] = set()
        found: set[Origin] = set()

        def visit(origin: Origin, work: list):
            order[origin] = low[origin] = len(order)
            stack.append(origin)
            on_stack.add(origin)
            work.append((origin, iter(successors(origin))))

        for root in candidates:
            if root in order:
                continue
            work: list[tuple[Origin, Iterator[Origin]]] = []
            visit(root, work)
            while work:
                origin, pending = work[-1]
                descended = False
                for value in pending:
                    if value not in order:
                        visit(value, work)
                        descended = True
                        break
                    if value in on_stack:
                        low[origin] = min(low[origin], order[value])
                if descended:
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[origin])
                if low[origin] != order[origin]:
                    continue
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == origin:
                        break
                if len(component) > 1 or origin in successors(origin):
                    found.update(component)
        return found & set(candidates)

    def reach(self, roots: Origins) -> Origins:
        seen = set(roots)
        pending = list(roots)
        # fields often hold the very same set, whose values are all seen once it has been gone through
        gone_through: dict[int, Origins] = {}
        while pending:
            for values in self.contents.get(pending.pop(), {}).values():
                if id(values) in gone_through:
                    continue
                gone_through[id(values)] = values
                for value in values - seen:
                    seen.add(value)
                    pending.append(value)
        return frozenset(seen)


class StorageAnalysis:
    def __init__(self, functions: dict[int, ir.Function], resumable: set[int], invocations: dict[int, FunctionFacts],
                 callees: dict[int, dict[ir.Value, Callees]], facts: dict[str, Builtin],
                 metamethod_calls: dict[int, dict[ir.Value, int]], direct_calls: dict[int, dict[ir.Value, int]]):
        self.functions = functions
        # calls through a value that surely reach one cart function, by their result
        self.direct_calls = direct_calls
        # operators that surely call one cart function as their metamethod, by their result
        self.metamethod_calls = metamethod_calls
        self.facts = facts
        self.resumable = resumable
        self.invocations = invocations
        self.callees = callees
        self.summaries: dict[int, FunctionStorage] = {}
        # The functions that call each other, directly or through others, are analysed together: a call between
        # them takes what the callee was last found to do, starting from nothing, and all of them are analysed
        # again until none of that changes. Each one's summary is what it does whichever of them is called first,
        # which analysing each call of one by what the others were found to do with it on the stack can't give
        # without going through every order of their calls.
        self.components = {member: component for component in call_components(functions, {
            function: [*(callee for found in callees.get(function, {}).values() for callee in found.functions),
                       *metamethod_calls.get(function, {}).values()] for function in functions})
            for member in component.members}
        self.provisional: dict[int, FunctionStorage] = {}
        # one object for each origin: the same objects named again at each call and each round are found in sets
        # by identity, without comparing their fields
        self.origins: dict[Origin, Origin] = {}
        self.sets: dict[Origins, Origins] = {}

    def origin(self, origin: Origin) -> Origin:
        return self.origins.setdefault(origin, origin)

    def interned(self, origins: Origins) -> Origins:
        """One object for each set of origins a field holds: the summaries of functions that reach the same
        objects hold the same sets in many fields, and a copy in each would take memory with their product."""
        return self.sets.setdefault(origins, origins)

    def function_id(self, ident: int) -> FunctionStorage:
        if ident in self.summaries:
            return self.summaries[ident]
        if ident in self.provisional:
            return self.provisional[ident]
        component = self.components[ident]
        for member in component.members:
            self.provisional[member] = FunctionStorage(retained=EMPTY)
        for rounds in range(100):
            changed = False
            for member in component.members:
                result = _Function(self, self.functions[member]).analyze()
                previous = self.provisional[member]
                self.provisional[member] = result
                changed |= (previous.results, previous.retained, previous.contents) != \
                    (result.results, result.retained, result.contents)
            # a function calling none of its component's, itself included, reads no provisional summary: what one
            # round found is what another would
            if not changed or not component.recursive:
                break
        else:
            raise AssertionError(f"storage of recursive functions {sorted(self.functions[m].index for m in component.members)} "
                                 f"never settled")
        for member in component.members:
            self.summaries[member] = self.provisional.pop(member)
        return self.summaries[ident]


@dataclass(frozen=True)
class _Applied:
    summary: FunctionStorage
    # what each argument was
    passed: tuple[Origins, ...]
    # when it was applied, and the owners substituting the summary's projections read
    clock: int
    read: tuple[Origins, ...]


class _Function:
    def __init__(self, analysis: StorageAnalysis, function: ir.Function):
        self.analysis = analysis
        self.function = function
        self.result = FunctionStorage(disabled=function.index in analysis.resumable or function.has_goto)
        self.env = {binding: frozenset({Parameter(i)}) for i, binding in enumerate(function.params)}
        self.values: dict[ir.Value, Origins] = {}
        # the writes made so far: contents only grow, so one made again adds nothing. Each round of the analysis
        # makes every call's writes again, each of many values into many owners. By owners and keys, every value
        # written to them, which a write of only some of those adds nothing to either.
        self.written: dict[tuple[Origins, tuple[Optional[bytes | int], ...]], Origins] = {}
        # likewise each read made so far, with when it was made, and when each owner's contents last grew: a read
        # of owners none of whose contents grew since gives what it gave then, and does nothing more
        self.reads: dict[tuple[Origins, Optional[bytes | int]], tuple[Origins, int]] = {}
        self.grown: dict[Origin, int] = {}
        self.clock = 0
        # by call and callee, the last time the call applied the callee's summary
        self.applied: dict[tuple[ir.Value, int], _Applied] = {}
        self.constants = function.constants
        self.regions = function.regions

    def get(self, value: ir.Value) -> Origins:
        return self.values.get(value, EMPTY)

    def put(self, value: ir.Value, origins: Origins):
        self.values[value] = self.get(value) | origins

    def analyze(self) -> FunctionStorage:
        previous = None
        while previous != (self.env, self.values, self.result.contents, self.result.results, self.result.retained):
            previous = (dict(self.env), dict(self.values), {k: dict(v) for k, v in self.result.contents.items()},
                        self.result.results, self.result.retained)
            for block in self.function.blocks:
                for operation in block.operations:
                    self.operation(operation)
                if isinstance(block.end, ir.Return):
                    for value in block.end.values.values():
                        self.result.results |= self.get(value)
            self.retain(self.result.reach(self.result.retained))
        cyclic = self.result.cyclic(self.result.objects)
        self.retain(self.result.reach(frozenset(cyclic)))
        retained = self.result.reach(self.result.retained)
        self.result.retained = retained
        outward = self.result.reach(self.result.results | frozenset(Parameter(i) for i in range(len(self.function.params))) | frozenset({VARIADIC}))
        placements = {}
        for origin, obj in self.result.objects.items():
            if obj.expression is not None:
                placements.setdefault(obj.expression, []).append(origin)
        # what a lingering object holds lingers with it
        lingering = self.result.reach(self.result.lingering)
        for expression, origins in placements.items():
            if not self.result.disabled and all(o not in retained and o not in outward and self.result.objects[o].fields for o in origins):
                fields = max(self.result.objects[o].fields for o in origins)
                if any(o in lingering for o in origins):
                    self.result.arena[expression] = fields
                else:
                    self.result.local[expression] = fields
        fresh = [o for o in self.result.results if isinstance(o, Allocation)]
        sites = {self.result.objects[o].expression for o in fresh}
        tail_sites = {block.end.source for block in self.function.blocks if isinstance(block.end, ir.Return)}
        one_result_storage = None not in sites and (len(sites) == 1 or sites <= tail_sites)
        if fresh and one_result_storage and not self.result.disabled and all(
                o not in retained and not self.result.objects[o].region and self.result.objects[o].fields
                for o in fresh):
            self.result.result_fields = max(self.result.objects[o].fields for o in fresh)
            self.result.returned = frozenset(self.result.objects[o].expression for o in fresh)
        # a result built where the caller says is in the caller's frame when the caller's storage is, and what the
        # caller passes can be in its own
        framed = {o for o, obj in self.result.objects.items() if obj.expression in self.result.local
                  or obj.expression in self.result.arena or obj.expression in self.result.returned}
        self.result.frame_holders = frozenset(
            o.site for o in self.result.objects if o not in retained and o not in outward
            and any(value in framed or isinstance(value, (Parameter, Projection, Variadic))
                    for values in self.result.contents.get(o, {}).values() for value in values))
        self.result.values = dict(self.values)
        return self.result

    def last_grown(self, owners: Origins) -> int:
        """When the contents of any of owners last grew."""
        return max(map(self.grown.get, owners, repeat(0)), default=0)

    def grow(self, owner: Origin):
        self.clock += 1
        self.grown[owner] = self.clock

    def read(self, owners: Origins, key) -> Origins:
        made = self.reads.get((owners, key))
        if made is not None and self.last_grown(owners) <= made[1]:
            return made[0]
        # gathered in one set: a union for each owner would copy what the others hold again each time. Fields hold
        # interned sets, and the many owners of a cart whose every value reaches every table hold the same ones,
        # which are taken in once
        values = set()
        gathered: dict[int, Origins] = {}
        for owner in owners:
            fields = self.result.contents.get(owner, {})
            for held in fields.values() if key is None else (fields.get(key, EMPTY), fields.get(None, EMPTY)):
                if id(held) not in gathered:
                    gathered[id(held)] = held
                    values.update(held)
            if not isinstance(owner, Allocation):
                depth, parent = 0, owner
                while isinstance(parent, Projection):
                    depth += 1
                    parent = parent.owner
                if depth >= 3:
                    # Widening a recursive field path must not hide aliases into the source object.
                    self.retain(frozenset({parent}))
                # below a parameter's own fields, one object stands for every field: naming each path would
                # multiply objects by the number of keys at every level, and their contents by that again
                projected = FOREIGN if owner == EXTERNAL or depth >= 3 else \
                    frozenset({self.analysis.origin(Projection(owner, key if depth == 0 else None))})
                values.update(projected)
                if owner != EXTERNAL:
                    contents = self.result.contents.setdefault(owner, {})
                    held = contents.get(key, EMPTY)
                    if not projected <= held:
                        contents[key] = self.analysis.interned(held | projected)
                        self.grow(owner)
        found = frozenset(values)
        self.reads[owners, key] = found, self.clock
        return found

    def linger(self, origins: Origins):
        self.result.lingering = self.result.lingering | origins

    def retain(self, origins: Origins):
        # Substitution can retain aliases while reading projections; evaluate it before merging retention.
        self.result.retained = self.result.retained | origins

    def index_key(self, owners: Origins, keys: Origins):
        # Escaped allocations can acquire metatables through aliases.
        if any(not isinstance(owner, Allocation) or owner in self.result.retained for owner in owners):
            self.retain(keys)

    def write(self, owners: Origins, keys: tuple[Optional[bytes | int], ...], values: Origins):
        before = self.written.get((owners, keys), EMPTY)
        if values <= before:
            return
        self.written[owners, keys] = before | values
        contents = self.result.contents
        # by the interned set an owner's field held, what it holds once written and what it gained, or the set itself
        # when values adds nothing to it: the many owners and keys holding the same set are compared with values once,
        # and an owner whose keys all hold sets values adds nothing to is passed over at once
        grown: dict[int, tuple[Origins, Origins, Origins]] = {}
        unchanged: dict[int, Origins] = {}
        # the regions of the owners whose new values went through linger already, by the set they held
        lingered: set[tuple[int, tuple[int, ...]]] = set()
        for owner in owners:
            # most writes find their owner there and add nothing: a call's summary is written again each round
            fields = contents.get(owner)
            if fields is None:
                fields = contents[owner] = {}
            if unchanged.keys() >= set(map(id, map(fields.get, keys))):
                continue
            changed = False
            for key in keys:
                held = fields.get(key, EMPTY)
                if id(held) in unchanged:
                    continue
                found = grown.get(id(held))
                if found is None:
                    # what the field already held was retained or not when it arrived, by regions that don't change
                    if values <= held:
                        unchanged[id(held)] = held
                        continue
                    found = grown[id(held)] = (held, self.analysis.interned(held | values), values - held)
                _, written, new = found
                fields[key] = written
                changed = True
                if owner == EXTERNAL:
                    self.retain(new)
                parent_region = self.result.objects[owner].region if isinstance(owner, Allocation) else ()
                if (id(held), parent_region) in lingered:
                    continue
                lingered.add((id(held), parent_region))
                self.linger(frozenset(value for value in new if isinstance(value, Allocation)
                                      and (region := self.result.objects[value].region)
                                      and parent_region[:len(region)] != region))
            if changed:
                self.grow(owner)

    def bind(self, binding, values: Origins):
        self.env[binding] = self.env.get(binding, EMPTY) | values
        for value in values:
            if isinstance(value, Allocation):
                region = self.result.objects[value].region
                if region and self.regions.get(binding, ())[:len(region)] != region:
                    self.linger(frozenset({value}))
        if isinstance(binding, LocalRef) and binding.var.captured:
            self.retain(values)

    def operation(self, op: ir.Operation):
        match op:
            case ir.Line():
                pass
            case ir.Constant(result, _):
                self.put(result, EMPTY)
            case ir.Load(result, binding):
                origins = self.env.get(binding, EMPTY) if isinstance(binding, (LocalRef, ir.Cell)) else FOREIGN
                # a closure sharing the variable can have stored anything in it
                if isinstance(binding, LocalRef) and binding.var.boxed:
                    origins |= FOREIGN
                self.put(result, origins)
            case ir.Store(binding, value):
                if isinstance(binding, (LocalRef, ir.Cell)):
                    self.bind(binding, self.get(value))
                else:
                    self.retain(self.get(value))
            case ir.Variadic(result):
                self.put(result, frozenset({VARIADIC}))
            case ir.Allocate(result, source, fields):
                origin = self.analysis.origin(Allocation(source.expression))
                # frame and caller storage hold at most MAX_KEYS fields: a bigger table is the heap's
                self.result.objects[origin] = Object(source.expression, source.region, fields if fields <= MAX_KEYS else 0)
                self.put(result, frozenset({origin}))
                if source.repeated:
                    self.linger(frozenset({origin}))
            case ir.LoadIndex(result, owner, key, mode):
                owners = self.get(owner)
                if mode == ir.IndexMode.LUA:
                    self.index_key(owners, self.get(key))
                facts = self.analysis.invocations[self.function.index].operation_facts[operation_key(op)]
                assert facts.local_access is not None
                # what an __index table gives comes from a metatable's contents, which setmetatable retained
                if facts.local_access.redirected.sites or facts.local_access.redirected.unknown:
                    self.put(result, FOREIGN)
                # an __index function is handed the table and the key, and can keep them
                if facts.invokes:
                    self.retain(owners | self.get(key))
                    self.put(result, FOREIGN)
                self.put(result, self.read(owners, self.constants.get(key)))
            case ir.StoreIndex(owner, key, value, mode):
                owners = self.get(owner)
                access = self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].local_access
                assert access is not None
                if access.invokes or access.redirected.sites or access.redirected.unknown:
                    self.retain(owners | self.get(key) | self.get(value))
                self.write(owners, (self.constants.get(key),), self.get(value))
                self.write(owners, (None,), self.get(key))
            case ir.Append(owner, value, _, _):
                self.write(self.get(owner), (None,), self.get(value))
            case ir.AppendResults(owner, _, bundle):
                self.write(self.get(owner), (None,), self.get(bundle))
            case ir.Random(result, owner):
                self.put(result, self.read(self.get(owner), None))
            case ir.SetMetatable(result, owner, metatable):
                # the table itself only reaches the cart's code through the operations that may run a metamethod,
                # which each retain what they hand it
                self.retain(self.get(metatable))
                self.put(result, self.get(owner))
            case ir.Compute(result, _, inputs) if result in self.analysis.metamethod_calls[self.function.index]:
                function = self.analysis.metamethod_calls[self.function.index][result]
                # the runtime passes a unary operator's operand twice
                operands = inputs if len(inputs) == 2 else inputs * 2
                self.call_function(result, ir.Arguments(operands), op.source, True, function)
            case ir.Compute(result, _, inputs):
                invokes_lua = self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].invokes
                if invokes_lua:
                    for value in inputs:
                        self.retain(self.get(value))
                self.put(result, FOREIGN if invokes_lua else EMPTY)
            case ir.ReadMemory(result, _, _):
                self.put(result, EMPTY)
            case ir.Alias(result, value) | ir.Pick(result, value, _):
                self.put(result, self.get(value))
            case ir.Phi(result, incoming):
                self.put(result, frozenset(o for _, value in incoming for o in self.get(value)))
            case ir.Closure(result, captures):
                for capture in captures:
                    if isinstance(capture, ir.CaptureValue):
                        self.retain(self.get(capture.value))
                    else:
                        self.retain(self.env.get(capture.binding, EMPTY) if isinstance(capture.binding, LocalRef) else FOREIGN)
                self.put(result, FOREIGN)
            case ir.Retain(values):
                for value in values:
                    self.retain(self.get(value))
            case ir.IteratorState(result, _, table):
                # the loop kinds that may iterate with what __pairs or __ipairs gave: the cart's own code, handed the table
                if self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].custom_iteration:
                    self.retain(self.get(table))
                self.put(result, self.get(table))
            case ir.IteratorControl(result, _, state):
                self.put(result, FOREIGN if self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].custom_iteration else EMPTY)
            case ir.IteratorNext(result, _, state, control, _, _) if self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].custom_iteration:
                self.retain(self.get(control))
                self.put(result, FOREIGN)
            case ir.IteratorNext(result, _, state, _, invokes_equality, _):
                values = self.read(self.get(state), None)
                if self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].invokes:
                    self.retain(values)
                self.put(result, values)
            case ir.NumericState(result, _, _, _) | ir.CallsSelf(result, _):
                self.put(result, EMPTY)
            case ir.NumericNext(_, value, valid):
                self.put(value, EMPTY)
                self.put(valid, EMPTY)
            case ir.Call():
                self.call(op)
            case _:
                raise AssertionError(f"unhandled storage operation {op!r}")

    def call(self, op: ir.Call):
        callees = self.analysis.callees[self.function.index][op.result]
        retaining = callees.unknown or self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].lookup \
            or any(self.analysis.facts[name].retains == Retains.EVERYTHING for name in callees.builtins)
        if retaining:
            if isinstance(op.target, ir.Indirect):
                self.retain(self.get(op.target.value))
            if isinstance(op.target, ir.Method):
                # a callable table in the method field receives itself when called
                self.retain(self.read(self.get(op.arguments.prefix[0]), op.target.name))
            for value in op.arguments.values():
                self.retain(self.get(value))
            self.put(op.result, FOREIGN)
        if any(self.analysis.facts[name].retains == Retains.CONTENTS for name in callees.builtins):
            table = op.arguments.prefix[0] if op.arguments.prefix else op.arguments.tail
            if table is not None:
                self.put(op.result, self.read(self.get(table), None))
        for function in callees.functions:
            direct = isinstance(op.target, ir.Direct) or op.result in self.analysis.direct_calls[self.function.index]
            self.call_function(op.result, op.arguments, op.source, direct, function)

    def call_function(self, result_value: ir.Value, arguments: ir.Arguments, source: ir.Source, direct: bool,
                      function: int):
        callee = self.analysis.functions[function]
        summary = self.analysis.function_id(function)
        # a call made again with the same summary and arguments, none of whose substituted owners grew since it was
        # made, would write, retain and give what it did then: every round of the analysis makes every call again,
        # and a summary of a cart whose every value reaches every table writes each of them into each
        passed = tuple(self.get(value) for value in arguments.values())
        made = self.applied.get((result_value, function))
        if made is not None and made.summary is summary and made.passed == passed \
                and all(self.last_grown(owners) <= made.clock for owners in made.read):
            return
        clock = self.clock
        read: list[Origins] = []
        visible = summary.reach_from_outside(len(callee.params))
        imported = {}
        # a call back into a function still being analysed builds its objects at a depth of calls no storage here
        # can follow, and naming them by the call would grow their paths at every round, so they are foreign
        recursive = function in self.analysis.provisional
        for origin in () if recursive else visible:
            # what the callee retains is foreign to every caller as well: a copy of it at each call would multiply
            # with the depth of the calls that reach it, and could only be retained in turn
            if isinstance(origin, Allocation) and origin not in summary.retained:
                new = self.analysis.origin(Allocation(origin.site, (source.expression,) + origin.path))
                imported[origin] = new
                obj = summary.objects[origin]
                expression = source.expression if direct and origin in summary.results else None
                self.result.objects[new] = Object(expression, source.region, obj.fields)

        @cache
        def substitute_root(origin):
            if isinstance(origin, Parameter):
                if origin.index < len(arguments.prefix):
                    return self.get(arguments.prefix[origin.index])
                return self.get(arguments.tail) | FOREIGN if arguments.tail is not None else EMPTY
            if isinstance(origin, Variadic):
                tail = frozenset(v for value in arguments.prefix[len(callee.params):] for v in self.get(value))
                if arguments.tail is not None:
                    tail |= self.get(arguments.tail)
                return tail
            if isinstance(origin, Allocation):
                return frozenset({imported[origin]}) if origin in imported else FOREIGN
            return FOREIGN

        # a projection is read down its chain of keys rather than by substitute calling itself: a cached function
        # that does is a cycle, holding every set it gave until a full collection
        @cache
        def substitute(origin):
            keys = []
            while isinstance(origin, Projection):
                keys.append(origin.key)
                origin = origin.owner
            found = substitute_root(origin)
            for key in reversed(keys):
                read.append(found)
                found = self.read(found, key)
            return found

        # a summary's fields often hold the very same sets, which are substituted once
        @cache
        def substitute_all(origins: Origins) -> Origins:
            return EMPTY.union(*map(substitute, origins))

        for owner in visible:
            for values, keys in summary.held_by(owner):
                self.write(substitute(owner), keys, substitute_all(values))
        for origin in summary.retained:
            self.retain(substitute(origin))
        result = substitute_all(summary.results)
        if source.repeated:
            self.linger(result)
        self.put(result_value, result)
        self.applied[result_value, function] = _Applied(summary, passed, clock, tuple(read))
