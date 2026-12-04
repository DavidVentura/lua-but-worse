from collections import deque
from dataclasses import replace

from . import ir
from .calls import resolve as resolve_callees
from .lattice import ANY, ANY_SHAPE, NIL, NONE, Body, Contents, NO_SHAPES, Parameters


class Refinement:
    def __init__(self, functions, analyses):
        self.functions, self.analyses = functions, analyses
        self.contributions = {}
        self.sources = {source: fid for fid, function in functions.items() for source in function.calls}
        self.callers = {fid: set() for fid in functions}
        self.named = {fid: set() for fid in functions}
        flow = analyses.summaries.flow
        assert flow is not None
        for fid, function in functions.items():
            for block in function.blocks:
                for op in block.operations:
                    if isinstance(op, ir.Call):
                        for target in resolve_callees(fid, op, flow).functions:
                            self.callers[target].add(fid)
                        if isinstance(op.target, ir.Direct):
                            self.named[op.target.function].add(fid)
        summaries = analyses.summaries
        records = {fid: replace(record, direct=None) if not self.named[fid] and record.indirect else record
                   for fid, record in summaries.functions.items()}
        analyses.update(analyses.generation, replace(summaries, functions=records))
        self.pending = deque(functions)
        self.queued = set(functions)

    def enqueue(self, functions):
        for fid in functions:
            if fid not in self.queued:
                self.queued.add(fid)
                self.pending.append(fid)

    def run(self):
        """The summaries after the affected function flows settle: what calls naming a function pass, and
        what its returns give, narrowed along the paths to them (a test like `if x then f(x)`), which the cart-wide
        sets can't tell apart. Each flow holds under the summaries it ran with, so what it finds holds too.
    
        Calls through values aren't followed here, so these are what a direct body gets; a generic body of a function
        reached through a value keeps what the cart-wide flow gives over every call (all_params)."""
        while self.pending:
            fid = self.pending.popleft()
            self.queued.remove(fid)
            summaries = self.analyses.summaries
            function = self.functions[fid]
            current = self.analyses.analyze(function, summaries.functions[fid].parameters(Body.GENERIC))
            arguments = {}
            for call in function.calls.values():
                if not isinstance(call.target, ir.Direct):
                    continue
                target = call.target.function
                count = len(self.functions[target].params)
                types = current.arguments(call.arguments, count)
                shapes = current.spread(call.arguments, count, current.shape, ANY_SHAPE, NO_SHAPES)
                previous = arguments.get(target)
                arguments[target] = Parameters(tuple(types), tuple(shapes)) if previous is None else Parameters(
                    tuple(a | b for a, b in zip(previous.types, types)),
                    tuple(a | b for a, b in zip(previous.shapes, shapes)))
            before = self.contributions.get(fid, {})
            self.contributions[fid] = arguments
            records = dict(summaries.functions)
            for target in before.keys() | arguments.keys():
                if not self.named[target] <= self.contributions.keys():
                    continue
                count = len(self.functions[target].params)
                types, shapes = [NONE] * count, [NO_SHAPES] * count
                for source in self.named[target]:
                    passed = self.contributions[source].get(target)
                    if passed is not None:
                        types = [a | b for a, b in zip(types, passed.types)]
                        shapes = [a | b for a, b in zip(shapes, passed.shapes)]
                parameters = Parameters(tuple(t or ANY for t in types),
                                        tuple(s if t else ANY_SHAPE for s, t in zip(shapes, types)))
                record = records[target]
                if record.direct != parameters:
                    records[target] = replace(record, direct=parameters)
                    self.enqueue((target,))
            result = Contents()
            for block in function.blocks:
                if isinstance(block.end, ir.Return):
                    values = block.end.values
                    first = values.prefix[0] if values.prefix else values.tail
                    result |= Contents(NIL) if first is None else Contents(current.get(first), current.shape(first))
            result = result if result.types else Contents(ANY, ANY_SHAPE)
            if records[fid].result != result:
                records[fid] = replace(records[fid], result=result)
                self.enqueue(self.callers[fid])
            if records != summaries.functions:
                self.analyses.update(self.analyses.generation, replace(summaries, functions=records))
        return self.analyses.summaries
