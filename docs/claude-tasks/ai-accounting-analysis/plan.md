# Implementation

Full design: `architecture.md` (the approved plan).

- [x] Exploration (AI tool architecture, ERP ledger engine)
- [x] Design approved

## Phase 1: ERP base (TCL ERP API)
- [x] `analytics/core/context.py`: copy `LEDGER_PARAMS` into `extra`, and add them to `filters_applied()`
- [x] `report_context.py`: make `profit_loss_account_ids`, `resolve_coa_scope` and `available_coa_scopes` staticmethods
- [x] `balance_sheet/utils.py`: extract `position_totals()`; `BalanceSheetReport` uses it
- [x] `income_statement/utils.py`: make `movement_values` public (keep the old name as an alias)
- [x] New `analytics/finance/ledger.py`: `LedgerProvider` base (`param`, `coa_scope`, `window`/`fy`, `as_of`, `fy_label`, comparative, `cache_extra`)
- [x] `finance.position` provider
- [x] `finance.performance` provider
- [x] Wire both: register in the registry, add a views action, a URL and an `EXPECTED` row, and declare the `ai_*` metadata
- [x] `FinanceService._balances_by_type` and `_top_accounts`: switch to `gl.base_lines()` (COA scope and REVERSED); fix the comments in base.py and service.py
- [x] `subsidiary_report_utils.py:37`: change `get_user_company[0]` to `get_user_company()[0]`
- [x] Tests in `tests/analytics/test_finance_ledger.py`: parity with the hub, COA, FY, cache (50 tests)
- [x] `tests.analytics` + `accounting.reports` (427) and `tests.accounting_tests_cases` (280) green before and after

## Phase 2: ERP ledger
- [x] Lift `split_by_party()` out of `ArByPartyProvider`; `ArByParty` tests must still pass unchanged
- [x] `finance.party_balances`: AP control `grni_ap_account`, GR-IR, untagged, debit rows, party match, `excluded_ap_accounts`
- [x] `finance.account_balance`: code/name match, `ambiguous`, subtree rollup
- [x] Wire both and add tests
- [x] Run the accounting tests: `tests.analytics` + `accounting.reports` + `tests.accounting_tests_cases` = 752 tests, all green (the old 86-failure baseline no longer applies; the clean tree was green too)

## Phase 3: AI tool (Nexora Agentic AI)
- [x] `agent/intent/periods.py`: `FISCAL_KINDS` and `fiscal_selector()`
- [x] Extract `_erp_refusal()` in `erp/analytics.py`
- [x] New `agent/tools/catalog/erp/ledger.py`: `query_ledger` (args, param mapping, formatters, `layout`, triggers/phrases); imported in `catalog/__init__.py`
- [x] One sentence in `query_erp_dataset`'s description pointing ledger questions to `query_ledger`
- [x] Contracts: `tests/contracts/endpoints.py` and `test_query_params.py`
- [x] `tests/agent/test_erp_ledger_tool.py` (67 tests), plus additions to the periods tests and own-company tests
- [x] Replies checked against real true_test payloads; wording hardened for net-debit payables, negative liabilities and losses
- [x] Eval cases added to `cases.yaml` (8)
- [ ] **Run the evals** — needs a login: `run_evals --samples 8` on llama3.2:3b, then once on gpt-6-sol. No baseline was taken before the tool existed.
- [ ] Optional: evidence records for follow-up questions (not done)

## Verify
- [ ] End to end: ask the target questions in the frontend chat and compare with the Balance Sheet, Income Statement and AP pages for the same date
- [x] Read-only comparison against the hub on `NEXORA_ERP_TRUE_TEST_PROD` (Tanvir Constructions, 38,893 lines): position, performance and the AP control account all match to the cent
- [ ] The same comparison on real prod, before release
