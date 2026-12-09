import itertools
from dataclasses import dataclass, field
from typing import Optional

from .builtin_facts import Builtin, Calls, Retains
from .cartfold import CartFolder
from .startfold import StartFold
from .evaluate import Evaluation, Evaluator, Folded, FoldedTable


@dataclass(frozen=True)
class Folder:
    """Works out calls of the runtime's builtins whose arguments are all constants, by running them in the
    evaluator, when their facts say the result depends on nothing else; and calls of the cart's own functions that
    depend on nothing but their arguments, when it has them."""
    evaluator: Evaluator
    builtins: dict[str, tuple[str, Builtin]]    # pico-8 name -> its C symbol and facts
    functions: Optional[CartFolder] = None
    # the constructor sites of tables folded inside others, which no expression of the cart makes: numbered apart
    # from expressions, whose sites are their ids
    nested_sites: "itertools.count[int]" = field(default_factory=lambda: itertools.count(-1, -1))
    # the calls at the start of _init worked out, by the id of their call expression
    starts: dict[int, StartFold] = field(default_factory=dict)

    def folds(self, name: str) -> bool:
        """Whether a call of the builtin gives what the evaluator does with the same constant arguments."""
        if name not in self.builtins:
            return False
        facts = self.builtins[name][1]
        return facts.calls == Calls.NEVER and not (facts.external or facts.suspends or facts.writes or facts.array_writes)

    def fold(self, name: str, args: tuple[Folded, ...]) -> Evaluation | None:
        if not self.folds(name):
            return None
        symbol, facts = self.builtins[name]
        # of a table only its contents are the same in the evaluator: what keeps it, hands it back or prints it
        # sees another table
        if any(isinstance(arg, FoldedTable) for arg in args) and (not facts.reads or facts.retains == Retains.EVERYTHING):
            return None
        results = self.evaluator.call(symbol, args)
        return Evaluation(results, ()) if results is not None else None

    def folds_function(self, name: str) -> bool:
        return self.functions is not None and self.functions.folds(name)

    def fold_function(self, name: str, args: tuple[Folded, ...]) -> Evaluation | None:
        assert self.functions is not None, "only a function folds_function says folds"
        return self.functions.fold(name, args)

    def start_fold(self, call: int) -> Optional[StartFold]:
        return self.starts.get(call)

    def nested_site(self) -> int:
        return next(self.nested_sites)
