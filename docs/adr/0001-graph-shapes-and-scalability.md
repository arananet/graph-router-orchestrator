# ADR 0001 — The four graph shapes, and where they stop scaling

- **Status:** accepted
- **Date:** 2026-07-25
- **Context:** initial architecture of the graph router / orchestrator

## Context

The design brief proposed a vocabulary of four shapes for agent graphs — chain,
diamond, router, cycle — and asked, explicitly, whether it actually scales.

This ADR answers that. The short version: **the shapes scale, the flat router
does not, and the runtime scales only to one process.** Those three claims have
different evidence behind them, so they are treated separately below.

## Decision

Adopt the four shapes as the *declared execution model*: every capability in the
registry names its shape, and the orchestrator builds a LangGraph from that
declaration rather than from hand-written per-capability code.

```mermaid
graph LR
    subgraph chain
        C1[step] --> C2[step] --> C3[step]
    end
    subgraph diamond
        D0[split] --> D1[branch] & D2[branch] & D3[branch]
        D1 & D2 & D3 --> DV[verify] --> DM[merge]
    end
    subgraph router
        R0{decide} -->|critical| R1[page + triage]
        R0 -->|always| R2[triage]
    end
    subgraph cycle
        Y1[iterate] --> Y2{new findings?}
        Y2 -->|yes, under limits| Y1
        Y2 -->|no / capped / over budget| Y3[stop]
    end
```

The value is not that these four shapes are exhaustive — they are not. It is
that making the shape *explicit and declarative* turns latency and cost into
properties you can read off the graph, instead of emergent behaviour of a loop
nobody has audited. A diamond that has quietly become a chain is a bug you can
write a test for, and `tests/test_shapes.py::test_diamond_runs_branches_concurrently`
is that test.

## What actually scales

**Parallelism is real, and asserted.** Four branches of 100 ms complete in well
under the 400 ms serial cost, with peak in-flight equal to the branch count and
bounded by a shared semaphore. This is the whole economic argument for the
diamond and it is under test, not assumed.

**Routing decisions are structural.** The router shape evaluates named
predicates in the registry, so "why did this take the paging branch" is answered
by a ledger row (`branch=critical predicate=critical_severity`) rather than by
re-running a model and hoping for the same answer.

**Adding a capability is a data change.** Shapes are built from `Capability`
records, so growth costs registry rows, not orchestration code.

**Unbounded discovery is bounded.** The cycle has three exits — converged,
capped, budget exhausted — and reports which one it took. A loop whose only exit
is the hard cap is a design bug even when it passes, which is why convergence is
checked first and reported distinctly.

## Where it stops scaling

### 1. Flat lexical routing degrades sharply past ~100 capabilities

This is the load-bearing limit, and it is measured. `benchmarks/routing_scale.py`
builds synthetic graphs and routes each capability's own trigger with the single
discriminating token removed:

| capabilities | correct | **false routes** | clarify | p50 latency | correct if partitioned by domain |
|---:|---:|---:|---:|---:|---:|
| 20 | 100.0% | **0.0%** | 0.0% | 36 µs | 100.0% |
| 100 | 79.0% | **0.0%** | 21.0% | 98 µs | 94.0% |
| 500 | 22.7% | **0.0%** | 77.3% | 454 µs | 76.0% |
| 1000 | 7.3% | **0.0%** | 92.7% | 929 µs | 59.0% |
| 2000 | 0.7% | **0.0%** | 99.3% | 1.9 ms | 38.0% |
| 5000 | 0.0% | **0.0%** | 100.0% | 6.2 ms | 7.3% |

Three things to read here.

**The safety property holds at every size.** False routes stay at 0.0%
throughout. The router converts scale pressure into *refusals*, not into wrong
answers — it degrades safely, which is the property that was designed for.

**It does not degrade gracefully.** Safe-but-useless is still useless. At 500
capabilities this router asks for clarification three times out of four. The
confidence floor and ambiguity margin are doing exactly their job; there is
simply not enough evidence in an IDF-weighted bag of words to separate twenty
capabilities competing on identical vocabulary.

**Latency is O(number of capabilities).** Every request scores every capability.
6 ms at 5000 capabilities is survivable in isolation and unpleasant under load.
An inverted index over the lexicon would make this O(matching capabilities), and
should be the first optimisation if the graph grows — but note it fixes the
cheap problem, not the expensive one.

The benchmark's workload is deliberately harsh, and the absolute percentages
should not be read as a forecast for a real graph. The *trends* are the finding.

### 2. Domain boosting does not fix it — partitioning does

The obvious mitigation is the one already implemented: boost candidates in a
mentioned domain. Measured, it changes nothing — 22.7% stays 22.7% at 500
capabilities, with or without an explicit domain hint in the request.

The reason is structural, and worth stating because it is easy to get wrong: the
boost is multiplicative and applies to every candidate in the domain equally.
The competitors that actually matter are the *same-domain* ones, so their scores
move together and the margin between them is unchanged. A boost can discriminate
across domains — where the router was already winning — and never within one,
which is where the ties are.

What does work is changing the candidate set rather than the scores. Scoping the
router to the true domain restores 22.7% → 76.0% at 500 capabilities, and
7.3% → 59.0% at 1000: a 3–8× recovery, because both the IDF denominator and the
field of competitors shrink. **The scaling path is hierarchical routing** —
resolve the domain, then re-score within it — not more boosting and not a larger
stoplist. That is deliberately not implemented here: at 17 capabilities it would
be unjustified complexity, and the measurement above is what should trigger it.

### 3. The runtime is one process

Concurrency is `asyncio` inside a single interpreter, bounded by one semaphore.
That is the right size for this system and the wrong size for a fleet:

- **No durability.** Run state is in memory and there is no checkpointer. A
  crash mid-diamond loses the run — and long diamonds and cycles are precisely
  the runs worth resuming. LangGraph supports checkpointing; adopting it is a
  contained change, gated on someone needing it.
- **Token caches are per-process.** N instances mint N times. Authorization
  server load scales with instance count rather than request volume. A shared
  cache (Redis) is the fix, and it must be keyed per subject exactly as the
  in-process one is, or token exchange silently becomes impersonation.
- **Budgets are per-run.** `cost_budget` bounds one cycle. A hundred concurrent
  sweeps are a hundred budgets, and nothing above them says stop.
- **Nested fan-out multiplies.** A capability's `depends_on` chain can itself
  contain diamonds. The semaphore bounds in-flight provider calls, which is the
  thing that matters, but the *cost* of a run is the product of the fan-outs and
  no single number in the registry exposes that.

### 4. Shapes are declared, not inferred

The orchestrator will not decide that something should have been a diamond. This
is intentional — inferred shape is unpredictable latency — but it means a
mis-declared capability stays mis-declared until a human notices. The ledger
makes it visible (a diamond with one branch is legible in the trace); nothing
makes it automatic.

## Consequences

**Accepted.** Adopt the shapes and the flat router, with the limits above
recorded rather than designed around. For a graph of tens of capabilities — the
Lumen Labs seed has 17 — flat routing is measurably correct and costs
microseconds, and hierarchical routing would be complexity bought against a
problem nobody has yet.

The trigger to revisit is concrete and checkable: **when the capability count
passes ~100, or the corpus clarify rate rises above roughly 15%, implement
hierarchical routing.** Re-run `benchmarks/routing_scale.py` before deciding —
the numbers above are reproducible, and a decision this size should rest on the
current measurement rather than on this document's.

Re-examine also if any of these change: runs need to survive a restart
(checkpointing), the deployment becomes multi-instance (shared token cache), or
a global spend ceiling is required across concurrent runs.
