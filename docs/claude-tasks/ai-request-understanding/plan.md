# Implementation

Full design: `architecture.md`. Every new behaviour goes behind an `off | shadow | on` flag.

## Phase 0 — land and measure
- [x] Architecture/plan complete
- [x] Commit uncommitted AI-repo work (31 paths: router, loop, links, ERP tools, budgeting, ingestion) — `9ce90fe`
- [x] Resolve HRM merge conflicts (UU: authentication/utils/service_auth.py, authentication/views.py, manage_permissions/manage_permissions_viewset.py, manage_permissions/matrix_actions.py) — `359ccbcd`, production security kept, AI additions (access_snapshot, bulk self-check) layered on top
- [x] `replay_turns` command: bucket stored turns (no_ledger / violation / denied / unavailable / invalid_args / wrong_tool / routing_miss / unsupported / small_talk / ok) → CSV. `system_manager/management/commands/replay_turns.py` + `tests/agent/test_replay_turns.py` (10 tests, green). Smoke-tested against `true_test` (empty DB, ran cleanly). **routing_miss vs unsupported is a lexical heuristic** (scores the message against every registered tool) — treat the pair as "offered nothing" until Phase 2's catalogue exists.
- [x] Real baseline CSV: ran against `nexora_ai.settings.dev` (has real conversation history; user confirmed use dev for this repo, true_test for HRM/ERP). 142 turns: ok 56%, no_ledger 14%, wrong_tool 7%, invalid_args 6%, small_talk 4%, violation 3%, unavailable 2%, routing_miss 2%, unsupported 1%. **Kept local only, not committed** -- the CSV's `user_text` column carries real employee names from the dev DB (see `progress.md`). Confirms the architecture's own routing-miss examples (a leave-approval request by name, an email-drafting request both matching no tool). Also surfaced a real gap not in the architecture doc: a bare numeric reply to a create-project card landed `unsupported` twice in one conversation -- `offered_last` continuity (`agent/runtime.py::_offered_last_turn`) did not carry the write tool forward, so the model was re-offered nothing and asked the same question again. Worth checking in Phase 1 wiring.
- [ ] `tests/evals/cases.yaml` + `run_evals --samples 8`; record baseline on gpt-5.6-luna and llama3.2:3b — needs a decision on what HRM/ERP test tenant and hosted API credentials to run live evals against (see Open Questions)

## Phase 1 — interpretation + work state
- [x] `agent/intent/spec.py` RequestSpec + validator (29 tests incl. `test_periods.py`, all green; full suite 965/965)
- [x] `agent/intent/periods.py` deterministic dates (all tiers) — kinds: today/yesterday/this|last_week/this|last_month/this|last_quarter/q1-4/this|last_year; comparisons: previous_period, same_period_last_year (leap-day handled)
- [ ] `agent/intent/interpreter.py` (standard+ only, JSON via provider.complete, fallback to lexical)
- [ ] `agent/intent/policy.py` ambiguity handling (context / assume / ask / must_resolve_before_write)
- [ ] `conversations.WorkState` model + migration 0007; `agent/work/state.py::merge`
- [ ] Wire into loop.py/runtime.py (hints ∩ capabilities.allowed, capped max_tools); flag NEXORA_AI_INTERPRETER
- [ ] prompts.capability_message: data request with no match ≠ chat
- [ ] Tests; shadow → replay → on

## Phase 2 — discovery catalogue
- [ ] `agent/discovery/catalogue.py` (tool / dataset / definition entries)
- [ ] `definitions.py` business glossary
- [ ] `search.py` generalised scorer; `find_capability` meta-tool (standard+); per-step definitions in loop

## Phase 3 — governed dataset queries
- [ ] HRM `ai_access/` datasets + query endpoints over dashboard PROVIDERS; `ai_*` attrs on providers
- [ ] AI `agent/tools/catalog/datasets.py::query_dataset` (Scope.LOCATION)
- [ ] `agent/evidence/compute.py` deltas/ranking
- [ ] Rollout: attendance → workforce/leave → payroll → ERP `ai_access/` (finance/inventory/procurement)

## Phase 4 — evidence store
- [ ] `conversations.Evidence` model; `ToolResult.evidence` (additive); `evidence/reuse.py`

## Phase 5 — verify + render
- [ ] `evidence/completion.py` + loop continuation note
- [ ] FigureCheck in grounding.py (shadow first, flag NEXORA_AI_FIGURE_GATE)
- [ ] `facts` block + "Assumed:" line (frontend, Bootstrap)

## Phase 6 — write adapters
- [ ] ToolSpec op metadata (effects, idempotency_key, reversible, verify); confirmed.py verify-after-timeout

## Phase 7 — reports/delivery
- [ ] `export_report` via manifest Export entries; delivery card once an HRM path exists

## Docs
- [ ] CLAUDE.md §3h Understanding a request, §3i Evidence
