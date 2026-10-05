# Plan: Nexora AI answers accounting questions with a verdict

## Context

**The gap.** Today the assistant can only reach finance data through `query_erp_dataset`, and only as dashboard summaries:
- It sends no dates.
- It has no balance-sheet totals (assets, liabilities, equity).
- It cannot give income or expense for an arbitrary period or day.
- It cannot give an account or ledger balance.
- Its supplier liability is bill-based, so it does not tie to the ledger.

**What the user wants.** Questions answered with a verdict, for example:
- "which supplier has the biggest liability?"
- "total assets/liabilities/equity this year, for a period, or on a day"
- account, ledger and sub-ledger balances

**Decisions already made by the user:**
- **Curated tools.** The assistant uses curated, permission-checked tools. It never writes SQL against the database.
- **Chart of accounts.** Figures use the reports-hub rule: the mother chart by default, or an entity chart if the user names one.
- **Supplier liability.** The default basis is the ledger: the AP control account split by supplier, with an untagged row so it ties to the control account. The existing bill-based datasets stay for ageing and overdue questions. Every answer states which basis it used.

**Design rule: answers must match the reports hub.** Every figure is computed with the same functions the reports hub uses, so the assistant's numbers equal the Balance Sheet, Income Statement and Trial Balance pages:
- `GLQuery`, `AccountTree`, `account_figures`, `section_total`, `equity_completion_amounts`
- statuses POSTED and REVERSED

**Who computes what:**
- ERP ranks, totals and works out percentages.
- The AI tool formats a verdict sentence in Python, so the ClaimGate grounding check can verify it.
- The model does no arithmetic.

---

## Phase 1: ERP base and statement totals (TCL ERP API)

### 1. Pass ledger parameters through to providers
- **Problem:** `analytics/core/context.py::ERPAnalyticsContext.build` does not pass these parameters on.
- **Change:** copy the raw strings for `LEDGER_PARAMS = ('fy','coa_entity','account','party','entity_type','comparative','include_grir')` into the existing `extra` dict, and add them to `filters_applied()`.
- `date_from`, `date_to` and `as_of` are already parsed by the context.

### 2. New file `analytics/finance/ledger.py` with a shared `LedgerProvider(FinanceProvider)` base
- Permission and caching:
  - `requires=(('accounting-reports','view'),)`
  - `cache_domains=(DOMAIN_LEDGER, DOMAIN_CONFIG)`
  - `cache_extra()` returns every parameter, normalised, so different questions never share a cache entry.
- `param()` reads values through `param_utils`. Bad values raise a 400 `BadParameter`.
- `coa_scope()`:
  - empty or `mother` gives the mother chart (`coa_scope_q({})`);
  - a `type|id|ref` token is resolved with `AccountingReportContext.resolve_coa_scope`;
  - free text is matched case-insensitively against `available_coa_scopes(company)`;
  - an ambiguous or unknown name gives a 400 that lists the chart names.
- `window()` follows the hub's order of precedence:
  1. `fy=current|previous|<end-year>`, looked up in the `FiscalYear` rows. If no fiscal year matches, return `available=False`. Never guess July–June.
  2. `date_from` and `date_to`.
  3. The current fiscal year.
- `as_of()` uses an explicit `as_of`, otherwise `min(window end, today)`.
- `fy_label()` returns a label such as "FY2026 (1 Jul 2025 – 30 Jun 2026)".
- `comparative` is `prior_period` or `prior_year`, using the same arithmetic as `AccountingReportContext.comparative_range`.

### 3. Small refactors so the provider and the hub share one code path
- **`accounting/reports/base/report_context.py`:** make `profit_loss_account_ids`, `resolve_coa_scope` and `available_coa_scopes` `@staticmethod`s. They don't use `self`.
- **`accounting/reports/balance_sheet/utils.py`:**
  - Extract `position_totals(tree, gl, ctx, company, scope, date_from, as_of)`. It returns the assets, liabilities, equity, retained earnings brought forward, and profit for the period.
  - `BalanceSheetReport` reads its KPI cards from this function, so there is one code path.
- **`accounting/reports/income_statement/utils.py`:** make `_movement_values` public as `movement_values` and keep an alias under the old name.

### 4. Provider `finance.position`
- **Answers:** assets, liabilities and equity at a date.
- **Parameters:** `as_of`, `fy`, `coa_entity`.
- **Returns:** `assets`, `liabilities`, `equity_total`, `retained_brought_forward`, `profit_for_period`, `difference`, `balances`, `liabilities_to_assets`, `negative_equity`, and `top_assets/top_liabilities/top_equity[5]` (each with code, name, value and share), plus `basis`.

### 5. Provider `finance.performance`
- **Answers:** income, expense, profit and margin for a window. A single day is `date_from == date_to`.
- **Optional comparison:** `comparative` adds `comparison`, the deltas, and `top_changes[5]`.
- **Also returns:** `top_revenue/top_expenses[5]`.

### 6. Make each provider reachable
- Add an action on `analytics/finance/views.py` with `@require_hrm_permission('accounting-reports','view')`.
- Add the URL in `analytics/urls.py`.
- Add an `EXPECTED` row in `tests/analytics/test_provider_registry.py`.
- Declare `ai_summary`, `ai_params` and `ai_metrics` on the provider.
- Register it in `analytics/finance/registry.py`.

### 7. Fix: dashboard totals ignore the chart-of-accounts scope (decision 2)
- **Problem:** `FinanceService._balances_by_type` and `_top_accounts` in `analytics/finance/service.py` query `JournalLine` with no chart scope and count POSTED lines only.
- **Change:** rebuild both on `self._gl(company).base_lines()`.
- **Also fix:** the comments at `analytics/finance/base.py:96-100` and `service.py:156-161`. An empty scope means the **mother COA**, not the whole chart.
- **Side effect:** this changes dashboard figures for companies that post to entity charts. The commit message must say so.

### 8. Fix: sub-ledger report utility indexes a method it never calls
- **Location:** `accounting/subsidiary_ledger_management/utils/subsidiary_report_utils.py:37`.
- **Change:** `get_user_company[0]` becomes `get_user_company()[0]`.
- The same bug exists in two `asset_management` utils. Report them; they are not part of this change.

## Phase 2: ERP ledger and party balances

### 9. Provider `finance.party_balances` (answers "which supplier do we owe the most")
- **Parameters:**
  - `entity_type`: SUPPLIER by default; also CUSTOMER, EMPLOYEE or PROJECT;
  - `party`: a name or code;
  - `as_of`, `include_grir`, `coa_entity`, `limit` (via `ai_list_field='rows'`).
- **Which accounts are split by party:**
  - SUPPLIER uses the `ProcurementAccountingConfig.grni_ap_account` subtree. This is the real AP account.
  - CUSTOMER uses `TreasuryAccountingConfig.default_ar_control`.
  - Other entity types use the balance-sheet lines tagged with that type (`basis_kind='tagged_lines'`), with no untagged row.
- **Shared engine:**
  - Move `ArByPartyProvider._by_party` (`analytics/finance/receivables.py`) into a module function, `split_by_party(gl, account_ids, as_of)`.
  - `ArByParty` calls the new function. Its existing tests must still pass unchanged.
- **Ranking:**
  - Rows are sorted by value descending, with the label as a tie-break, so the order is always the same.
  - Each row has a `share` of the total.
  - `top` is the largest party, ignoring the untagged row.
  - `concentration_top3_share` is returned.
  - Debit balances (for example advances paid to suppliers) are listed separately in `debit_balance_rows`.
  - `untagged_amount` and `untagged_share` are returned.
- **GR-IR:** `include_grir` adds a separate `grir` figure per party, taken from the `default_ap_account` subtree (goods received, not yet invoiced). The headline total stays AP only.
- **One party:** `party` is matched against `SubsidiaryEntity` by code or `display_name` (case-insensitive). If several match, return `ambiguous` with a list of candidates.
- **Coverage warning:** count vendor bills whose `ap_account` lies outside the AP subtree, and return them as `excluded_ap_accounts` so the answer can warn.

### 10. Provider `finance.account_balance` (one account or ledger head)
- **Parameters:** `account` (a code or a name fragment), plus a window or `as_of`.
- **Finding the account:** matched in memory over the loaded `AccountTree`, in this order:
  1. exact code;
  2. code prefix;
  3. name contains.
  If more than one account matches, return `ambiguous` with up to 8 candidates.
- **Computing the balance:**
  - Read the subtree with `tree.descendants_of()`.
  - Filter with one `account_id__in` list. Never chain `Q()` filters; that pattern caused the prod OOM.
  - Compute opening (before the window), debit, credit and closing.
  - Roll up through the tree, then apply `presentation_amount`.
- **Returns:** the account's details and path, opening, debit, credit, closing, `normal_side`, a `contrary` flag (balance on the wrong side), and `children[8]` for a header account.

## Phase 3: the AI tool (Nexora Agentic AI)

### 11. Fiscal years in `agent/intent/periods.py`
- Add `FISCAL_KINDS={'this_fiscal_year','last_fiscal_year'}` and `fiscal_selector()`.
- `KINDS` itself does not change, so HRM's `query_dataset` is unaffected.

### 12. New tool in `agent/tools/catalog/erp/ledger.py`: `query_ledger`
- Import it in `agent/tools/catalog/__init__.py:51`.
- It is a separate tool rather than more datasets on `query_erp_dataset`:
  - that tool's description is already about 4,000 characters;
  - it sends no dates;
  - its routing phrases would collide with these.

**Arguments:**

| Argument | Values or meaning |
|---|---|
| `view` | `position`, `performance`, `account_balance` or `party_balances` |
| `period` | the `KINDS` values plus the two fiscal kinds |
| `fiscal_year` | an integer: the year the fiscal year ends |
| `date`, `date_from`, `date_to` | ISO dates; invalid values return `invalid()` |
| `account`, `party` | as the user said them |
| `party_type` | `supplier` by default |
| `compare` | `previous_period` or `same_period_last_year` |
| `chart` | an entity chart name |
| `include_grir` | include goods received, not yet invoiced |
| `company` | `COMPANY_ARGUMENT` |

**How arguments become ERP parameters:**
- In this tool, "this year" and "last year" mean **fiscal** years and are sent as `fy=current|previous`. The reply always states the window ERP returned, so the user can see which year it was.
- For `position`, the end of the period becomes `as_of`.
- `compare` maps onto ERP's `comparative` parameter.

**Behaviour copied from `query_erp_dataset`:**
- company resolution through `companies_for`, `resolve_company` and a covering note;
- the `accounting-reports:view` check, both in `requires` and in the handler;
- refusal handling. Extract that block in `agent/tools/catalog/erp/analytics.py` into a shared `_erp_refusal()` that both tools call.

**Ambiguous names:** the tool returns `empty("Which account do you mean: …?")` with the candidates. It never picks one.

**Formatters:** each starts with a verdict line, then shows at most 8 rows, then a basis clause. Money is formatted with `_erp_http.money`. Examples:
- **Position:** "As at …: total assets ৳A, liabilities ৳L, equity ৳E (incl. retained ৳R, profit FY… to date ৳P). Liabilities fund 62% of assets. The balance sheet balances." The formatter also reports when the balance sheet does not balance and when equity is negative.
- **Performance:** "FY2026 to date: income ৳I, expenses ৳X, profit ৳P (margin 14.2%). Profit is up ৳Δ (+12%) on …". It names the largest expense and the biggest movers.
- **Party balances:** "Largest supplier liability: Acme Ltd (৳X), 23% of accounts payable (৳T). Basis: ledger, AP control 2101, as at …". It adds caveats when the untagged amount is larger than the top supplier and when bills post outside the AP subtree, then suggests "For overdue bills, ask for payables ageing."
- **Account balance:** closing, opening and movement figures, the largest children, and a note when the balance sits on the wrong side.

**Table output:** `display=layout(...)`, built from the same row list as the text. This follows the one-answer-per-reply rule.

**Routing:** triggers and phrases for the router: total assets, liabilities, equity, balance sheet, profit and loss, income, expense, account or ledger balance, biggest liability, owe the most, which supplier, subsidiary ledger. Add one sentence to `query_erp_dataset`'s description pointing ledger questions to `query_ledger`.

### 13. Contracts
- In `tests/contracts/endpoints.py`, extend the allowed parameters for `/api/ai-access/query/` with: `date_from`, `date_to`, `as_of`, `fy`, `coa_entity`, `account`, `party`, `entity_type`, `comparative`, `include_grir`.
- Add `query_ledger` calls to `test_query_params.py`.

### 14. Optional
Record evidence the way `datasets.py::_fetch` does, so follow-ups like "and last year?" can reuse the earlier result.

---

## Verification

### ERP
- **How to run:** with `settings.true_test`, compared against the stashed baseline of 86 accounting failures. Nothing new may fail.
- **New tests** in `tests/analytics/test_finance_ledger.py`:
  - Parity:
    - `finance.position` equals the `BalanceSheetReport.build` cards, with and without P&L activity before the fiscal year;
    - `difference==0` on a balanced fixture;
    - profit from `performance` equals the `IncomeStatementReport` bottom line.
  - Chart of accounts: lines on an entity chart are excluded by default and included when `coa_entity` is a token or a name.
  - Fiscal year: `current`, `previous` and `2026` resolve; a company with no fiscal year gets `available=False`.
  - Account balance: exact match wins, an ambiguous name returns candidates, a header rolls up its children, opening is strictly before and closing on or before.
  - Party balances:
    - the total ties to the AP subtree, including the untagged row;
    - `include_grir` works;
    - a missing config gives unavailable;
    - the order is stable;
    - debit balances are excluded from the ranking;
    - the `ArByParty` tests still pass unchanged.
  - Cache: two different accounts never share a cache entry.
  - Dashboard: the `FinanceService` chart-scope fix test passes.
- **Updated tests:** `test_provider_registry.py` and `test_ai_access.py` (new datasets are listed and `limit` truncates).
- **Before release:** a read-only comparison of `position_totals` against the hub on a copy of prod data.

### AI
- **How to run:** `PROJECT_ENVIRONMENT=test DJANGO_SETTINGS_MODULE=nexora_ai.settings.test python manage.py test tests`.
- **New file** `tests/agent/test_erp_ledger_tool.py` covers:
  - the parameters each view sends;
  - the verdict text for every caveat;
  - denied, `needs_company` and ambiguous cases;
  - table rows match the text;
  - the text fits in 1,200 characters (the minimal tier);
  - the router puts `query_ledger` first for the target questions.
- **Updated tests:** the periods tests and `test_own_company_first.py`.

### Evals
- **New cases in `tests/evals/cases.yaml`:**
  - "which supplier has the biggest liability for my company?"
  - total assets, liabilities and equity
  - income and expense this year
  - expenses on a given day
  - the balance of trade payables
  - "how much do we owe <supplier>"
  - profit FY2026 vs last year
  - "payables ageing", which must stay on `query_erp_dataset`
- **Process:**
  1. Run `run_evals --samples 8` on llama3.2:3b as a baseline before the tool exists.
  2. Run it again after each wording change, and once on gpt-6-sol.
- **Pass bar:** each new case scores at least 7/8, and no existing case drops by more than 1/8.

### End to end
- Start ERP, HRM and AI locally.
- In the frontend chat, ask the target questions.
- Cross-check the numbers against the Balance Sheet, Income Statement and AP control account pages in the reports hub for the same date.

## Risks

- **Hub maths when one account type sits under another.** Providers reproduce the hub exactly. If the hub's balance sheet does not balance, the answer surfaces `difference` instead of hiding it.
- **"This year" means different things.** It is the fiscal year here but the calendar year in HRM tools. The reply always prints the window.
- **Dashboard numbers will change** for companies with entity charts, because of fix 7. This goes in the release notes.
- **Load on the prod database.** Each answer costs about one trial balance's worth of queries, served through the provider cache.

---

## Decisions made during implementation (ERP, Phases 1–2)

These are deliberate and differ from, or add to, the plan above.

- **`as_of` explicit vs default.** `ERPAnalyticsContext.as_of` defaults to today, so the field alone cannot tell "as at today" from "no date given". `build()` sets `extra['as_of_explicit']` when the caller sent `as_of`. Ledger providers use it: no explicit date means `min(window end, today)`.
- **Two more `AccountingReportContext` staticmethods:** `current_fiscal_year` and `comparative_range` (as well as the three in section 3), so the providers call the hub's own rule instead of copying it.
- **Fiscal-year windows stop at today.** `fy=current` (and the default current year) returns `start .. min(end, today)` and `to_date: true`. Explicit `date_from`/`date_to` are used as given. Reason: "this year" means the year so far, and a `prior_year` comparison is then like for like (Jan–Jun against Jan–Jun), not part of a year against a whole one.
- **Position with only `as_of`.** Equity is split on the fiscal year that contains the date, not on the current year. With no fiscal year around the date, `period_start` is null: nothing is brought forward and the whole unclosed result is in `profit_for_period`. Totals are unaffected. A position therefore needs no fiscal year unless `fy` is named.
- **`position_totals(..., rolled=None)`** takes an optional pre-built presentation callable so the Balance Sheet does not query twice. `_equity_rows` reads the two derived lines from it.
- **`split_by_party(gl, account_ids, as_of, *, entity_type=None, credit_positive=False)`.** `credit_positive` nets every line as "owed to the party" and is used for `tagged_lines` (employee, project), where an advance (asset) and a payable (liability) would otherwise be added on opposite signs. The sort now breaks ties on the label.
- **`contrary_rows` / `contrary_total` / `contrary_count`** replace the planned `debit_balance_rows`. For customers the wrong-side balance is a credit, so the planned name would be wrong. `meaning` is `owed_to_party` (supplier, employee, project) or `owed_by_party` (customer).
- **Entity charts and control accounts.** The config names one account on the mother chart. When another chart is named, the provider reads that chart's copy through `Account.mother_account`. No copy gives `available: false` with a reason.
- **`rows` is capped at 50** (`PARTY_ROWS`); `party_count` gives the real number. With `party=`, `rows` holds only that party and the payload adds `party`, `party_balance`, `party_share`, `party_rank`.
- **GR-IR:** each row gets a `grir` figure; `grir_total`, `grir_untagged` and `grir_only_rows` (received from, never yet billed) are added. If `default_ap_account` is unset or is the same account as the AP control, `grir_available` is false.
- **`excluded_ap_accounts`** only counts bills whose `ap_account` is in the chart being read.
- **Account matching** order is: exact code, exact name, code prefix, name contains. If every hit sits under one of the hits, that head is the answer (not ambiguous). `matched_by` reports the rule.
- **`finance.account_balance` returns `statement`** (`balance_sheet` or `profit_loss`). For a P&L account the figure to quote is `movement`; `closing` is cumulative since the ledger opened.
- **Refusals** carry flags the AI tool can branch on: `ambiguous` + `candidates`, `not_found`, or just `available: false` + `reason`. A missing `account` and bad `fy` / `comparative` / `entity_type` / `coa_entity` values are 400s.
- **Amounts are 2-decimal strings** like every other analytics dataset. The hub prints 3 decimals, so a figure can differ from the hub in the third decimal only.

### Verified
- GR-IR lines are supplier tagged on both sides (`grn_journal_posting_service.py`, `vendor_bill_journal_service.py`), so the `include_grir` assumption holds.

### Corrections to the plan
- `FinanceService` already counted POSTED **and** REVERSED (`balance_statuses(False)`). Fix 7 only added the chart scope.
- `FinanceService._income_expenditure` and `series` still read `JournalLine` with no chart scope. Not changed (out of scope); the dashboard's performance figures can still include entity charts.

## Decisions made during implementation (AI, Phase 3)

- **`this_year` / `last_year` are fiscal in `query_ledger` only.** `periods.fiscal_selector()` maps them (and the two `FISCAL_KINDS`) to `fy=current|previous`. `periods.KINDS` and `resolve()` are unchanged, so HRM's `query_dataset` still means the calendar year.
- **Argument precedence:** `date`, then `date_from`+`date_to`, then `fiscal_year`, then `period`. Nothing given sends no dates and ERP uses the current fiscal year to date.
- **A calendar period still running stops at today** (`this_month` on 5 Oct is 1–5 Oct), so a comparison is over days that have happened.
- **`position` and `party_balances` are as at one date.** A range becomes its last day. ERP's `finance.party_balances` now also accepts `fy` (as at that year's last day).
- **An ERP 400 becomes `EMPTY` with ERP's message** (for example an unknown chart, with the list of charts) and a note telling the model to ask. Other failures are `UNAVAILABLE`.
- **Routing words.** No bare `income` / `expense` / `expenses` triggers: they pulled "income tax deduction this month" away from payroll. They are matched as phrases (`our expenses`, `income for`, `expenses on`, …).
- **Reply wording found on real data** (true_test: payables −375.8M, 189 of 210 suppliers in debit, liabilities −1.7bn):
  - a share is omitted when ERP gives none, never printed as `()`;
  - a control account in net debit is said in words, with no share of it;
  - negative liabilities are called out instead of "liabilities fund −380% of assets";
  - no margin is quoted on a loss;
  - untagged postings on the wrong side get their own sentence;
  - "which account" lists `code name (under parent)`, not the full path (1,161 → 526 characters).
- **ERP: no share of a netted section.** `_ranked` returns `share: null` for every row when any account in the section is on the wrong side. Otherwise the two largest assets read as 96% and 77% of total assets.

### Not done
- The eval run (needs credentials and a baseline).
- Evidence records for follow-ups such as "and last year?".
- A link from the reply to the reports hub page.
