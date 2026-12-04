# Compiler refactor plan

Status: implementation in progress in the compiler worktree; stages 1–6 committed, stage 7 under integration.

## Implementation progress

| Stage | State | Evidence and remaining work |
| --- | --- | --- |
| 1 | Committed: `061899e` | Unified count/reference representations and invocation dispatch; 663 sanitizer-backed tests passed. |
| 2 | Committed: `9301639` | Function-owned facts and immutable solved results replaced snapshot-owned cache entries. |
| 3 | Committed: `fe7ee76` | Preserved refinements and scheduled dependent functions; 668 sanitizer-backed tests passed across stages 2–3. |
| 4–6 | Committed together: `cec2477` | Executable edges, function activation, point-local bindings, finite call-site contexts, coroutine dependencies and matched normal returns; 692 sanitizer-backed tests passed. The driver prunes unreachable IR before emission. |
| 7 | In progress, uncommitted | Consumers now project CFE results; TypeFlow, the corrective refinement pass and the AST count solver have been removed from the working tree. Field forwarding has a separate must-equality fact phase over executable edges and a pure rewrite. Full validation and cleanup remain. |

The stage 7 integration gate is still open. The first broad consumer run passed 628 tests and exposed six failures: three involve preservation of global narrowing, one is a variadic return runtime failure, and two emitted-code expectations need review against more precise matched-call counts. Standalone analysis fixtures and immutable-result sharing tests are being migrated to explicit CFE entry contracts. Specialized emitted bodies also need pruning to their own reached contexts. These changes are not yet claimed complete.

Startup initialization remains a separately justified pre-activation must-initialization proof. Its purpose is deciding whether a global read may precede its first write; it delegates invocation semantics and does not solve value/type transfers. Replacing it safely would require invocation provenance and a coordinated must domain, rather than another full value solve. This follows the separately justified purpose allowance in the removal ledger below.

Final acceptance still requires the complete sanitizer-backed suite, Terranova compilation/workload review, removal accounting, and a committed stage 7 result. Integration into the master checkout has not been performed for these stages.

This plan supersedes the deferred solver work in INTERNAL_REUSE.md. It combines control-flow-edge (CFE) propagation, removal of excess abstraction, and correction of fact ownership and analysis scheduling. It targets the compiler now applied to the master checkout, including the semantic reuse changes.

## 1. Outcome

One authoritative analysis supplies value, callable, shape, invocation, count and mutation facts at the program points where they hold. Facts have owners and explicit dependencies. An unchanged function is not solved again because an unrelated function changed. The driver preserves established refinements instead of rebuilding and discarding them.

Existing passes become consumers or IR transformations over those results. Shared semantics replace old implementations; adapters introduced during migration are removed before the corresponding stage is complete.

Implementation is authorized in the worktree; integration into the master checkout remains a separate action.

## 2. Problems to fix together

### Fact ownership and repeated solving

The supplied Terranova trace contains 1,175 TypeFlow solves across eight whole-cart snapshots. Parameter changes in a subset of functions, three local call counts, and replacement of an effects container invalidate flows for unrelated functions. The inner driver repeatedly reconstructs base summaries from valueflow, reverting parameter refinements before narrowing them again.

The current registry avoids duplicate solves only when complete TypeSummaries snapshots compare equal. It does not express which facts an individual function actually depends on. Its full-snapshot equality and retained snapshot history are mechanisms to retire.

### Extra abstraction without full migration

The previous changes centralized several decisions but added production code and left parallel representations:

- Ownership, Retain and Release encode overlapping decisions and translate between each other.
- ResultCount coexists with integer counts, UNKNOWN and conversion methods.
- Invocations.runs_code and effect_facts.runs_code both dispatch over operations.
- AnalysisCache and Analyses compensate for global snapshot ownership.
- Invocation and table helpers retain snapshots for queries made after solving.

Each replacement below must identify and remove the mechanism it supersedes. New capabilities can justify additional code, but consolidation alone must demonstrate removed decisions and reduced interfaces.

### Precision lost across program points and calls

Read-only probes established these cases:

| Source pattern | Current loss | Required capability |
| --- | --- | --- |
| `f=a; f(); f=b; f()` | Both calls see both targets | Strong updates to ordinary local bindings, including callable identities |
| Assignment under `if false` | Assignment still contributes | Executable CFG edges |
| Global store inside an uncalled function | Store still contributes | Function activation reachability |
| Local reassigned between two table constructors | Both loads see both sites | Shape facts in program-point state |
| `id(1)` and `id("x")` | Both results join number and string | Matched returns plus context-sensitive evaluation or parameterized summaries |
| Numeric guard followed by `rnd(x)` | A numeric local result is replaced by broader cart-wide facts | Coordinated transfer semantics without SOLVED replacement |

Moving existing flow-insensitive facts onto edges would not, by itself, fix these losses.

## 3. Fact ownership

Keep a compilation owner for immutable source/configuration data and give each function ownership of its own records. Ownership is distinct from cache validity: a function-owned export can still be an input to another function.

### Immutable compilation inputs

Resolution, closure capture/boxing decisions, builtin/API contracts, ordered native entries/defaults, source-to-IR identities and compiler modes belong to the compilation. Changing them creates a new compilation or explicit generation. Runtime clients are wired in the composition layer, never at module import.

### Function-owned records

Separate the following portions of a function record so their changes can be observed independently:

| Portion | Contents | Role |
| --- | --- | --- |
| Entry facts | Parameter types and shapes for direct and generic entry modes | Inputs to the function's solve |
| Call-site facts | Result cardinalities and selected/possible targets at its calls | Inputs or locally derived facts, with their own producer dependencies |
| Exports | Returned values/shapes/cardinality, effects and outgoing call contributions | Outputs consumed by callers or callees |
| Solved body | Facts at values, program points and edges for a particular entry contract | Cached analysis result |

A function's own computed result/effects are not automatically part of its input key. A recursive call creates an explicit dependency on those exports, like any other callee read.

Changing a callee's parameters does not directly invalidate all its callers. Recompute the callee; notify callers only if an export they consume changes. Direct and generic entries remain distinct contracts, but equal contracts can share a solve when their remaining inputs are also equal.

### Cart-owned facts

Globals and their shapes, captured values and shapes, fields, unknown-key writes, shape keys/fields, elements, entries, metatables, constructed-key information and the whole-program ValueFlow initially belong to one immutable cart generation.

A new grown-keys/IR/valueflow round can initially replace this generation and conservatively invalidate its dependents. Local parameter, call-count and effect updates must not replace the cart generation.

Under the eventual CFE engine, these become individual fact nodes and subscriptions. The initial broad cart generation is a bounded first migration step, not the permanent reason to rerun every function after any heap fact changes.

## 4. Dependencies and safe reuse

The initial function input key consists of:

- the logical IR body and its revision;
- the actual entry parameter contract and applicable compilation mode;
- result counts at this function's call sites;
- the result/effect exports of callees consulted by its transfer or published queries;
- the cart-fact generation;
- dependencies on target resolution, unknown calls and any remaining bootstrap facts.

The dependency set must cover indirect and method targets, callable tables, metamethods, iterators, builtin callbacks and coroutines. Direct callees alone are insufficient. Record dependencies on the relevant exported fact portions, not on every field of the callee's function record.

Use explicit typed fact queries to record reads. Do not build a generic proxy framework that intercepts arbitrary dictionary access. Reads that aggregate an unknown name, key or target need an explicit aggregate dependency so later additions are visible. Replacing a target set refreshes its dependency subscriptions.

Initially, any dependency that cannot yet be represented precisely remains covered by an explicit cart or bootstrap generation. That is conservative invalidation, with a named removal stage; it must not silently reuse an incompletely keyed result.

### Cached results must not retain stale query state

Current TypeFlow, Invocations, TableFacts and effect scans retain references to their original summaries. Reusing such an object under a smaller key is unsafe if a downstream query reads a fact absent from that key.

Replace this cache payload with an immutable solved result. Materialize the type/shape/value, call count/selection, invocation and access facts needed for actual IR operations, and include their read dependencies in the result's validity key. Keep mutable worklist state inside the solve. Do not rebind a shared cached flow to newer summaries.

If a consumer needs a query not already materialized, it must query the current fact store and register the additional dependency before the answer is cached or published. It cannot consult an older whole-cart snapshot hidden inside a helper.

Every recomputation refreshes its dependency subscriptions, even if its exported answers remain equal: the set of producers that can change those answers may have changed. Register a read before inspecting a pending or empty producer. Separately compare exported semantic content; equal exports do not wake consumers or advance an export revision.

Use revisions for scheduling and immutable semantic input values for cache equality. A changed revision can carry a value equal to an earlier one. During migration retain at most the current and previous solved input combination per function/entry contract; report eviction misses explicitly. Reuse guarantees apply to retained combinations and repeated current inputs, not unlimited history. The eventual incremental engine retains current node states and dependencies. Stable fact IDs and revisions replace whole-snapshot comparisons and historical IR-version searches.

## 5. Preserve refinements in the driver

For each cart generation:

1. During the initial driver migration, run the cart/valueflow computation and seed function entry/export facts once from its conservative bounds.
2. Maintain the refined function table while processing local changes; do not reconstruct base TypeSummaries inside the call-count loop.
3. Queue functions whose entry contracts, call-site facts or consumed exports changed.
4. Publish changed outgoing arguments, results, counts and effects to their dependents. Unchanged exports stop propagation.
5. Settle recursive dependency components fairly. Preserve a caller's saved local state across a call, applying the actual mutation footprint to shared state.
6. Run constructor-key growth from the established results. Rebuild only affected IR bodies; start a new cart generation when required facts change.
7. Let storage and generic/direct/caller-storage emission consume the established solved results. They do not start fresh TypeFlows to obtain a projection.

During migration, the existing local algorithm performs refinement as well as widening. Replacing an unknown effect/count with a precise one can retract earlier conclusions. Recompute the affected function/component from its valid inputs rather than unioning incompatible old results or assuming every update has one direction.

The final CFE solve starts from actual engine/external roots and reached literal/allocation operations, not by inserting old cart-wide upper bounds as observed values. Otherwise dead-code pollution would persist. It uses a documented monotone domain and dependency worklist within each fixed IR generation. IR rewrites start a new generation for their affected dependencies. No unchanged base/narrowed parameter lists should alternate merely because the driver restarted a phase.

## 6. Remove redundant representations before extending the solver

### Result cardinality

Use one count representation across builtin contracts, argument expansion, summaries, analysis and emission. Distinguish a known count from a genuinely varying count. Pending computation belongs to solver state; a reachable return of zero values is a real return bundle, not pending or nil.

Migrate callers fully and remove integer UNKNOWN count arithmetic, from_legacy/to_legacy conversions and duplicated call-result classification. Runtime integer counts remain at the C boundary. Keep nil padding at scalar projection and argument expansion boundaries.

### Reference handling

Retain one reference-handling classification derived from kinds and positive lifetime/provenance facts. Remove overlapping Retain/Release enums and their translations. Scalar representation and immortal references remain distinguishable where a consumer actually needs that distinction.

Retain/copy/drop selection consumes this one classification. Slot clearing, ownership transfer and lifetime are explicit storage operations; removing a decrement must not remove a necessary slot clear. Preserve single evaluation of expressions and safe self-assignment.

### Invocation and access semantics

One operation transfer implementation determines possible user-code invocation. Startup/bootstrap analysis supplies conservative input facts to that implementation instead of maintaining a second dispatch table.

Table access returns a single access result describing values, possible destinations, redirection and invocation. A redirected write remains distinguishable from a callback and from a write to a fresh local object. Remove overlapping dispatch and helper wrappers once their consumers migrate.

Avoid adding an interface that merely renames or forwards existing data. Domain types should establish a useful invariant or replace a representation.

## 7. CFE state and IR

Keep backend IR initially. Calls are ordinary operations inside blocks, so use analysis program points identified by function, block and instruction position. Branch edges connect block exits to entries; call edges connect an operation to a callee entry and its matching continuation.

The authoritative state carries possible abstract values, including callable identities and allocation sites. Types and shapes are projections restricted by the state at the point of use, rather than independently solved answers reconciled afterward.

Represent control reachability separately from pending value propagation, unknown values, nil and return cardinality. No value observed yet is not evidence for a normal return or an arbitrary value.

Executable-operation gating controls publication of all effects and shared writes, including weak heap writes. Activation covers the main chunk, engine entries, calls through _ENV and escaped values, externally retained callbacks, and coroutine entry/resume protocols. Preserve required startup ordering and use explicit unknown facts at actual external boundaries.

Ordinary unboxed locals use strong assignment transfer. Shared captures, globals and heap cells use explicit shared-state effects. Phi values read the facts on their own executable predecessor edges. Guards restrict the same value domain that feeds call resolution and shape queries.

Forwarded value/field equalities are must-facts: paths retain them only when they agree on the same available value. Possible values are may-facts and join by union. Keep these join rules distinct even when one engine schedules them. The final fields.forward_fields becomes a pure rewrite over these authoritative must-facts; remove its separate fixed-point, alias reconstruction and mutation decisions. Preserve source evaluation and IR retention/liveness obligations, dominance and string-borrow lifetime conditions; do not invent new IR phis just to retain an equality the incoming paths do not agree on.

### Calls and contexts

At each invoking operation:

1. Resolve targets from its incoming state.
2. Project arguments into target entry facts and register return/effect dependencies.
3. Resume that operation's continuation with the corresponding result bundle and shared-state effects when normal return is possible.

The same machinery covers explicit calls, indexing, operators, iterators, builtin callbacks and coroutine protocols. Errors and suspension have distinct transfers; a nonreturning recursive component does not activate a normal continuation.

Start with a finite context per incoming syntactic call site, plus explicitly modeled engine/external entries. Recursive call sites reuse contexts instead of extending an unbounded call history. This separates the two direct id calls in the motivating example. It still merges different dynamic invocations of one wrapper's internal call site; richer contexts or parameterized summaries are a later precision decision.

A shared emitted function body uses the join of contexts reaching that body. Caller-specific proofs remain usable at the callers. Distinguish direct-body and generic-body contracts while avoiding duplicate solves for equal inputs.

### Heap boundary

Initially keep allocation-site heap summaries and weak heap updates. A single site may represent several loop/recursive activations; a one-site points-to set does not prove one concrete object.

Preserve raw/Lua access, missing/nil field behavior, computed keys, recursive fresh-object distinctions, metatable redirection, aliasing and reentrant callbacks. Coroutine yield/resume carries explicit value and mutation dependencies. Strong field updates require a separate uniqueness/alias proof and are outside the first CFE delivery.

## 8. Commit stages and required removals

| Stage | Deliverable | Mechanisms removed or replaced | Gate |
| --- | --- | --- | --- |
| 1 | One cardinality and reference-handling representation; one invocation dispatch | Legacy count conversions, redundant ownership enums, duplicate operation dispatch | Existing behavior and precision retained; production add/remove accounting supplied |
| 2 | Function/cart fact ownership and immutable solved results | Whole TypeSummaries as the cache key; retained old-snapshot query helpers | Unrelated parameter/count/export changes do not trigger a solve; relevant indirect/callback changes do |
| 3 | Persistent refinement and dependency scheduling | Rebuilding base summaries in the inner loop; whole-function sweeps after local changes | No artificial base/narrowed oscillation; recursive dependencies settle correctly |
| 4 | Function activation and executable CFG edges | Unconditional registration of operations/effects from uncalled or provably dead code | Provably unexecuted operations stop publishing facts; still conservative for branches requiring stage 5 precision |
| 5 | Program-point values, identities and shapes | Function-wide local identity/shape unions; SOLVED replacement for migrated operations | Sequential calls and reassigned tables retain point-specific facts; numeric guard precision survives |
| 6 | Matched calls/returns and finite contexts | One undifferentiated parameter/return node per function; corrective narrowed pass for migrated facts | Separate callers retain results; callbacks, nonreturning recursion and multiret work |
| 7 | Consumer migration and cleanup | Independent whole-program/local reconciliation, forwarding fixed-point, broad migration-only bootstrap generations, obsolete cache layers and compatibility views | Backend, storage, effects and forwarding use authoritative facts; full regression and workload review |

Stages are reviewable commits, with their removals completed before moving on. Stages 2 and 3 should be designed together so new ownership does not become another layer over the old driver. CFE stages extend the same fact store and dependency scheduler; they do not introduce another solver ownership hierarchy.

The final removal ledger must explicitly cover both loops of TypeFlow.analyze, bounded/bounded_shapes and SOLVED reconciliation, the corrective narrowed pass, the global function parameter/return propagation, and the independent field-forwarding solve. Result cardinality comes from reachable IR return edges rather than a second AST return-count algorithm. Startup initialization and suspension reachability must use the authoritative graph or retain a separately justified purpose with no duplicate transfer semantics. Replace cart-global yielded/resumed value buckets with the chosen abstract coroutine/context dependencies; a remaining aggregate must be a deliberate summary output. Semantically necessary wildcard dependencies for unknown keys/targets survive; broad tokens used only to cover incomplete migration are removed.

## 9. Review and validation gates

### Invalidation and scheduling

Instrument actual solves and dependency-triggered scheduling in tests and workload tooling. Report misses by IR revision, entry facts, local counts, consumed exports, target set and cart generation. Keep volatile measurements out of production comments.

- Equal complete semantic keys reuse one retained result across storage and all emitted body variants. Different generic/direct parameter contracts miss; a storage-placement variant alone does not change analysis inputs.
- Changing parameters of an unrelated function does not invalidate this function.
- A parameter update wakes its function; callers wake only if consumed exports change.
- Changing three call counts initially wakes their containing functions, then only dependents whose consumed outputs change.
- Changing an indirect target, handler, callback effect, captured/global fact or relevant heap fact invalidates every affected result.
- Cart-generation changes conservatively invalidate dependents until finer cart subscriptions are implemented.
- Restoring an earlier valid input combination within the bounded retention window reuses its result. An evicted combination can be recomputed, with an explicit eviction reason; no whole-cart snapshot history is retained.
- Mutually recursive components terminate; no queued change is lost because an export was initially empty.

The supplied Terranova snapshot trace is the baseline workload. The target is no duplicate solve for the same complete relevant input key, not a promised exact run count. Parameter changes can legitimately propagate to additional callers if result/effect exports change. Publish the actual run/dependency breakdown for review.

### Semantics and precision

Compare published value/type/shape/count/effect facts, generated C where behavior should be unchanged, and full runtime behavior. Precision improvements intentionally change some facts and emitted code; each difference needs an explanation and a focused regression.

Cover sequential callee assignment, dead branches/functions, table reassignment, numeric guards, distinct callers, recursive/nonreturning functions, generic/direct entries, zero versus nil results, varargs and multiple returns, dynamic keys, table redirection, fresh versus older objects, closures/boxes, aliasing, ownership transfer and coroutine suspension.

Use runtime kind checks and sanitizer runs for lifetime-sensitive paths. An old solver can be a temporary test oracle during migration; do not retain it as a production fallback or run both implementations during normal compilation.

### Complexity

Each stage reports production additions and deletions separately from tests and this document. List the removed decision owners and the remaining ones. Justify any production growth by a specific new capability. Test observable semantics and real invalidation boundaries; avoid building large suites that only mirror enum-to-enum translations.

Completion means the replacement owns the purpose and the superseded mechanism is gone. A lower TypeFlow count alone does not establish either correctness or architectural simplification.
