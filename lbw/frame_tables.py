"""What a table built in a frame's storage can come to hold, which decides whether it counts references.

Nothing finds such a table when its frame returns: the compiler proved it dies before then, and each reference to it
is released where the code stops needing it. A table that holds something to release when it dies (a counted value,
a buffer its parts took from the pool, a metatable) has to know when its last reference goes, so it counts them.
One that can hold nothing of the kind needs no count at all, and its releases are tag tests that do nothing.
"""
from enum import Enum
from typing import Container, Optional

from .ownership import immortal
from .valueflow import Primitive, Str, ValueFlow


class FrameTable(Enum):
    """rt_frame_table"""
    PLAIN = "RT_FRAME_PLAIN"
    COUNTED = "RT_FRAME_COUNTED"


def frame_table(flow: ValueFlow, site: int, layout_keys: Optional[frozenset[bytes]],
                captured_functions: frozenset[int], pinned: Container[int]) -> FrameTable:
    """How a table of site, built in a frame's storage with its layout's keys or, for a constructor of positional
    values, its elements there, counts references: PLAIN when nothing can make it hold anything to release."""
    if not all(immortal(value, captured_functions, pinned) for value in flow.metatable(site)):
        return FrameTable.COUNTED
    keys = flow.table_keys(site)
    if layout_keys is None:
        # elements past those it was built with take an array from the pool, and any other key a hash part
        if keys - {Primitive.NUMBER} or flow.resized(site):
            return FrameTable.COUNTED
        held = flow.elements(site)
    else:
        if any(not isinstance(key, Str) or key.value not in layout_keys for key in keys):
            return FrameTable.COUNTED
        held = frozenset().union(*(flow.field(site, key.value) for key in keys))
    if all(immortal(value, captured_functions, pinned) for value in held):
        return FrameTable.PLAIN
    return FrameTable.COUNTED
