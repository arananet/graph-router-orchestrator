# graph-router-orchestrator

![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white) ![LangChain](https://img.shields.io/badge/LangChain-1C3C3C?logo=langchain&logoColor=white) ![LangGraph](https://img.shields.io/badge/LangGraph-gray) ![Pydantic](https://img.shields.io/badge/Pydantic-E92063?logo=pydantic&logoColor=white) ![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-2088FF?logo=githubactions&logoColor=white) ![OpenSpec](https://img.shields.io/badge/OpenSpec-enforced-blueviolet) ![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

> A deterministic graph router and orchestrator for A2A agents and local skills,
> with OAuth 2.0 client credentials and RFC 8693 token exchange for enterprise
> deployments.

A request arrives. A **deterministic router** resolves it against a capability
graph — or refuses to guess. The resolved capability then executes as one of
four **graph shapes**, and every call that leaves the company carries an OAuth
2.0 token scoped to the specific agent being called.

Two properties are the point of the whole thing:

- **Routing never guesses.** The router resolves only when the top candidate
  clears a score floor *and* beats the runner-up by a margin. Otherwise it asks.
  Measured across synthetic graphs from 20 to 5000 capabilities, false routes
  stay at **0.0%** — scale turns into clarifications, never into wrong answers.
- **Every decision is auditable.** Each run returns a ledger: which provider ran,
  under which shape, how long it took, and for external agents, which OAuth
  grant authorized it. Token values appear nowhere in it.

---

## Quick start

```bash
git clone https://github.com/arananet/graph-router-orchestrator.git
cd graph-router-orchestrator
python -m venv .venv && .venv/bin/pip install -e ".[dev]"

.venv/bin/pytest                                    # 150 tests, fully offline
.venv/bin/python -m graph_router.cli --list         # show the capability graph
.venv/bin/python -m graph_router.cli "qualify this lead from acme"
```

No credentials and no network access are required: the demo runs against an
in-process mock authorization server and mock vendor agents. Set
`ANTHROPIC_API_KEY` to enable the LLM tie-breaker for requests the graph cannot
resolve on its own.

---

## Usage

```console
$ python -m graph_router.cli "qualify this lead from acme"
status      ok
capability  lead_qualification
strategy    exact  (confidence 1.0)

steps (5, cost 9):
  ok       diamond  a2a.enrichment             2.1ms  auth=token-exchange
  ok       diamond  skill.crm_lookup           0.0ms  auth=local
  ok       diamond  skill.usage_metrics        0.0ms  auth=local
  ok       diamond  skill.verify_sources       0.0ms  auth=local
  ok       diamond  skill.summarize            0.1ms  auth=local
```

When the graph cannot separate two candidates, it says so rather than picking:

```console
$ python -m graph_router.cli --explain --no-llm "can we afford hiring two more engineers"
status      clarify
capability  —

Which of these did you mean?
  • Build a new-hire onboarding plan
  • Forecast cash runway

routing trace:
   0.340  onboarding_plan          token:engineer
   0.340  runway_forecast          token:afford
  note: deterministic gate not met: top=0.340 runner_up=0.340 floor=0.42 margin=0.12
```

In code:

```python
from graph_router import build_demo_orchestrator
from graph_router.mocks import user_subject_token

deployment = build_demo_orchestrator()
result = await deployment.orchestrator.run(
    "which accounts might cancel next quarter",
    subject_token=user_subject_token("priya"),   # RFC 8693 on-behalf-of
)

result.status         # 'ok' | 'partial' | 'failed' | 'clarify' | 'converged' | ...
result.capability_id  # 'churn_risk_analysis'
result.ledger         # one row per provider call, with the OAuth grant used
```

---

## How it works

```mermaid
graph TD
    REQ[request] --> R{deterministic router}
    R -->|exact trigger| CAP[capability resolved]
    R -->|lexical score clears<br/>floor + margin| CAP
    R -->|ambiguous| LLM{LLM tie-breaker<br/>shortlist only}
    LLM -->|picks from shortlist| CAP
    LLM -->|off-list / error / declines| ASK[clarify — nothing runs]
    R -->|no candidate| ASK

    CAP --> DEP[run depends_on closure<br/>in topological order]
    DEP --> SHAPE[execute declared shape]
    SHAPE --> SK[local skill<br/>in-process]
    SHAPE --> AG[A2A agent<br/>OAuth 2.0 bearer token]
    SK --> LED[ledger + result]
    AG --> LED
```

### Intent detection is deterministic first

The layers run in order, and the LLM is never the first opinion:

1. **exact** — a registered trigger phrase appears verbatim → resolved, confidence 1.0
2. **lexical** — IDF-weighted token and bigram overlap against the graph's lexicon
3. **context** — a bounded, multiplicative domain boost (it can sharpen a signal, never create one)
4. **tie-breaker** — only when 1–3 cannot separate the field

The LLM is shown *only the shortlist the graph already produced*. It cannot
introduce a capability, and its answer is re-validated against that shortlist —
so an off-list answer, a timeout, or a declined choice all degrade to a
clarification rather than a misroute. Ambiguity is an outcome, not an error.

### Four shapes, declared as data

Each capability names its shape; the orchestrator builds a LangGraph from the
declaration. Adding a capability is a data change.

| Shape | When to use it | Guarantees |
|---|---|---|
| **chain** | steps genuinely consume each other's output | strict order; a failed step short-circuits the rest rather than fabricating an answer |
| **diamond** | work splits into pieces that don't read each other | branches run concurrently under a semaphore, then verify, then merge; one failed branch degrades to `partial`, all failed skips the merge |
| **router** | the next step depends on what was just found | exactly one branch runs; the predicate that fired is recorded in the ledger |
| **cycle** | discovery of unknown size | three exits — `converged`, `capped`, `budget_exhausted` — and it reports which |

```mermaid
graph LR
    subgraph chain
        C1[step] --> C2[step] --> C3[step]
    end
    subgraph diamond
        D1[branch] & D2[branch] & D3[branch] --> DV[verify] --> DM[merge]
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

### OAuth 2.0 at every trust boundary

Local skills run in-process and mint nothing. Every A2A provider declares an
audience and its required scopes, and calls to it carry a token scoped to
exactly that:

- **`client_credentials`** (RFC 6749) — the orchestrator acting as itself.
- **`token-exchange`** (RFC 8693) — when the request carries a subject token,
  the orchestrator acts *on behalf of* the end user, so the vendor authorizes
  the employee rather than trusting a blanket service account.

Tokens are cached per `(provider, subject, scopes)` — keyed on a hash of the
subject token, never the token itself. If the authorization server grants fewer
scopes than a provider requires, the call is refused **before any request
reaches the agent**. A 401 invalidates the cache and re-mints exactly once.

---

## The example graph: Lumen Labs

The seed models a fictional 11-person B2B SaaS startup — 5 domains, 17
capabilities, 11 local skills and 7 external vendor agents. The mix is the
point: a company this size runs a few in-house skills against its own systems
and pays for a long tail of third-party agents, and the orchestrator routes
across both without the caller knowing which is which.

| Domain | Capabilities | External agents |
|---|---|---|
| Revenue | lead qualification, pipeline review, churn risk, market scan | Northbeam (enrichment), Kestrel (market intel) |
| Support | ticket triage, escalation brief, SLA breach report | Helpscout (triage) |
| Finance | invoice reconciliation, runway forecast, payroll check | Stripe (billing), Deel (payroll) |
| Engineering | incident triage, security sweep, dependency audit, release readiness | Sentinel (security audit) |
| People | candidate screening, onboarding plan, PTO policy | Ashby (screening) |

`market_scan` is backed by a [deepagents](https://github.com/langchain-ai/deepagents)
agent, running as one branch of a diamond alongside an external research vendor
— a deep agent is just another provider, subject to the same timeout, the same
ledger and the same degradation rules as a two-line skill.

---

## Does it scale?

Partly, and the limits are measured rather than asserted. Run
`python benchmarks/routing_scale.py` to reproduce:

| capabilities | correct | **false routes** | clarify | p50 latency | correct if partitioned |
|---:|---:|---:|---:|---:|---:|
| 20 | 100.0% | **0.0%** | 0.0% | 36 µs | 100.0% |
| 100 | 79.0% | **0.0%** | 21.0% | 98 µs | 94.0% |
| 500 | 22.7% | **0.0%** | 77.3% | 454 µs | 76.0% |
| 1000 | 7.3% | **0.0%** | 92.7% | 929 µs | 59.0% |
| 5000 | 0.0% | **0.0%** | 100.0% | 6.2 ms | 7.3% |

**The shapes scale. Flat lexical routing does not, past roughly 100
capabilities.** The safety property holds everywhere — false routes stay at zero
— but safe-and-useless is still useless: at 500 capabilities this router asks
for clarification three times in four.

Notably, the domain boost **does not** fix this: it lifts same-domain rivals
equally, so the margin between the candidates that actually compete is
unchanged. What works is shrinking the candidate set — scoping the router to one
domain recovers 22.7% → 76.0% at 500 capabilities. The scaling path is
**hierarchical routing**, not more boosting.

The runtime is also single-process: no checkpointing (a crash loses the run),
per-process token caches, and per-run cost budgets. Full analysis, including
what to change at each tier and the concrete trigger to revisit, is in
[`docs/adr/0001-graph-shapes-and-scalability.md`](docs/adr/0001-graph-shapes-and-scalability.md).

---

## Testing

```bash
pytest                               # 150 tests, no network, no credentials
pytest tests/test_shapes.py          # concurrency, degradation, loop termination
pytest tests/test_intent_corpus.py   # labelled routing corpus
```

The suite is hermetic — the mock authorization server and mock A2A agents are
in-process `httpx.MockTransport` handlers, so nothing binds a port. Three
assertions are worth knowing about:

- `test_diamond_runs_branches_concurrently` — four 100 ms branches must finish
  in well under the 400 ms serial cost. It is the only thing standing between a
  diamond and an accidental chain; if it flakes on a loaded runner, widen the
  bound rather than deleting it.
- `test_corpus_has_no_false_routes` — the headline metric. A request that
  resolves to the wrong capability is worse than any number of clarifications.
- `test_token_never_appears_in_response_or_logs` — dispatch under `caplog`,
  asserting the token string is absent from the result, the trace and the logs.

The routing corpus has three buckets — verbatim, paraphrase, refusal — because a
single blended accuracy number hides which layer is carrying the load. The
refusal rows are assertions, not known failures: a router that never declines is
one that misroutes silently.

---

## Contributing

This project uses **OpenSpec** for spec-driven development — every feature or
bugfix starts with a spec file under `.openspec/specs/`. See
[`docs/OPENSPEC.md`](docs/OPENSPEC.md) for the workflow, or
[`CONTRIBUTING.md`](CONTRIBUTING.md) for the contributor checklist.

When you add a capability to the registry, add corpus rows for it in
`tests/corpus.py` in the same PR — a capability with no corpus coverage is an
untested route.

---

## Documentation

| Topic | Where |
|---|---|
| Shapes and scalability analysis | [`docs/adr/0001-graph-shapes-and-scalability.md`](docs/adr/0001-graph-shapes-and-scalability.md) |
| Spec-driven workflow | [`docs/OPENSPEC.md`](docs/OPENSPEC.md) |
| Branch protection setup | [`docs/BRANCH_PROTECTION.md`](docs/BRANCH_PROTECTION.md) |
| Security policy | [`SECURITY.md`](SECURITY.md) |
| Support channels | [`SUPPORT.md`](SUPPORT.md) |
| Release history | [`CHANGELOG.md`](CHANGELOG.md) |

---

## License

[MIT](LICENSE)

---

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/H2H51MPWG)
