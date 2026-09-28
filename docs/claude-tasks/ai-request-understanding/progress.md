---
task: ai-request-understanding
status: IN_PROGRESS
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
- [x] Committed the 31 pending AI-repo paths (`9ce90fe`); full suite green (926 tests) beforehand
- [x] Resolved the 4 HRM merge conflicts, kept production security, layered AI additions on top (`359ccbcd`); security/service-auth tests green (135/136, the 1 failure is pre-existing and unrelated — a stale mock patch path from `PrivateUserData` moving into a submodule)
- [x] `replay_turns` management command + tests (10 new, all green; full AI suite 936/936 green)
- [x] `agent/intent/spec.py` (RequestSpec, never raises, drops bad enum/shape) + `agent/intent/periods.py` (deterministic period math, all tiers) — 29 new tests, full suite 965/965 green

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

- AI repo: branch farhan_nexora_ai, HEAD `9ce90fe` (was 5000efa) + the `replay_turns` commit on top. Clean working tree modulo new Phase 0/1 work in progress.
- HRM repo: branch farhan_nexora_ai, merge completed at `359ccbcd`. No more UU conflicts.
- This handoff dir: `docs/claude-tasks/ai-request-understanding/` (now tracked, committed in `9ce90fe`).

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
- What database has real conversation history to run `replay_turns` against for an actual baseline (dev is unmigrated, true_test is empty)?
- What hosted API credentials / HRM-ERP test tenant should `run_evals` exercise for the 8-sample baseline?

# Next Action

`spec.py` and `periods.py` are not wired into anything yet -- the next piece is `agent/intent/interpreter.py` (the standard/advanced-tier `provider.complete()` call that produces the dict `RequestSpec.from_dict` consumes) and `agent/intent/policy.py` (the ambiguity table). After those, wiring into `loop.py`/`runtime.py` behind `NEXORA_AI_INTERPRETER` is the point where this starts changing real behaviour, so it needs the flag to land in shadow mode first per the non-regression contract.

Phase 0's remaining item (`tests/evals/cases.yaml` + `run_evals --samples 8`) still needs the Open Questions above answered before it can produce a meaningful baseline.
