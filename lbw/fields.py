"""Field forwarding: a read of a table's field that the same function already knows the value of becomes that value.

What a function knows maps a table value and a constant key to the value its field holds: the last read of that
field gave it, or the last write stored it. It also knows which value each of its plain locals holds, so that
reading a local again gives the same table rather than a new value. A read or write only counts when the table's
metatables cannot redirect it; whatever else the value can be fails to
index, so a read that an earlier access of the same value went through can't fail either. A table whose metatables
have __index but no __newindex still holds what is written to it, and a read of a key it was last given a value other
than nil finds that value there without asking __index. Knowing a field is lost
to a write that may reach it: one by a key that can be its key, to a table built where its table may have been
(table_writes.py), and to anything that may run code that isn't followed. Tables a call builds are new to it, so the
call's writes to them can't touch what the caller already holds. Paths that meet keep what every one of them knows,
which makes the value defined on all of them, so it dominates the read it replaces.
"""
from dataclasses import replace

from . import ir
from collections.abc import Mapping


def forward_fields(functions: dict[int, ir.Function[ir.Lowered]],
                   facts: Mapping[int, Mapping[tuple[int, int], ir.Value]]) -> dict[int, ir.Function[ir.Lowered]]:
    def forwarded(op: ir.Operation[ir.Lowered], value: ir.Value) -> ir.Alias[ir.Lowered]:
        (result,) = ir.results(op)
        return ir.Alias(result, value)

    rewritten = {}
    for fid, function in functions.items():
        blocks = []
        for block in function.blocks:
            operations = tuple(forwarded(op, facts[fid][block.index, position])
                               if (block.index, position) in facts[fid] else op
                               for position, op in enumerate(block.operations))
            blocks.append(replace(block, operations=operations))
        rewritten[fid] = function if tuple(blocks) == function.blocks else replace(function, blocks=tuple(blocks))
    return rewritten
