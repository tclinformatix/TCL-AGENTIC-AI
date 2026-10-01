# Tool audit, October 2026

Thirteen limitations were reported against the chat. They came from eight
causes, and each cause could affect tools nobody had reported yet. This is the
record of which tools were checked for each cause, what was fixed, and what is
still open.

## The four checks

| Check | What goes wrong | How it is guarded now |
|---|---|---|
| Filter names | ERP ignores a query param it does not read and returns the whole company. `budget_status` reported 895 budget items for a BOQ line that had one. | ERP rejects unknown filters on service calls (`system_manager/utils/query_filters.py`). `tests/contracts/` pins each tool's params against the view source. |
| Pagination | ERP clamps `page_size` to 100, so a total computed from one page is wrong past 100 rows. | `fetch_all` in `agent/tools/catalog/_erp_http.py` follows pages and reports `truncated`. |
| Self vs on behalf | A tool that only answers for the caller leaves HR without a way to ask about someone else. | `employee_leave_balance`, `apply_leave_for_employee` by name; HRM checks scope on the target employee. |
| Error text | A 400 reached the user as "That could not be completed (400)". | `flatten_errors` in `service_gateway/client.py`; the executor passes the backend's reason to the model. |

## Status by area

| Area | Filter names | Pagination | On behalf | Notes |
|---|---|---|---|---|
| BOQ (`erp/boq.py`) | Pinned | `fetch_all` | n/a | Project BOQ list still reads one page of 50. |
| Budgets (`erp/budgets.py`, `budget_build.py`, `budget_items.py`) | Pinned | Paged | n/a | Reads ERP's grouped line shape; earlier tests mocked a flat list. |
| Catalogue (`erp/catalogue.py`) | Pinned | Search only | n/a | ERP has no duplicate-name check; the card warns. |
| Projects (`erp/projects.py`) | `project`, not `project_code` | One page of 50 | n/a | **Open:** a company with more than 50 projects is cut short without saying so. |
| ERP datasets (`erp/analytics.py`) | n/a | Server-side aggregates | n/a | Now registered with `service='erp'`. |
| Leave, self (`leave_self.py`) | HRM v2 | Small lists | Self only, by design | Self-cancel is blocked in HRM on purpose; the tool explains instead of offering a card. |
| Leave, HR (`leave_hr.py`) | HRM v2 | **Open:** balance list reads 100 rows | Yes | |
| Locations (`locations.py`) | n/a | Paged for superusers | n/a | |
| Attendance, payroll, approvals | Not yet pinned | Not checked | **Open:** self only | No contract test covers these yet. |
| Requisition, procurement, accounting | Not yet pinned | **Open:** these return `pagination.total_count`, which `fetch_all` does not read | n/a | |

## Open items

1. Move `erp/projects.py`, the project BOQ list and the HR balance list onto `fetch_all`.
2. Teach `fetch_all` the `pagination.total_count` shape before any requisition, procurement or accounting list tool is added.
3. Add contract entries for attendance, payroll and approvals.
4. `WorkState` is written each turn and read only as an interpreter note.
5. Apply ERP's unknown-filter check to list views beyond the five the chat calls today.

## Adding a list tool

- Read with `fetch_all`, and say "showing N of M" from the real count.
- Return `display=layout(...)` so the rows render as a table under the reply. The reply and the table are one answer; nothing is shown twice.
- Add the tool's query params to `tests/contracts/endpoints.py`.
- Text the user will read goes in the result text; instructions to the model go in `note=`.

## What it was asked and could not do (sweep of 1 October 2026)

116 questions were put to the assistant on gpt-6-sol, signed in as a managing
director with every permission, across procurement, requisition, inventory,
finance, projects, attendance, leave, payroll, employees, approvals and
reports. Where it had no tool it said so and pointed at the screen; it did not
invent an answer. These are the tools it would need.

| Area | Asked for | Today |
|---|---|---|
| Procurement | List or open purchase orders; status of one PO; POs awaiting approval, by number | Counts only, from the analytics datasets |
| Procurement | Create a purchase order | No tool |
| Procurement | Vendor directory; spend by vendor | Payables per supplier only, which is not a vendor list |
| Procurement | List goods receipts (GRNs) | Counts only |
| Requisition | My requisitions; one requisition's status; pending approvals by requisition | Counts only |
| Requisition | Create or approve a requisition | No tool |
| Requisition | Requisition value by project; the daily top sheet and its summaries | No tool |
| Inventory | Stock of one item; stock in one warehouse | Company totals only |
| Inventory | List warehouses; item categories | No tool (locations are not warehouses) |
| Inventory | Stock transfer; material issue | No tool |
| Finance | Trial balance; an account's ledger; list or create vouchers | No tool |
| Finance | Receivables | Dataset exists; this company's receivables account is not configured |
| Projects | Change or delete a BOQ line; change or delete a budget item | Add only |
| Projects | Which BOQ lines have no budget; export a BOQ | No tool |
| Attendance | Another employee's attendance; names of who is absent or late | Counts per location only |
| Attendance | Mark attendance; regularisation; overtime; shift; holidays | No tool |
| Payroll | Another employee's salary; salary structure; loans and advances; a past payslip; tax for the year | Own latest payslip and company totals only |
| Employees | Find an employee; profile; line manager; department list; probation; birthdays; add an employee | Headcount figures only |
| Approvals | Anything other than leave; what I approved in the past | Leave queue only |
| Reports | Leave report; BOQ export | Attendance and payroll reports only |
| General | Open a page on request; reminders; policy documents | Links are offered beside answers; no navigation or reminder tool |

Payroll figures are printed with thousands separators (`879,054.00`), the
same as the ERP figures. `payroll_periods` takes a named period ("this
quarter", "this year") and lists only the pay periods inside it; with none
named it lists the trailing twelve.
