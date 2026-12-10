"""The integers the keys of a function's array reads and writes can be, as a range whose ends are constants or the
length of the table accessed, so valueflow can tell the reads that find an element and the writes that keep a table's
length.

A read t[k] finds an element when t's array has no holes and k is within 1..#t, which valueflow decides from what it
finds of t's tables (Solver.within); this module only works out k's range. The range comes from the key's own value:
an integer constant, a local that holds one value throughout, a loop's key within the keys its domain visits
(loops.py: a numeric for's between its start and its stop, ipairs(t)'s from 1 to #t), `#t`, and sums, differences
and products of those. An end given by `#t` holds only for an access of that same t, which the resolver tells when
t is neither reassigned nor captured, so every `#t` and every access is of one table.
"""
from dataclasses import dataclass
from typing import Generic, Optional

from . import ir
from .loops import Domain, domains
from .resolve import LocalRef, Var

_ONE = 1 << 16


@dataclass(frozen=True)
class Edge:
    """An end of a key's range: an integer, plus the length of the local `of` when there is one."""
    offset: int
    of: Optional[Var] = None

    def at(self, length: int) -> int:
        return self.offset + (length if self.of is not None else 0)


@dataclass(frozen=True)
class Range:
    """A bound's keys as they are of whichever table it's of: its ends are integers, plus that table's length
    where of_length, which is all within() needs, so accesses of different tables can share one."""
    low: int
    low_of_length: bool
    high: int
    high_of_length: bool
    stride: int
    from_high: bool
    # its keys are positions, as ipairs gives them, which past 32767 wrap around (position 32768 is key -32768, which
    # reads no element), so it holds only within a length known to end before that
    positions: bool

    def within(self, length: Optional[int]) -> bool:
        """Whether every key in the range is in 1..length; None for a length that isn't known, which only a range
        holding at every length passes: one starting at a constant of at least 1 and ending at most at the length."""
        if self.positions and (length is None or length > 32767):
            return False
        if length is None:
            return not self.low_of_length and self.low >= 1 and self.high_of_length and self.high <= 0
        low = self.low + (length if self.low_of_length else 0)
        high = self.high + (length if self.high_of_length else 0)
        if low > high:
            return True
        # the keys the stride reaches, which end short of the far end when it falls between them
        span = (high - low) // self.stride * self.stride
        first, last = (high - span, high) if self.from_high else (low, low + span)
        return 1 <= first and last <= length


@dataclass(frozen=True)
class Bound:
    """The integers from low to high, both included, every stride-th one counted from low, or from high when
    from_high: a loop's variable steps from its start. As an access's bound, its length ends are of the table it
    accesses; a key in a loop that doesn't run is never looked up, so an empty range bounds nothing."""
    low: Edge
    high: Edge
    stride: int = 1
    from_high: bool = False
    positions: bool = False

    def within(self, length: Optional[int]) -> bool:
        """Whether every key in the range is in 1..length; None for a length that isn't known, which only a bound
        holding at every length passes: one starting at a constant of at least 1 and ending at most at the length."""
        return self.range().within(length)

    def range(self) -> "Range":
        return Range(self.low.offset, self.low.of is not None, self.high.offset, self.high.of is not None,
                     self.stride, self.from_high, self.positions)

    def constant(self) -> bool:
        return self.low.of is None and self.high.of is None

    def single(self) -> bool:
        return self.low == self.high

    def shifted(self, low: int, high: int) -> "Bound":
        """The keys plus anything from low to high; adding a single integer keeps the stride."""
        stride = self.stride if low == high else 1
        return Bound(Edge(self.low.offset + low, self.low.of), Edge(self.high.offset + high, self.high.of), stride,
                     self.from_high and stride > 1, self.positions)


def _signed(bits: object) -> Optional[int]:
    if type(bits) is not int:
        return None
    return (bits + (1 << 31)) % (1 << 32) - (1 << 31)


def _integer(bits: object) -> Optional[int]:
    """The integer a fix32 constant is, if it is one."""
    signed = _signed(bits)
    return signed >> 16 if signed is not None and signed % _ONE == 0 else None


def _steady(binding: object) -> Optional[Var]:
    """The local a binding is, if it holds one value throughout its scope."""
    if not isinstance(binding, LocalRef) or binding.var.captured or binding.var.reassigned:
        return None
    return binding.var


def _join(a: Edge, b: Edge, lowest: bool) -> Optional[Edge]:
    if a.of != b.of:
        return None
    return Edge(min(a.offset, b.offset) if lowest else max(a.offset, b.offset), a.of)


# a generic for's loop by its ordinal, and the builtin's loop (ipairs, inext) value-flow must find it to be for a bound
# of its key to hold
Condition = tuple[int, ir.IteratorKind]


@dataclass(frozen=True)
class Bounds:
    """The bounds of a function's index reads, by result, and of its index writes, by id of the operation, whose
    key's range is known, and for those whose range is a generic for's key, the loops each needs to be."""
    reads: dict[ir.Value, Bound]
    writes: dict[int, Bound]
    conditions: dict[ir.Value | int, frozenset[Condition]]


class _Ranges(Generic[ir.Stage]):
    def __init__(self, function: ir.Function[ir.Stage]):
        self.definitions: dict[ir.Value, ir.Operation[ir.Stage]] = {
            result: op for block in function.blocks for op in block.operations for result in ir.results(op)}
        # each steady local's stores: its declaration's, or each step's for a loop variable
        self.stores: dict[Var, list[ir.Value]] = {}
        for block in function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Store) and (var := _steady(op.binding)) is not None:
                    self.stores.setdefault(var, []).append(op.value)
        # each loop's key, which the body stores in its variable
        self.keyed: dict[ir.Value, Domain[ir.Stage]] = {
            domain.key: domain for domain in domains(function) if domain.key is not None}
        self.found: dict[ir.Value, Optional[Bound]] = {}
        self.needs: dict[ir.Value, frozenset[Condition]] = {}
        # each generic for's key, from 1 to the length of the table it walks if it turns out to be ipairs' loop,
        # which walks the call's argument, or inext's, which walks the state
        self.walked: dict[ir.Value, tuple[Condition, Var]] = {}
        steps = {op.start: op.result for block in function.blocks for op in block.operations
                 if isinstance(op, ir.IterationStep)}
        picks = {op.bundle: op.result for block in function.blocks for op in block.operations
                 if isinstance(op, ir.IterationPick) and op.index == 0}
        for block in function.blocks:
            for op in block.operations:
                if not isinstance(op, ir.IterationStart):
                    continue
                step = steps.get(op.result)
                pick = picks.get(step) if step is not None else None
                if pick is None:
                    continue
                for kind, table in ((ir.IteratorKind.IPAIRS, op.argument), (ir.IteratorKind.INEXT, op.invariant)):
                    walked_local = self.local(table) if table is not None else None
                    if walked_local is not None:
                        self.walked[pick] = ((op.loop, kind), walked_local)
                        break

    def local(self, value: ir.Value) -> Optional[Var]:
        op = self.definitions.get(value)
        return _steady(op.binding) if isinstance(op, ir.Load) else None

    def constant(self, value: ir.Value) -> object:
        op = self.definitions.get(value)
        return op.value if isinstance(op, ir.Constant) else None

    def loop(self, domain: Domain[ir.Stage]) -> Optional[Bound]:
        """What a loop's key can be, from the keys its domain visits."""
        match domain.visit:
            case ir.Visit.COUNT:
                assert domain.count is not None
                return self.counted(domain.count)
            case ir.Visit.SEQUENCE:
                # ipairs stops at the first missing element, so at most at #t, the end of a table with no holes,
                # which is all a read the bound holds for can find its element in
                table = self.local(domain.source) if domain.source is not None else None
                return Bound(Edge(1), Edge(0, table), positions=True) if table is not None else None
        # pairs gives any key, and all() gives none
        return None

    def counted(self, state: ir.NumericState[ir.Stage]) -> Optional[Bound]:
        """What a numeric for's variable can be: start plus whole steps, so an integer when start is, never past
        stop."""
        step, start = _integer(self.constant(state.step)), self.range_of(state.start)
        if step is None or step == 0 or start is None:
            return None
        stop = self.range_of(state.stop)
        if stop is None:
            # a stop between integers: the last step is the integer on start's side of it
            signed = _signed(self.constant(state.stop))
            if signed is None:
                return None
            end = signed >> 16 if step > 0 else -((-signed) >> 16)
            stop = Bound(Edge(end), Edge(end))
        # a start of one value anchors the steps; one that varies leaves every integer between
        stride = abs(step) if start.single() else 1
        if step > 0:
            return Bound(start.low, stop.high, stride)
        return Bound(stop.low, start.high, stride, from_high=stride > 1)

    def range_of(self, value: ir.Value) -> Optional[Bound]:
        if value in self.found:
            return self.found[value]
        # a value defined through itself has no range, rather than recursing forever
        self.found[value] = None
        self.needs[value] = frozenset()
        self.found[value] = result = self.compute(value)
        return result

    def needed(self, *values: ir.Value) -> frozenset[Condition]:
        return frozenset().union(*(self.needs.get(value, frozenset()) for value in values))

    def stored(self, value: ir.Value) -> Optional[Bound]:
        if value in self.keyed:
            return self.loop(self.keyed[value])
        if value in self.walked:
            condition, table = self.walked[value]
            self.needs[value] = frozenset({condition})
            return Bound(Edge(1), Edge(0, table), positions=True)
        return self.range_of(value)

    def compute(self, value: ir.Value) -> Optional[Bound]:
        op = self.definitions.get(value)
        match op:
            case ir.Constant(_, bits) if (integer := _integer(bits)) is not None:
                return Bound(Edge(integer), Edge(integer))
            case ir.Load() if (loaded := self.local(value)) is not None:
                sources = self.stores.get(loaded, [])
                stored_ranges = [self.stored(v) for v in sources]
                ranges = [r for r in stored_ranges if r is not None]
                if not ranges or len(ranges) != len(stored_ranges):
                    return None
                self.needs[value] = self.needed(*sources)
                if len(ranges) == 1:
                    return ranges[0]
                low, high = ranges[0].low, ranges[0].high
                for r in ranges[1:]:
                    joined_low, joined_high = _join(low, r.low, True), _join(high, r.high, False)
                    if joined_low is None or joined_high is None:
                        return None
                    low, high = joined_low, joined_high
                return Bound(low, high, positions=any(r.positions for r in ranges))
            case ir.Compute(_, ir.Operator.LENGTH, (table,)) if (measured := self.local(table)) is not None:
                return Bound(Edge(0, measured), Edge(0, measured))
            case ir.Compute(_, ir.Operator.ADD, (a, b)):
                ra, rb = self.range_of(a), self.range_of(b)
                if ra is None or rb is None:
                    return None
                self.needs[value] = self.needed(a, b)
                if rb.constant():
                    return ra.shifted(rb.low.offset, rb.high.offset)
                if ra.constant():
                    return rb.shifted(ra.low.offset, ra.high.offset)
            case ir.Compute(_, ir.Operator.SUBTRACT, (a, b)):
                ra, rb = self.range_of(a), self.range_of(b)
                if ra is None or rb is None or not rb.constant():
                    return None
                self.needs[value] = self.needed(a, b)
                return ra.shifted(-rb.high.offset, -rb.low.offset)
            case ir.Compute(_, ir.Operator.MULTIPLY, (a, b)):
                ra, rb = self.range_of(a), self.range_of(b)
                if ra is None or rb is None or not ra.constant() or not rb.constant():
                    return None
                self.needs[value] = self.needed(a, b)
                products = [x * y for x in (ra.low.offset, ra.high.offset) for y in (rb.low.offset, rb.high.offset)]
                return Bound(Edge(min(products)), Edge(max(products)))
            case ir.Alias(_, inner):
                found_range = self.range_of(inner)
                self.needs[value] = self.needed(inner)
                return found_range
        return None

    def bound(self, owner: ir.Value, key: ir.Value) -> Optional[Bound]:
        found_range = self.range_of(key)
        if found_range is None:
            return None
        table = self.local(owner)
        if any(e.of is not None and e.of != table for e in (found_range.low, found_range.high)):
            return None
        return found_range


def access_bounds(function: ir.Function[ir.Stage]) -> Bounds:
    ranges = _Ranges(function)
    reads: dict[ir.Value, Bound] = {}
    writes: dict[int, Bound] = {}
    conditions: dict[ir.Value | int, frozenset[Condition]] = {}
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.LoadIndex) and (b := ranges.bound(op.owner, op.key)) is not None:
                reads[op.result] = b
                if ranges.needs[op.key]:
                    conditions[op.result] = ranges.needs[op.key]
            elif isinstance(op, ir.StoreIndex) and (b := ranges.bound(op.owner, op.key)) is not None:
                writes[id(op)] = b
                if ranges.needs[op.key]:
                    conditions[id(op)] = ranges.needs[op.key]
    return Bounds(reads, writes, conditions)
