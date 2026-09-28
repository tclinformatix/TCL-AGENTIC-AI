---
task: ai-request-understanding
status: READY_FOR_IMPLEMENTATION
---

# Objective

Make Nexora AI reliably understand what users want: interpret the outcome, do the minimum work needed, resolve only ambiguity that matters, verify the result against the request, and back answers with evidence. Build on existing HRM/ERP analytics rather than new business logic. No regressions.

# Current State

Planning done; no implementation code written. Design in `architecture.md`, checklist in `plan.md`.

Findings that shaped the design:
- `agent/tools/router.py` is lexical; no match → no tools → model told "not a request for data" (root of misreads).
- Follow-up continuity relies on `_ELLIPTICAL = 2` / `_is_an_answer`; state is only `Message.grounding` + text `carried_findings`.
- 25 tools; only analytics tool is `attendance_today`.
- `ClaimGate` catches invented actions/lookups, not wrong numbers or incomplete answers.
- HRM `dashboard/core` (AnalyticsProvider registry, ScopeFilter, params, periods, attendance_math, freshness envelope) and ERP `analytics/` are already a governed dataset layer; HRM `dashboard/manifest/catalog.py` lists widgets + report_engine Exports per caller.
- `LLMProvider.complete()` exists in `agent/providers/base.py` (non-streaming) for the interpreter call.

# Completed

- [x] Codebase exploration (AI repo, HRM dashboard, ERP analytics)
- [x] Architecture and phased plan
- [x] Target model decided

# Remaining

See `plan.md`, starting with Phase 0.

# Relevant Files

AI repo (Nexora Agentic AI):
- `CLAUDE.md` — binding design rules (§3c–3f); read first
- `agent/loop.py` — turn orchestration; wiring point for interpreter/state/completion
- `agent/runtime.py` — `_recent_tools`, `_offered_last_turn`, `_complete`; persist WorkState here
- `agent/tools/router.py` — lexical scoring to generalise; small-talk short-circuit to keep
- `agent/prompts.py` — `capability_message` no-tools wording to change
- `agent/context.py` — carried findings / cards
- `agent/tools/results.py` — add `evidence` field
- `agent/tools/registry.py`, `executor.py`, `confirmed.py` — ToolSpec, scope enforcement, write path
- `agent/grounding.py` — add FigureCheck
- `agent/budget.py` — tiers
- `conversations/models.py` — Message.grounding/blocks; add WorkState, Evidence

HRM:
- `dashboard/core/provider.py`, `scope.py`, `params.py`, `periods.py` — reuse for ai_access
- `dashboard/providers/workforce.py`, `payroll.py` — add `ai_*` attrs
- `dashboard/manifest/catalog.py` — dataset/export discovery

ERP: `analytics/core/*`, `analytics/{finance,inventory,procurement}/`

# Tests

None added or run yet.
- AI: `PROJECT_ENVIRONMENT=test DJANGO_SETTINGS_MODULE=nexora_ai.settings.test python manage.py test tests` must stay green.
- HRM/ERP: `settings.true_test`; HRM has ~270 pre-existing failures — diff against a stashed baseline.

# Repository State

- AI repo: branch HEAD 5000efa; 31 uncommitted paths (router, loop, links, providers, runtime, ERP tools, budgeting/, ingestion/, rates/, boq_ingest/, migration 0006, new tests). Must be committed before Phase 1.
- HRM repo: branch farhan_nexora_ai, mid-merge with 4 UU conflicts (see plan.md). Resolve per "production security wins" policy.
- This handoff dir: `docs/claude-tasks/ai-request-understanding/` (untracked).

# Decisions

- Hosted primary model (gpt-5.6-luna, standard/advanced): one structured interpretation call per non-trivial turn. llama3.2:3b (minimal): today's lexical path plus deterministic improvements only; must not regress.
- Governed queries go through HRM/ERP `ai_access/` wrapping existing analytics providers; no generic ORM query compiler until replay shows demand.
- Python computes dates, deltas, rankings; model never does arithmetic or picks scope.
- Evidence is a new table; `ToolResult.evidence` is additive, existing tools untouched.
- FigureCheck ships in shadow mode before enforcing.
- No embeddings for now.

# Constraints

- Routing ≠ authorisation: interpreter hints ∩ `capabilities.allowed`.
- Model never chooses location (RESERVED_ARGUMENTS, executor scope, HRM ScopeFilter).
- Writes only from a click (Confirm.ALWAYS + preview).
- Small talk: no tools, no extra LLM call. Last round toolless. Unknown model → MINIMAL.
- Never edit test_grounding.py / test_routing.py to make new features pass.
- Every new behaviour flagged off/shadow/on.
- Prompt changes measured at 8 samples. No Claude co-author trailer in commits.

# Assumptions

- `/api/dashboard/manifest/` is callable with the caller's token from the AI service.
- Provider `complete()` can be made to return JSON on both ollama and openai_compatible.

# Open Questions

- Which HRM path (notification/email) should "send to my manager" use (Phase 7)?
- Commit message/grouping for the in-flight AI changes — ask user.

# Next Action

Ask the user to confirm committing the 31 uncommitted AI-repo paths and resolving the 4 HRM merge conflicts; then implement Phase 0 `replay_turns` command and run it to produce the baseline CSV.
