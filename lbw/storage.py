from dataclasses import dataclass, field
from functools import cache
from typing import AbstractSet, Callable, Iterable, Iterator, Optional

from . import ir
from .builtin_facts import Builtin, Retains
from .calls import Callees, Invocation, call_components, known_passed, passed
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

    def __post_init__(self) -> None:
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

    def __post_init__(self) -> None:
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


Key = Optional[bytes | int]
Fields = dict[Key, Origins]


class Contents:
    """What objects hold. A write goes to every object a value can be, which in a cart whose every value can be most
    of its tables is hundreds of them, written again with every value a call writes: so a write is kept once for its
    set of owners, and what an owner holds is what every set of owners including it was written."""

    def __init__(self, interned: Callable[[Origins], Origins] = lambda found: found,
                 owned: Optional[dict[Origin, Fields]] = None):
        # one object for each set held, shared by every owner and key holding it: the owners of a cart whose every
        # value can be every table hold the same sets
        self.interned = interned
        self.groups: dict[Origins, Fields] = {}
        # by owner, the sets of owners including it
        self.including: dict[Origin, list[Origins]] = {}
        # by owner, what each of its keys holds, once joined from those sets: only the owners something reads
        self.views: dict[Origin, Fields] = {}
        for owner, fields in (owned or {}).items():
            for key, values in fields.items():
                self.add(frozenset({owner}), key, values)

    def add(self, owners: Origins, key: Key, values: Origins) -> Origins:
        """Writes values to the key of each of owners, and gives what that write to them hadn't held already."""
        fields = self.groups.get(owners)
        if fields is None:
            fields = self.groups[owners] = {}
            for owner in owners:
                self.including.setdefault(owner, []).append(owners)
        held = fields.get(key, EMPTY)
        if values <= held:
            return EMPTY
        fields[key] = self.interned(held | values)
        new = values - held
        # what an owner already joined takes in the new values at once, each set the owners' key held joined with
        # them once: joining it again from every set of owners including it, at every read after each write, costs
        # their number each time
        grown: dict[int, Origins] = {}
        for owner in owners:
            view = self.views.get(owner)
            if view is None:
                continue
            before = view.get(key, EMPTY)
            after = grown.get(id(before))
            if after is None:
                after = grown[id(before)] = before if new <= before else self.interned(before | new)
            view[key] = after
        return new

    def owned(self, owner: Origin) -> Fields:
        """What each of owner's keys holds."""
        found = self.views.get(owner)
        if found is not None:
            return found
        # each key's sets taken in once, in one union: an owner can be in many sets of owners whose writes hold the
        # same sets, and joining them one at a time copies what they joined so far each time
        held: dict[Key, dict[int, Origins]] = {}
        for owners in self.including.get(owner, ()):
            for key, values in self.groups[owners].items():
                held.setdefault(key, {})[id(values)] = values
        found = self.views[owner] = {key: self.interned(EMPTY.union(*sets.values())) for key, sets in held.items()}
        return found

    def held(self, owner: Origin) -> Iterable[Origins]:
        return self.owned(owner).values()

    def holds_same(self, other: "Contents") -> bool:
        """Whether each owner holds the same in both, however the writes that put it there went to sets of owners."""
        if self.groups == other.groups:
            return True
        if self.including.keys() != other.including.keys():
            return False
        return all(self.owned(owner) == other.owned(owner) for owner in self.including)

    def copy(self) -> "Contents":
        copied = Contents(self.interned)
        copied.groups = {owners: dict(fields) for owners, fields in self.groups.items()}
        copied.including = {owner: list(groups) for owner, groups in self.including.items()}
        return copied

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Contents) and self.groups == other.groups


@dataclass
class FunctionStorage:
    objects: dict[Allocation, Object] = field(default_factory=dict)
    contents: Contents = field(default_factory=Contents)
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
    # the writes to what a caller can reach, once found: each set written under some keys, with every owner a
    # caller can reach that it was written to under them
    visible_writes: Optional[tuple[tuple[Origins, Origins, tuple[Key, ...]], ...]] = \
        field(default=None, compare=False, repr=False)

    def reach_from_outside(self, params: int) -> Origins:
        """What the function's results and its `params` parameters reach, once its analysis is done."""
        if self.visible is None:
            self.visible = self.reach(self.results | frozenset(Parameter(i) for i in range(params)))
        return self.visible

    def writes_from_outside(self, params: int) -> tuple[tuple[Origins, Origins, tuple[Key, ...]], ...]:
        """What the function writes that a caller can reach, once the analysis is done: each set an owner holds
        under some keys, with every owner holding it under just those. The sets are what each owner holds in all,
        which owners share more than the parts of it each write to a set of them put there, so a call substitutes
        fewer of them."""
        if self.visible_writes is None:
            writes: dict[tuple[int, tuple[Key, ...]], tuple[Origins, list[Origin]]] = {}
            for owner in self.reach_from_outside(params):
                keys: dict[int, tuple[Origins, list[Key]]] = {}
                for key, values in self.contents.owned(owner).items():
                    keys.setdefault(id(values), (values, []))[1].append(key)
                for values, held in keys.values():
                    writes.setdefault((id(values), tuple(held)), (values, []))[1].append(owner)
            self.visible_writes = tuple((frozenset(owners), values, keys) for (_, keys), (values, owners) in writes.items())
        return self.visible_writes

    def cyclic(self, candidates: Iterable[Origin]) -> set[Origin]:
        """The candidates that what they hold leads back to, found by the strongly connected components of what
        holds what (Tarjan's), as following what each one reaches on its own goes through the others again."""
        def successors(origin: Origin) -> set[Origin]:
            # fields often hold the very same set, taken in once
            return set().union(*{id(values): values for values in self.contents.held(origin)}.values())

        order: dict[Origin, int] = {}
        low: dict[Origin, int] = {}
        stack: list[Origin] = []
        on_stack: set[Origin] = set()
        found: set[Origin] = set()

        def visit(origin: Origin, work: list[tuple[Origin, Iterator[Origin]]]) -> None:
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
            for values in self.contents.held(pending.pop()):
                if id(values) in gone_through:
                    continue
                gone_through[id(values)] = values
                for value in values - seen:
                    seen.add(value)
                    pending.append(value)
        return frozenset(seen)


class StorageAnalysis:
    def __init__(self, functions: dict[int, ir.Function], resumable: AbstractSet[int], invocations: dict[int, FunctionFacts],
                 callees: dict[int, dict[ir.Value, Callees]], facts: dict[str, Builtin],
                 direct_calls: dict[int, dict[ir.Value, int]]):
        self.functions = functions
        # calls through a value, and operators, that surely reach one cart function straight through its native
        # entry, by their result
        self.direct_calls = direct_calls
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
            function: [callee for found in callees.get(function, {}).values() for callee in found.functions]
            for function in functions})
            for member in component.members}
        self.provisional: dict[int, FunctionStorage] = {}
        # one object for each origin: the same objects named again at each call and each round are found in sets
        # by identity, without comparing their fields
        self.allocations: dict[Allocation, Allocation] = {}
        self.projections: dict[Projection, Projection] = {}
        self.sets: dict[Origins, Origins] = {}

    def allocation(self, allocation: Allocation) -> Allocation:
        return self.allocations.setdefault(allocation, allocation)

    def projection(self, projection: Projection) -> Projection:
        return self.projections.setdefault(projection, projection)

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
                changed |= (previous.results, previous.retained) != (result.results, result.retained) \
                    or not previous.contents.holds_same(result.contents)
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
        self.result = FunctionStorage(contents=Contents(analysis.interned),
                                      disabled=function.index in analysis.resumable or function.has_goto)
        self.env: dict[LocalRef | ir.Cell, Origins] = {
            binding: frozenset({Parameter(i)}) for i, binding in enumerate(function.params)}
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
        # the owner that grew at each tick of the clock, from the first
        self.growths: list[Origin] = []
        # by set of owners, the regions of those that are objects of the function, which what they are written
        # lingers out of
        self.owner_regions: dict[Origins, frozenset[tuple[int, ...]]] = {}
        # by call and callee, the last time the call applied the callee's summary
        self.applied: dict[tuple[ir.Value, int], _Applied] = {}
        self.constants = function.constants
        self.regions = function.regions

    def get(self, value: ir.Value) -> Origins:
        return self.values.get(value, EMPTY)

    def put(self, value: ir.Value, origins: Origins) -> None:
        self.values[value] = self.get(value) | origins

    def analyze(self) -> FunctionStorage:
        previous = None
        while previous != (self.env, self.values, self.result.contents, self.result.results, self.result.retained):
            previous = (dict(self.env), dict(self.values), self.result.contents.copy(),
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
        placements: dict[int, list[Allocation]] = {}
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
            self.result.returned = frozenset(site for site in sites if site is not None)
        # a result built where the caller says is in the caller's frame when the caller's storage is, and what the
        # caller passes can be in its own
        framed = {o for o, obj in self.result.objects.items() if obj.expression in self.result.local
                  or obj.expression in self.result.arena or obj.expression in self.result.returned}
        self.result.frame_holders = frozenset(
            o.site for o in self.result.objects if o not in retained and o not in outward
            and any(value in framed or isinstance(value, (Parameter, Projection, Variadic))
                    for values in self.result.contents.held(o) for value in values))
        self.result.values = dict(self.values)
        return self.result

    def grown_since(self, owners: Origins, clock: int) -> bool:
        """Whether the contents of any of owners grew after clock. Owners can be most of a cart's objects, asked
        about again at every read and call of each round, while few grow between: by the growths since, when
        there are fewer of them."""
        if len(self.growths) - clock < len(owners):
            return any(owner in owners for owner in self.growths[clock:])
        grown = self.grown
        return any(grown.get(owner, 0) > clock for owner in owners)

    def grow(self, owners: Origins) -> None:
        # each owner rather than the set: a write that adds nothing, which most are, gets here not at all, while
        # every read and call asks whether its owners grew
        for owner in owners:
            self.clock += 1
            self.grown[owner] = self.clock
            self.growths.append(owner)

    def read(self, owners: Origins, key: Key) -> Origins:
        made = self.reads.get((owners, key))
        if made is not None and not self.grown_since(owners, made[1]):
            return made[0]
        # gathered in one set: a union for each owner would copy what the others hold again each time. Fields hold
        # interned sets, and the many owners of a cart whose every value reaches every table hold the same ones,
        # which are taken in once
        values: set[Origin] = set()
        gathered: dict[int, Origins] = {}
        contents = self.result.contents
        for owner in owners:
            fields = contents.owned(owner)
            for held in fields.values() if key is None else (fields.get(key, EMPTY), fields.get(None, EMPTY)):
                if id(held) not in gathered:
                    gathered[id(held)] = held
                    values.update(held)
            if not isinstance(owner, Allocation):
                depth = 0
                parent: Origin = owner
                while isinstance(parent, Projection):
                    depth += 1
                    parent = parent.owner
                if depth >= 3:
                    # Widening a recursive field path must not hide aliases into the source object.
                    self.retain(frozenset({parent}))
                # below a parameter's own fields, one object stands for every field: naming each path would
                # multiply objects by the number of keys at every level, and their contents by that again
                projected = FOREIGN if owner == EXTERNAL or depth >= 3 else \
                    frozenset({self.analysis.projection(Projection(owner, key if depth == 0 else None))})
                values.update(projected)
                if owner != EXTERNAL:
                    alone = self.analysis.interned(frozenset({owner}))
                    if contents.add(alone, key, projected):
                        self.grow(alone)
        # one object for each set read: substituting a summary's set unions what many reads gave, often the same
        found = self.analysis.interned(frozenset(values))
        self.reads[owners, key] = found, self.clock
        return found

    # both are asked to take in what they mostly hold already, and a union copies all they hold each time
    def linger(self, origins: Origins) -> None:
        if not origins <= self.result.lingering:
            self.result.lingering = self.result.lingering | origins

    def retain(self, origins: Origins) -> None:
        # Substitution can retain aliases while reading projections; evaluate it before merging retention.
        if not origins <= self.result.retained:
            self.result.retained = self.result.retained | origins

    def index_key(self, owners: Origins, keys: Origins) -> None:
        # Escaped allocations can acquire metatables through aliases.
        if any(not isinstance(owner, Allocation) or owner in self.result.retained for owner in owners):
            self.retain(keys)

    def write(self, owners: Origins, keys: tuple[Optional[bytes | int], ...], values: Origins) -> None:
        before = self.written.get((owners, keys), EMPTY)
        if values <= before:
            return
        self.written[owners, keys] = before | values
        owners = self.analysis.interned(owners)
        changed = False
        for key in keys:
            new = self.result.contents.add(owners, key, values)
            if not new:
                continue
            changed = True
            if EXTERNAL in owners:
                self.retain(new)
            placed = [(value, region) for value in new if isinstance(value, Allocation)
                      and (region := self.result.objects[value].region)]
            if not placed:
                continue
            regions = self.owner_regions.get(owners)
            if regions is None:
                regions = self.owner_regions[owners] = frozenset(
                    self.result.objects[owner].region if isinstance(owner, Allocation) else () for owner in owners)
            for parent_region in regions:
                self.linger(frozenset(value for value, region in placed if parent_region[:len(region)] != region))
        if changed:
            self.grow(owners)

    def bind(self, binding: LocalRef | ir.Cell, values: Origins) -> None:
        self.env[binding] = self.env.get(binding, EMPTY) | values
        for value in values:
            if isinstance(value, Allocation):
                region = self.result.objects[value].region
                if region and self.regions.get(binding, ())[:len(region)] != region:
                    self.linger(frozenset({value}))
        if isinstance(binding, LocalRef) and binding.var.captured:
            self.retain(values)

    def operation(self, op: ir.Operation) -> None:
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
                origin = self.analysis.allocation(Allocation(source.expression))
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
            case ir.Compute(result) if result in self.analysis.callees[self.function.index]:
                self.call(op)
            case ir.Compute(result):
                self.put(result, EMPTY)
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
                found = self.read(self.get(state), None)
                if self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].invokes:
                    self.retain(found)
                self.put(result, found)
            case ir.NumericState(result, _, _, _) | ir.CallsSelf(result, _):
                self.put(result, EMPTY)
            case ir.NumericNext(_, value, valid):
                self.put(value, EMPTY)
                self.put(valid, EMPTY)
            case ir.Call():
                self.call(op)
            case _:
                raise AssertionError(f"unhandled storage operation {op!r}")

    def call(self, op: Invocation) -> None:
        callees = self.analysis.callees[self.function.index][op.result]
        lookup = isinstance(op, ir.Call) and self.analysis.invocations[self.function.index].operation_facts[operation_key(op)].lookup
        arguments = passed(op)
        retaining = callees.unknown or lookup \
            or any(self.analysis.facts[name].retains == Retains.EVERYTHING for name in callees.builtins)
        if retaining:
            match op:
                case ir.Call(_, ir.Indirect(value)):
                    self.retain(self.get(value))
                case ir.Call(_, ir.Method(name), arguments):
                    # a callable table in the method field receives itself when called
                    self.retain(self.read(self.get(arguments.prefix[0]), name))
            if arguments is not None:
                handed = arguments.values()
            else:
                assert isinstance(op, ir.Compute), "a call passes its arguments"
                # what a chain of concatenations passes is its operands and what its steps gave
                handed = op.inputs
            for value in handed:
                self.retain(self.get(value))
            self.put(op.result, FOREIGN)
        if any(self.analysis.facts[name].retains == Retains.CONTENTS for name in callees.builtins):
            contents = known_passed(op)
            table = contents.prefix[0] if contents.prefix else contents.tail
            if table is not None:
                self.put(op.result, self.read(self.get(table), None))
        for function in callees.functions:
            direct = isinstance(op, ir.Call) and isinstance(op.target, ir.Direct) \
                or op.result in self.analysis.direct_calls[self.function.index]
            self.call_function(op.result, known_passed(op), op.source, direct, function)

    def call_function(self, result_value: ir.Value, arguments: ir.Arguments, source: ir.Source, direct: bool,
                      function: int) -> None:
        callee = self.analysis.functions[function]
        summary = self.analysis.function_id(function)
        # a call made again with the same summary and arguments, none of whose substituted owners grew since it was
        # made, would write, retain and give what it did then: every round of the analysis makes every call again,
        # and a summary of a cart whose every value reaches every table writes each of them into each
        passed = tuple(self.get(value) for value in arguments.values())
        made = self.applied.get((result_value, function))
        if made is not None and made.summary is summary and made.passed == passed \
                and not any(self.grown_since(owners, made.clock) for owners in made.read):
            return
        clock = self.clock
        read: list[Origins] = []
        visible = summary.reach_from_outside(len(callee.params))
        imported: dict[Allocation, Allocation] = {}
        # a call back into a function still being analysed builds its objects at a depth of calls no storage here
        # can follow, and naming them by the call would grow their paths at every round, so they are foreign
        recursive = function in self.analysis.provisional
        for origin in () if recursive else visible:
            # what the callee retains is foreign to every caller as well: a copy of it at each call would multiply
            # with the depth of the calls that reach it, and could only be retained in turn
            if isinstance(origin, Allocation) and origin not in summary.retained:
                new = self.analysis.allocation(Allocation(origin.site, (source.expression,) + origin.path))
                imported[origin] = new
                obj = summary.objects[origin]
                expression = source.expression if direct and origin in summary.results else None
                self.result.objects[new] = Object(expression, source.region, obj.fields)

        @cache
        def substitute_root(origin: Origin) -> Origins:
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
        def substitute(origin: Origin) -> Origins:
            keys: list[Key] = []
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
            return EMPTY.union(*{id(found): found for found in map(substitute, origins)}.values())

        # to each owner's own substitute, which reads often give as the same set, once each: their union would cost
        # every owner's at each call
        for owners, values, keys in summary.writes_from_outside(len(callee.params)):
            substituted = substitute_all(values)
            for found in {id(found): found for found in map(substitute, owners)}.values():
                self.write(found, keys, substituted)
        for origin in summary.retained:
            self.retain(substitute(origin))
        result = substitute_all(summary.results)
        if source.repeated:
            self.linger(result)
        self.put(result_value, result)
        self.applied[result_value, function] = _Applied(summary, passed, clock, tuple(read))
