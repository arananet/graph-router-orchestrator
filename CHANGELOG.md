# Changelog

All notable changes to `graph-router-orchestrator` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
Guidelines:
- Add a new entry under `## [Unreleased]` as you work — no batching up for release day.
- Group entries under: Added, Changed, Deprecated, Removed, Fixed, Security.
- Reference the spec slug and PR number:  "Added dark mode (spec: dark-mode, #42)".
- On release, rename `[Unreleased]` to the new version with the release date,
  and open a fresh `[Unreleased]` section at the top.
- The release-drafter workflow auto-populates draft release notes from PRs —
  keep PR titles tidy so they flow straight into here.
-->

## [Unreleased]

### Added
- **Graph router and orchestrator** — deterministic capability routing with an
  LLM tie-breaker used only when the graph cannot separate the field
  (spec: `deterministic-intent-router`, `graph-capability-registry`)
- **Four execution shapes** built as LangGraph state graphs from registry data —
  `chain`, `diamond`, `router`, `cycle` — with bounded concurrency, per-step
  timeouts, partial-failure degradation and a per-run audit ledger
  (spec: `graph-orchestrator-shapes`)
- **OAuth 2.0 transport** for outbound A2A calls: `client_credentials` (RFC 6749)
  and token exchange (RFC 8693) for on-behalf-of, cached per
  `(provider, subject, scopes)` (spec: `a2a-oauth-transport`)
- **A2A agent card discovery** at `/.well-known/agent.json` with fallback to
  `/.well-known/agent-card.json`; returns a reviewable proposal and never
  writes to the registry. Publishes the orchestrator's own card too
  (spec: `a2a-agent-card-discovery`)
- **YAML/JSON registry file format** — lossless, byte-stable, defaults omitted
  (spec: `registry-file-format`)
- **Routing lint** — seven checks for graphs that are structurally valid but
  route badly; `--lint` exits non-zero on errors so CI can gate on it
  (spec: `capability-graph-lint`)
- **Configuration wizard** — interactive graph authoring that validates and
  lints every mutation, importing external agents via discovery
  (spec: `graph-configuration-wizard`)
- Lumen Labs seed graph: 5 domains, 17 capabilities, 11 local skills and 7
  external vendor agents, one backed by a `deepagents` agent
- `benchmarks/routing_scale.py` and
  [`docs/adr/0001`](docs/adr/0001-graph-shapes-and-scalability.md) — measured
  scalability analysis of where flat lexical routing stops working
- Roles section in spec templates (`implementer`, `reviewer`, `qa`, `product_owner`) for per-spec responsibility assignment
- `roles.default_*` block in `.openspec/config.yaml` and `.openspec/defaults.yaml` for repo-wide default role assignments
- `scripts/openspec scaffold` now reads `roles.default_*` from config and pre-fills new specs
- Onboarding interview (`.openspec/onboarding.yaml`) prompts for default implementer / reviewer / qa / product_owner
- `Makefile` with convenience targets: `check`, `scaffold`, `scaffold-bug`, `test`, `status`, `setup`, `cleanup-template-specs`, `apply-branch-protection`
- `scripts/cleanup-template-specs` removes the template's internal design specs from a fresh fork
- `.vscode/settings.json` and `.vscode/extensions.json` with YAML schemas, markdownlint config, and recommended extensions
- `renovate.json.example` as an opt-in alternative to `dependabot.yml`
- Spec lifecycle state diagram in [`docs/OPENSPEC.md`](docs/OPENSPEC.md)
- **Enterprise hardening:**
  - `.github/workflows/license-scan.yml` + `.licenses/policy.yaml` — ScanCode-based OSS license enforcement
  - `.github/workflows/container-scan.yml` — Hadolint + Trivy scanning, auto-skips when no Dockerfile present
  - `.github/workflows/spec-metrics.yml` — weekly DORA-style report on spec status, role coverage, PR→spec link rate
  - `docs/branch-protection-ruleset.json` + `scripts/apply-branch-protection` — one-command branch protection bootstrap
  - `SECRETS.md` — secrets-management policy with rotation cadences and incident response
  - PR template extended with accessibility, privacy / data-handling, and security checklists
- `CONTRIBUTING.md` documents the `roles` block in the spec workflow
- `CLAUDE.md` Step 5 now instructs Claude to walk users through `roles` during scaffolding
- `CLAUDE.md` Step 6 now instructs Claude to clean up template-internal specs

### Changed
-

### Deprecated
-

### Removed
-

### Fixed
- `spec-check` workflow invoked `pytest` without installing Python or the
  project's dependencies — harmless on an empty template, broken as soon as the
  repository contained code

### Security
- Discovered agent cards are treated as untrusted input: a card declaring an
  endpoint on a different host than served it is flagged, scopes outside the
  operator's approved set are dropped, and oversized bodies are refused
- OAuth token values are redacted from reprs, run results, traces and logs, and
  the token cache keys on a hash of the subject token rather than the token

---

## [0.1.0] — YYYY-MM-DD

### Added
- Initial release.

[Unreleased]: https://github.com/arananet/graph-router-orchestrator/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/arananet/graph-router-orchestrator/releases/tag/v0.1.0
