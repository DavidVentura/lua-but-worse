from dataclasses import dataclass

from .builtin_facts import Builtin, Calls, Retains
from .evaluate import Evaluator, Folded, FoldedTable


@dataclass(frozen=True)
class Folder:
    """Works out calls of the runtime's builtins whose arguments are all constants, by running them in the
    evaluator, when their facts say the result depends on nothing else."""
    evaluator: Evaluator
    builtins: dict[str, tuple[str, Builtin]]    # pico-8 name -> its C symbol and facts

    def fold(self, name: str, args: tuple[Folded, ...]) -> tuple[Folded, ...] | None:
        if name not in self.builtins:
            return None
        symbol, facts = self.builtins[name]
        if facts.calls != Calls.NEVER or facts.external or facts.suspends or facts.writes or facts.array_writes:
            return None
        # of a table only its contents are the same in the evaluator: what keeps it, hands it back or prints it
        # sees another table
        if any(isinstance(arg, FoldedTable) for arg in args) and (not facts.reads or facts.retains == Retains.EVERYTHING):
            return None
        return self.evaluator.call(symbol, args)
