# Nexora AI: understand the outcome, do the minimum work, check the result

## Context

Nexora AI misreads requests. The cause is structural, not the model:

- **Routing is lexical, and a miss is read as chat.** `agent/tools/router.py::select` scores triggers and phrases. When nothing matches, the model gets no tools, and `prompts.capability_message` tells it the message "was not a request for system data". Paraphrases ("how many people bunked yesterday") therefore turn into small talk.
- **Follow-ups depend on word counts.** `_ELLIPTICAL = 2` and `_is_an_answer` decide continuity. "Only Dhaka, and compare with July" carries its own words, so it loses the thread. The only conversation state is `Message.grounding` (tools offered and used) plus carried findings as plain text (`context.carried_findings`).
- **Coverage is narrow.** 25 tools, and 23 of them are leave or ERP project/BOQ writes. The only analytics tool is `attendance_today`. Questions like "why did overtime increase" or "compare departments" have nothing to run.
- **Nothing checks that the request was fulfilled.** The loop stops when the model stops calling tools. `ClaimGate` catches invented actions and lookups, but not invented or wrong numbers, and not incomplete answers.

We already have more than the AI uses:

- **HRM `dashboard/`** is a governed dataset layer. `AnalyticsProvider` registry (`dashboard/core/provider.py`), `ScopeFilter` (company and location, fail-closed), `params.py` (strict, 400 on bad input), `periods.py`, `attendance_math.py`, per-provider `requires`, and a freshness envelope (`computed_at`, `filters_applied`, `provider`). Providers: `hr.attendance_summary|series|breakdown`, `hr.workforce_*`, `hr.leave_summary`, `payroll.*`, `me.*`.
- **ERP `analytics/`** mirrors it: `finance.*`, `inventory.*`, `procurement.*`, plus `scope/`.
- **HRM `dashboard/manifest/catalog.py`** lists every widget across HRM and ERP, with `requires` and `Export` entries pointing at `report_engine`. It is filtered per caller at `/api/dashboard/manifest/`.

So we build the loop you described (understand → resolve ambiguity → do the work → verify → respond) on top of these pieces. We do not add a raw query compiler or a second copy of any business logic.

Decided: the design targets a **hosted primary model** (gpt-5.6-luna, standard/advanced tier), which gets one structured interpretation call on each non-trivial turn. **llama3.2:3b (minimal tier) stays on today's path**, plus the deterministic improvements only. It must not regress.

## Invariants that must hold at every step (non-regression contract)

1. Routing is not authorisation. Any capability suggested by the interpreter is intersected with `capabilities.allowed` before it can be offered.
2. The model never picks scope. `RESERVED_ARGUMENTS`, `Scope.LOCATION` replacement in `executor._apply_scope`, and HRM's `ScopeFilter` stay authoritative.
3. Only a click causes a write (`Confirm.ALWAYS`, `confirmed.py`). No change here.
4. Greetings get no tools and no extra model call: `is_small_talk` still short-circuits first.
5. The last round never carries tools. Unknown models still get `MINIMAL`.
6. `tests/agent/test_grounding.py` and `test_routing.py` are never edited to make a new feature pass.
7. Every new behaviour ships behind a flag with `off | shadow | on`. In shadow mode it computes and logs to `Message.grounding` but leaves routing and output unchanged, so replay can compare old and new before we switch.

## Phase 0: Land in-flight work, then measure (no behaviour change)

- Precondition: commit the ~1,190 uncommitted lines in the AI repo (router, loop, links, ERP tools, budgeting). Finish the HRM merge (`UU` in `authentication/views.py`, `manage_permissions/*`). Both come before any work below.
- `system_manager/management/commands/replay_turns.py`: read `Message` rows (user text, `grounding.tools_offered`, `calls`, statuses, violations) and sort each turn into one bucket: **routing miss** (nothing offered, not small talk), wrong tool, invalid args, unavailable, denied, narration violation, and unsupported (no capability exists). Output a CSV. This is your baseline and the diagnosis you asked for.
- Evaluation harness: `tests/evals/cases.yaml` plus `manage.py run_evals --model X --samples 8`. It hits the network, so it is outside the unit suite, following the memory rule that prompt changes must be measured at 8 samples.
  - Seed cases: your six-row table, paraphrases, follow-ups ("only Dhaka", "and last month?"), ambiguous names, permission boundaries, HRM down, partial data, and unsupported asks.
  - Score each case on: offered set contains the right capability, arguments, completion, and honesty.

## Phase 1: Interpretation and explicit work state

New package **`agent/intent/`**:

- `spec.py`: a `RequestSpec` dataclass with a Python validator (unknown keys dropped, enums enforced). Fields:
  - `outcome` (one sentence)
  - `mode` ∈ {converse, explain, retrieve, investigate, produce, change, coordinate}
  - `actions` [query, compare, rank, explain, report, deliver, create, update]
  - `subject`, `entities` [{kind, text}]
  - `period` {kind, from, to, compare_to}
  - `group_by`, `filters`
  - `stated` vs `inferred` (key lists)
  - `unresolved` [{field, consequence ∈ context | assume | ask | must_resolve_before_write}]
  - `continues_work` (bool)
  - `capability_hints` (names from the catalogue index)
- `periods.py`: deterministic date resolution ("yesterday", "last month", "Q2", "same period last year") in the user's local date. The model names the period and Python computes the dates, the same rule as "Python decides". It is used at every tier, including minimal.
- `interpreter.py`: one `provider.complete()` call with JSON-only output on standard and advanced tiers.
  - Input: the compact catalogue index from Phase 2 (names and one-line summaries of *permitted* entries only), the current `WorkState`, the last few turns, and the identity block.
  - Parsing reuses the tolerant JSON handling in `agent/ingestion/extractor.py`.
  - Skipped for: small talk, a message that answers an open card or pending question (matched deterministically), and the minimal tier.
  - Any failure falls back to today's lexical path. A parse error must never reach the user.
- `policy.py`: how uncertainty is handled, decided in Python from `unresolved × (mode, mutating?)`:
  - Resolved by context → use the context.
  - `assume` on a read → proceed, and add the assumption to the scope note so the reply states it ("Assumed: August 2026, your 2 locations").
  - `ask` → one focused question. On standard and advanced this is the existing FORM card; on minimal it is prose.
  - `must_resolve_before_write` → never preview a write until it is resolved.

New package **`agent/work/`**, plus a model:

- `conversations.WorkState`: one row per conversation, a JSON document, migration `0007`. It holds:
  - the active outcome
  - resolved entities (ids that HRM or ERP returned)
  - filters (period, department, location *names*; the executor still applies scope)
  - `pending_question`
  - completed steps
  - evidence ids
- `work/state.py::merge(state, spec, ledger)` is pure Python and runs after each turn. With `continues_work=true` it applies a *delta*, so "Only Dhaka" updates the location filter and nobody guesses what the last answer meant. A new subject resets the state.

Wiring in `agent/loop.py::run`:

1. Load `WorkState`.
2. Interpret (flag `NEXORA_AI_INTERPRETER`).
3. Offered set = `router.select(...)` ∪ `capability_hints` ∩ allowed, capped at `max_tools`.
4. Add a short system block with the interpreted outcome, the stated assumptions, and the active filters.
5. Run as today.
6. Save `WorkState` in `runtime._complete`.

The existing `recent_names` and `offered_last` stay as the minimal-tier and fallback path.

Change to `prompts.capability_message`: when the interpreter says `mode ∈ {retrieve, investigate, …}` but nothing matched, the model must not say "not a request for data". It must say which data it cannot reach and what it can do instead.

## Phase 2: Capability and business-definition catalogue

New package **`agent/discovery/`**:

- `catalogue.py`: a single `Entry` type with `kind` ∈ {tool, dataset, definition}. Fields: name, summary, synonyms, entities, metrics, params schema, `requires`, service, mutating.
  - **Tools**: adapted from existing `ToolSpec` (no change to the 25 tools).
  - **Datasets**: read from HRM `/api/dashboard/manifest/` with the caller's token (already filtered by permission), cached per caller as the manifest ETag rule requires. Each entry gets its AI-facing params and metrics from Phase 3's `ai_access/datasets/`.
  - **Definitions**: a curated glossary in `definitions.py` (attendance rate → `attendance_math.rate`, overtime as a subset of work hours, never added to them, net salary, active employee, outstanding payable, and so on). "What does overtime mean?" is answered from the company's definition rather than the model's.
- `search.py`: the existing `router.score` generalised over entries and synonyms. The router keeps working exactly as before for tools. A discovery miss returns "no capability found" (logged as `unsupported`) and never "chat".
- Meta-tool `find_capability(query)` on standard and advanced tiers only. It lets the model discover mid-turn, and the loop adds any permitted matches to the next round's definitions. `loop.py` rebuilds `definitions` per step, which is a small change.
- Embedding or semantic search is deliberately left out for now. Add it only if replay shows lexical plus interpreter discovery still missing.

## Phase 3: Governed dataset queries (attendance first)

The owning service validates and runs every query. The AI never reads a database.

**HRM, new app `ai_access/`:**

- `GET /api/ai-access/datasets/` is built from `dashboard.core.provider.PROVIDERS` and filtered by `is_permitted()`. Each provider class gains declarative `ai_summary`, `ai_params` (e.g. `by` choices, period types), `ai_metrics` (name, unit, definition key). The declaration lives next to the calculation, following the "one declaration read by both" rule in `provider.py`.
- `POST /api/ai-access/query/`: the QuerySpec is `{dataset, date_from, date_to | period_type, by, location_id?, compare_previous?, limit}`.
  - It is validated against the provider's `ai_params`, and bad input raises `BadParameter` (400).
  - It builds an `AnalyticsContext` for the caller (scope still comes from `ScopeFilter`), then runs `provider.run()`. With comparison on, it runs a second time over `periods.previous_range`.
  - It returns the envelope plus `coverage` (complete, partial or truncated, with a reason).
  - The permission is the provider's own `requires`, re-checked here.
- ERP gets the same `ai_access/` app over `analytics/*` providers (`finance.*`, `inventory.*`, `procurement.*`), in a later sub-step.
- We do **not** start with a general dimension/metric → ORM compiler. Add one per domain only when Phase 0 replay shows real demand the providers cannot answer.

**AI side**, `agent/tools/catalog/datasets.py`, one read tool:

- `query_dataset(dataset, period, group_by, compare)`. `Scope.LOCATION`, so the executor supplies locations.
- It formats and totals in Python, as §3c requires.
- It returns `ToolResult` plus evidence (Phase 4).

**`agent/evidence/compute.py`:** deterministic deltas, percent change, ranking, and "worst decline". Their outputs are *derived evidence* that link back to their inputs, so the model never does arithmetic.

**Rollout order:** attendance (summary, series, breakdown) → workforce and leave summary → payroll (the `payroll.*` providers already have their own permission set) → ERP finance, inventory and procurement.

## Phase 4: Evidence store

New package **`agent/evidence/`** and model **`conversations.Evidence`** (FK conversation and message, cascade delete, so existing retention already covers it). Fields:

- `id`
- source (service, provider or tool, and the params sent)
- scope (company, locations, `filters_applied`)
- period from and to
- `retrieved_at` / `computed_at`
- `metric_version`
- `values` (structured, with units)
- coverage
- `derived_from`

`ToolResult` gains an optional `evidence=()` field. It is additive: the 25 existing tools are untouched and keep `text` and findings.

Reuse rule (`evidence/reuse.py`): earlier evidence can answer a new request only if scope and period match exactly and it is inside the provider's `ttl_seconds`. Otherwise the tool runs again. Carried findings stay as prose context for the model, but they are not evidence.

## Phase 5: Verify the outcome, then render from evidence

- `evidence/completion.py`: `RequestSpec.actions` → required artifacts. For example:
  - `compare` needs two periods or groups plus a derived delta.
  - `rank`/"highlight worst" needs a derived ranking.
  - `report` needs an export reference.
  - `deliver` needs a delivery receipt.

  After a tool round, if something is missing and steps remain, the loop adds one system note ("Still missing: comparison with the previous period") and continues within `max_steps`. When steps run out, the reply states what is incomplete, and the check certifies it as `partial`.
- **Number check** in `grounding.py`: a `FigureCheck` beside `ClaimGate`. Numbers in sentences that state data must match an evidence value (normalised, with rounding tolerance), the user's own text, or a resolved date. It ships in **shadow** first (flag `NEXORA_AI_FIGURE_GATE`) and logs to `Message.grounding`. It moves to enforce only after replay shows an acceptable false-positive rate. Existing grounding tests stay green unchanged.
- **Rendering:** critical figures reach the user from evidence as a `facts` block in `Message.blocks`, next to the existing findings panel. The model writes the explanation around them.
- **Causal claims:** a prompt rule says "why" answers must name the data compared and mark explanations as likely or possible. The completion check only verifies that the comparison ran.

## Phase 6: Operations (writes) through reviewed adapters

- `ToolSpec` gains optional `effects`, `idempotency_key(arguments)`, `reversible`, and `verify(arguments, context)`.
- `confirmed.py`: after a timeout or 5xx on a write, call `verify` before reporting either outcome. This applies the existing rule that `ServiceClient` never retries a POST.
- New write adapters are chosen from the replay's `unsupported` bucket, one at a time. Each goes through the existing preview/card path, with `requires` copied from HRM's decorators.

## Phase 7: Reports and delivery (`agent/reporting/`)

- `export_report` tool: uses the manifest's `Export` entries (existing `report_engine` paths with their own `<domain>-reports:export` permission) and returns a link reference built in `links.py`. It does not generate any files itself.
- "Send it to my manager": resolve the recipient from the profile, then a write card (Phase 6) that calls an existing HRM notification or email path. It is only offered once that path exists and has been reviewed.

## Frontend (Nexora Frontend, small)

- Render the `facts` block and an "Assumed: …" line under the reply. Both are server-computed text, never markup, and use Bootstrap classes only.
- No change to the card or navigation flows.

## Critical files

- **AI, modified:** `agent/loop.py`, `agent/runtime.py`, `agent/prompts.py`, `agent/tools/router.py` (generalise `score` only), `agent/tools/results.py` (`evidence` field), `agent/tools/registry.py` (optional op metadata), `agent/tools/confirmed.py` (verify), `agent/grounding.py` (FigureCheck), `conversations/models.py` (+ WorkState, Evidence), `nexora_ai/settings/base.py` (flags), `CLAUDE.md` (new §3h "Understanding a request", §3i "Evidence").
- **AI, new:** `agent/intent/`, `agent/work/`, `agent/discovery/`, `agent/evidence/`, `agent/reporting/`, `agent/tools/catalog/datasets.py`, `system_manager/management/commands/{replay_turns,run_evals}.py`, `tests/evals/`.
- **HRM:** new `ai_access/`, plus `ai_*` attributes on the providers in `dashboard/providers/*.py`.
- **ERP:** new `ai_access/` over `analytics/*`.

## Verification

- **AI unit suite, every phase:** `PROJECT_ENVIRONMENT=test DJANGO_SETTINGS_MODULE=nexora_ai.settings.test python manage.py test tests`. It must stay fully green. New tests cover:
  - the RequestSpec validator
  - period resolution
  - the WorkState merge ("only Dhaka")
  - the interpreter hint ∩ allowed (a denied hint is never offered)
  - fallback when interpretation fails
  - the policy table
  - evidence reuse and freshness
  - the completion check
  - FigureCheck shadow
- **HRM and ERP:** `ai_access` tests on `settings.true_test`. Cover a dataset list filtered by permission, bad params → 400, location scope that cannot be widened, and comparison ranges. Diff against the stashed failure baseline (HRM has ~270 pre-existing failures) using module labels.
- **Replay:** run `replay_turns` before and after each flag moves from shadow to on. The routing-miss and unsupported buckets must shrink, and the violation count must not grow.
- **Evals:** `run_evals --samples 8` on gpt-5.6-luna and on llama3.2:3b. Hosted must improve on completion and correct capability. The 3B model must be no worse than baseline.
- **Live:** uvicorn + Celery + frontend. Run the six example requests and the follow-up chain (overtime last month → why → only Dhaka → prepare the report) in the panel. Check the offered tools, the assumptions shown, the facts panel, and the `Message.grounding` records.
