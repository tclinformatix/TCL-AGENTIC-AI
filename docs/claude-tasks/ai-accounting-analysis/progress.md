---
task: ai-accounting-analysis
status: IN_PROGRESS
---

# Objective

Let Nexora AI answer accounting questions with a verdict, for example:
- "which supplier has the biggest liability?"
- "total assets, liabilities and equity / income and expense for a year, period or day"
- account, ledger and sub-ledger balances

This needs curated ERP finance datasets plus one new AI tool, `query_ledger`. The full design is in `architecture.md`; the checklist is in `plan.md`.

# Current State

**All three phases are written and unit-tested. Nothing is committed in either repo.**

**Evals, 2026-10-05, `gpt-6-sol`, 1 sample: 37/37 passed** (29 existing cases + 8 new ledger cases). The replies to the ledger cases were read and match the tool's figures.

What is left:
1. **The llama3.2:3b measurement (8 samples).** The harness measures whatever model the running AI server uses, and the dev server is on `gpt-6-sol`. Measuring llama means restarting it with `LLM_PROVIDER`/`LLM_MODEL` changed. Not done.
2. **The end-to-end check** in the frontend chat against the reports hub pages.
3. **Commits.** The AI repo still has the earlier inventory work uncommitted underneath this task's changes (see Repository State).

# Completed

- [x] Exploration, design decisions, plan approval
- [x] Phase 1 (ERP): ledger params in the context, hub refactors, `position_totals`, `LedgerProvider`, `finance.position`, `finance.performance`, wiring, dashboard chart-scope fix, sub-ledger util bug
- [x] Phase 2 (ERP): `split_by_party`, `finance.party_balances`, `finance.account_balance`, wiring, tests
- [x] Phase 3 (AI): `fiscal_selector`, `_erp_refusal`, `query_ledger`, contracts, unit tests, eval cases
- [x] Hub parity on `NEXORA_ERP_TRUE_TEST_PROD` (read-only): balance sheet cards, income statement cards and the AP control account all match the providers to the cent; 4–7 queries per answer, under 0.2s

# Remaining

- [x] Evals once on gpt-6-sol: 37/37
- [ ] Evals on llama3.2:3b, 8 samples. Pass bar: each new case at least 7/8.
- [ ] End-to-end check in the chat against the reports hub
- [ ] Hub comparison on real prod before release
- [ ] Commit (ERP, then AI) when the user asks

# Relevant Files

## ERP (`../TCL ERP API`) — changed in this task

| File | What changed |
|---|---|
| `analytics/finance/ledger.py` (new) | `LedgerProvider` base and the four providers. Read this first. |
| `analytics/core/context.py` | `LEDGER_PARAMS` copied into `extra`; `AS_OF_EXPLICIT` flag; `filters_applied()`. |
| `analytics/finance/receivables.py` | `split_by_party()` is now a module function. |
| `analytics/finance/service.py` | `_type_lines()`; `_balances_by_type` and `_top_accounts` go through `GLQuery.base_lines()`. |
| `analytics/finance/base.py` | Comment fix only (empty scope = mother chart). |
| `analytics/finance/views.py`, `registry.py`, `analytics/urls.py` | Four actions and routes: `position`, `performance`, `party-balances`, `account-balance`. |
| `accounting/reports/balance_sheet/utils.py` | `position_totals()`; the report's cards and derived equity rows read from it. |
| `accounting/reports/base/report_context.py` | Five methods made static. |
| `accounting/reports/income_statement/utils.py` | `movement_values` public, old name kept as an alias. |
| `accounting/subsidiary_ledger_management/utils/subsidiary_report_utils.py` | `get_user_company()[0]`. |
| `tests/analytics/test_finance_ledger.py` (new) | 95 tests. |
| `tests/analytics/test_provider_registry.py`, `test_ai_access.py` | New `EXPECTED` rows and dataset rows. |

## AI (this repo) — changed in this task

| File | What changed |
|---|---|
| `agent/tools/catalog/erp/ledger.py` (new) | `query_ledger`: arguments to ERP parameters, four formatters, the tool spec. |
| `agent/tools/catalog/erp/analytics.py` | `_erp_refusal()` extracted; one sentence added to `query_erp_dataset`'s description. **This file also holds earlier uncommitted inventory work.** |
| `agent/intent/periods.py` | `FISCAL_KINDS`, `fiscal_selector()`. |
| `agent/tools/catalog/__init__.py` | Imports `ledger`. **Also holds earlier uncommitted work.** |
| `tests/agent/test_erp_ledger_tool.py` (new) | 67 tests. |
| `tests/contracts/endpoints.py`, `test_query_params.py` | Ledger parameters on `/api/ai-access/query/`. **Also hold earlier uncommitted work.** |
| `tests/intent/test_periods.py`, `tests/agent/test_own_company_first.py` | Fiscal selector and company scoping tests. |
| `tests/evals/cases.yaml` | Eight cases appended. **Also holds earlier uncommitted work.** |

# The ERP contract `query_ledger` uses

All four are `GET /api/ai-access/query/?dataset=<key>&company=<uuid>` plus:

| Dataset | Parameters | Key fields in `data` |
|---|---|---|
| `finance.position` | `as_of`, `fy`, `coa_entity` | `as_of`, `period_start`, `fiscal_year`, `assets`, `liabilities`, `equity_total`, `equity_posted`, `retained_brought_forward`, `profit_for_period`, `difference`, `balances`, `liabilities_to_assets`, `negative_equity`, `top_assets`, `top_liabilities`, `top_equity`, `chart`, `basis` |
| `finance.performance` | `fy`, `date_from`, `date_to`, `comparative` (`prior_period`/`prior_year`), `coa_entity` | `window{from,to,label}`, `fiscal_year`, `to_date`, `income`, `expenses`, `profit`, `margin`, `loss`, `top_revenue`, `top_expenses`; with `comparative`: `comparison{mode,from,to,label,income,expenses,profit,margin,loss}`, `change{income,expenses,profit → amount,pct,direction}`, `top_changes` |
| `finance.party_balances` | `entity_type` (SUPPLIER default, CUSTOMER, EMPLOYEE, PROJECT), `party`, `as_of`, `fy`, `include_grir`, `coa_entity`, `limit` | `total`, `rows[{label,code,value,share,…}]`, `top`, `party_count`, `concentration_top3_share`, `contrary_rows`, `contrary_total`, `untagged_amount`, `untagged_share`, `meaning`, `basis_kind`, `control_accounts`, `excluded_bill_count`, `excluded_ap_accounts`; with `party`: `party`, `party_balance`, `party_share`, `party_rank`; with `include_grir`: `grir_available`, `grir_total`, per-row `grir`, `grir_only_rows` |
| `finance.account_balance` | `account` (required), `as_of`, `fy`, `date_from`, `date_to`, `coa_entity` | `account{code,name,account_type,is_header,path}`, `matched_by`, `statement`, `window`, `as_of`, `opening`, `debit`, `credit`, `movement`, `closing`, `normal_side`, `contrary`, `children`, `child_count` |

- `fy` is `current`, `previous` or the year the fiscal year ends in (`2026`).
- Refusals are HTTP 200 with `available: false` and `reason`, plus `ambiguous` + `candidates`, or `not_found`, or `needs_company`.
- Bad parameter values are HTTP 400 (`code: BadParameter`); the message lists the valid charts for a bad `coa_entity`.
- Amounts are 2-decimal strings. Shares, margins and percentages are floats or null.

# Tests

| Repo | Command | Result |
|---|---|---|
| ERP | `./.venv/bin/python manage.py test tests.analytics accounting.reports tests.accounting_tests_cases --settings=nexora_erp.settings.true_test --keepdb --noinput` | 754 tests, OK (clean tree before the task: 377 + 280, also OK) |
| AI | `PROJECT_ENVIRONMENT=test DJANGO_SETTINGS_MODULE=nexora_ai.settings.test ./.venv/bin/python manage.py test tests --keepdb --noinput` | 1,666 tests, OK |

Evals: `python manage.py run_evals --samples 8 --hrm-url … --ai-url … --username … --password …`. **Not run.**

**Not covered by a test:** the `excluded_ap_accounts` query against a real vendor bill. A `VendorBill` needs a purchase order, vendor and GRN to exist. The query runs in the tests (its lookups resolve) but only over an empty table.

# Repository State

| Repo | Branch | HEAD | Working tree |
|---|---|---|---|
| ERP | `farhan_refactor_dashboard` | `114b852e` | 13 modified + 2 new files, all from this task, uncommitted |
| HRM | `farhan_nexora_ai` | — | clean; this task changes nothing in HRM |
| AI | `farhan_nexora_ai` | `a599af8` | Earlier inventory work **and** this task's changes, both uncommitted and sharing four files |

The pre-existing AI changes are inventory-tools work:
- modified: `analytics.py`, `catalog/__init__.py`, `_erp_http.py`, `test_query_params.py`, `cases.yaml`, among others;
- new: `erp/inventory.py`, `erp/_warehouse.py`;
- deleted: `docs/claude-tasks/ai-request-understanding/`.

This task was built on top of them. `analytics.py`, `catalog/__init__.py`, `endpoints.py`/`test_query_params.py` and `cases.yaml` contain both sets of changes, so they cannot be committed separately by file — only with `git add -p`, or together.

There are no migrations.

# Decisions

- **Curated tools only.** No text-to-SQL.
- **COA scope** follows the reports hub: mother chart by default, or the entity chart the user names (`coa_entity`).
- **Supplier liability** defaults to the ledger basis: the `grni_ap_account` subtree split by `subsidiary_entity`, with an untagged row. The bill-based datasets `finance.ap_ageing` and `procurement.payables` stay for ageing questions. Every answer states its basis.
- **New ERP providers** go behind the existing `/api/ai-access/query/`.
- **One new AI tool, `query_ledger`,** rather than extending `query_erp_dataset`.
- **Fiscal years are resolved on the ERP side** from `FiscalYear` rows. The AI never computes July–June dates. In `query_ledger`, "this year" means the fiscal year.
- **`FinanceService._balances_by_type` and `_top_accounts` now follow the mother-chart scope.** Dashboard figures change for companies with entity charts; say so in the commit message.
- Decisions made while implementing are listed at the end of `architecture.md`.

# Constraints

- Totals must equal the reports hub (Balance Sheet, Income Statement, Trial Balance).
- Balances count statuses `POSTED` and `REVERSED`.
- Equity includes retained earnings brought forward plus profit for the period. There is no year-end close.
- No per-id `Q()|Q()` chains (they caused a prod OOM). Use a single `__in` filter and GROUP BY in the database.
- The model does no arithmetic. Verdict sentences are composed in Python so ClaimGate can verify them.
- Follow the one-answer-per-reply rule; tables via `display=layout()`.
- Measure any prompt or description wording change: 8 samples on llama3.2:3b.
- No `Co-Authored-By: Claude` trailer in commits.
- Present evidence before committing; commit only when the user asks.

# Assumptions

- **Ambiguous COA scope:** where one account type sits under a parent of a different type, the hub's section maths still gives a balanced sheet. Verify this on a prod copy.
- **`fy=current` follows the hub:** the fiscal year flagged `is_active`, even if today is outside it. If prod's active flag is stale, "this year" answers for the flagged year (the reply prints the window).

# Open Questions

- Commit the AI repo's inventory work and this task together, or split them with `git add -p`?
- `FinanceService._income_expenditure` and `series` still ignore the chart scope. Fix them too?
- `asset_management/utils/asset_utils.py:49` and `asset_field_requirement_utils.py:39` have the same `get_user_company[0]` bug. Out of scope; reported only.
- On true_test, payables are in net debit (−375.8M) and 189 of 210 suppliers have debit balances. The hub shows the same, so the tool is reporting the ledger correctly — but is that the migrated data, or a posting problem worth raising?

# Next Action

1. If the small model matters for release: restart the AI server on llama3.2:3b and run
   `./.venv/bin/python manage.py run_evals --samples 8 --hrm-url http://localhost:8000 --ai-url http://localhost:8100 --username … --password … --turn-timeout 120`
   (ERP is on port 4000). For any new case under 7/8, adjust `query_ledger`'s description or phrases and measure again.
2. Ask the target questions in the frontend chat and compare with the Balance Sheet, Income Statement and account 12102 in the reports hub.
3. Commit when the user asks. The ERP commit message must say the dashboard's position figures now follow the mother chart.
