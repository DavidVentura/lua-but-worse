# Compiler internal reuse

## Objective

Give each semantic purpose one owner and share its facts among analysis and emission callers. Keep the existing whole-program and path-sensitive analyses during this work; assess their solver architecture afterward.

## Findings

The whole-program solver knows possible values, allocation sites, function identities, metatables, callbacks and result positions. The per-function analysis adds program-point and control-flow-edge type restrictions. Effects, table writes, escape analysis, forwarding and the backend currently reconstruct overlapping semantics.

Concrete probes show lost precision:

- A plain table read can use frame storage, but `#t` and `t == t` prevent it because storage consumes conservative lowering flags although effects prove no callback.
- A resolved read-only indirect call has no writes according to TableWrites but remains unknown to effects.
- An unrelated `__index` definition makes effects conservatively classify a plain table read as a callback.
- `setmetatable(t, nil)` disables forwarding because a nonempty abstract metatable set containing nil is treated as an actual metatable.

These are opportunities to reuse established proofs. A shared query must preserve conservative behavior when the required proof is unavailable.

## Semantic distinctions

- Scalar values (nil, booleans, numbers) need no reference counting. Pinned strings and static closures provide additional lifetime facts outside the Lua type domain.
- Releasing an owning slot also clears it. Removing a decrement does not automatically remove that state transition.
- Stored table contents differ from a Lua lookup result: nil can invoke `__index`, and a missing destination can invoke `__newindex`.
- Allocation sites denote families of objects. Recursive activations and loop iterations can create distinct objects at the same site.
- Zero returned values differ from one returned nil, even when both give nil when projected into one argument position.
- String indexing can lend ring-buffer storage, so repeated reads cannot automatically be forwarded.
- Whole-program sets and path-sensitive facts answer different questions. Sharing semantics does not by itself require either combining or separating their solvers.

## Commit stages

1. Invocation facts: centralize whether an operation can invoke Lua and make storage, effects, type analysis and emission consume consistent proofs.
2. Mutation footprints: reuse key-sensitive writes and resolved callees across mutation consumers, preserving fresh-call and alias distinctions.
3. Table-access facts: share receiver/metatable and key classification, unify type/shape lookup computation where practical, and preserve forwarding metadata.
4. Ownership operations: centralize reference-count classification and consistent retain/copy/release decisions while preserving slot lifecycle.
5. Result bundles: share count, trailing expansion, positional projection and nil-padding semantics among IR consumers.

Each stage includes focused regression tests and relevant integration checks before its commit. Existing uncommitted compiler work was copied into this worktree and committed separately as the baseline.

## Deferred analysis

After these stages, assess whole-program propagation at control-flow edges, especially call arguments, results and invalidation. Compare one joint solver against cooperating analyses on precision, recursion, convergence, context sensitivity and cost. Call instructions have program points; normal control-flow edges, call-entry edges and return edges must be distinguished explicitly. Make no solver redesign during the reuse stages.

## Implemented stages

- Invocation: operator metadata has one owner, and analyzed invocation facts are shared by type inference, effects, storage and emission; lowering no longer guesses whether Compute invokes Lua. Callable metamethod tables, computed handler keys and concatenation intermediates follow runtime semantics.
- Mutation: effects, table writes and storage share resolved callees. Field forwarding and borrowed loops consume the same key-sensitive write footprints. Writes to fresh objects remain distinct from writes to older objects.
- Table access: shared facts describe callbacks and table redirection separately, including same-site redirected destinations. Nil and empty metatables can permit forwarding. Raw and Lua access facts remain separate where needed, and indexed type/shape inference shares one contents calculation.
- Ownership: one classification combines scalar kinds with proven immortal sources. Constructors, captures, copies and release selection share it. Releasing a reusable slot still clears it, and checked versus proven-reference runtime helpers evaluate their inputs once.
- Results: a shared count and projection model owns unknown-count composition, first-tail projection and missing-value padding. Backend result-count queries consume analyzed facts instead of repeating call classification. Runtime result cardinality still distinguishes zero results from a returned nil.
- Analysis reuse: compilation-local owners retain complete TypeAnalysis results for each IR identity and parameter tuple under a complete summaries snapshot. Equal snapshots reuse their owner, including after an intermediate snapshot. Whole-program flow and effects participate in snapshot equality. Rewritten IR and changed parameters receive new results; structurally unchanged lowering and forwarding preserve identity. Narrowing, builtin-count refinement, constructor-key growth, effects, storage and generic/direct/caller-storage emission share these owners.

Snapshots are registered after construction and are not semantically mutated afterward; compiler updates build replacement summaries. The registry and retained analyses live for one compilation. Reusing analyses under merely similar summaries would require tracking their actual dependencies and is outside this change.

## Validation

Focused tests cover callback retention, callable metamethods, redirection into older tables, forwarding, mutation during iteration, scalar and immortal references, closure captures, coroutine suspension, result expansion and analysis reuse. Behavioral cases compile generated C with runtime kind checks and sanitizers. Terranova compilation was checked separately, including byte-identical C before and after analysis reuse and a C syntax check.

The copied parent console header changes the print API. The baseline already has two tests expecting its older count/type contract: test_result_facts_propagate_through_cart_helpers and test_direct_builtin_calls_take_the_type_of_the_entry_they_reach. These expectations remain outside the compiler reuse changes.
