"""What each backend list endpoint actually reads from its query string.

This file is the contract. It exists because of one wrong answer: the budget
tool sent ``boq_header_code`` to an endpoint that reads
``boq_budgeting_header_code``; ERP ignores a filter it does not recognise, so
the whole company came back with a 200 and a user was told a BOQ line had 895
budget items. Every tool test at the time mocked ``get`` and none of them could
have noticed.

Each entry is transcribed from the backend source named in ``source`` -- the
view or util where ``query_params.get('<name>')`` appears. Two tests hold it:

* ``test_tools_send_only_what_is_read`` drives the tools and fails if any call
  carries a parameter that is not listed here for its endpoint;
* ``test_the_backend_still_reads_these`` re-reads the backend source, when the
  sibling repository is checked out beside this one, and fails if a listed
  parameter is no longer read there.

Adding a tool that calls a new list endpoint means adding it here, from the
backend's source, not from the tool.
"""

#: Read by every paginated list (the paginator), so always acceptable.
PAGINATION = frozenset({'page', 'page_size'})

ERP = 'TCL ERP API'
HRM = 'TCL HRM API'

_PM = 'project_management'
_BOQ = f'{_PM}/boq_management'
_BUD = f'{_PM}/budgeting_and_estimation'
_INV = 'inventory_management/manage_inventory'
_STOCK = 'inventory_management/stock_management'
_TRANSFER = 'inventory_management/stock_transfer'
_ISSUE = 'inventory_management/material_issue'
_LEAVE = 'service_leave_management'
_BUILDER = 'system_manager/utils/metadata_builder.py'

ENDPOINTS = {
    # ── ERP: projects ─────────────────────────────────────────────────────
    '/api/project-management/projects/fetch-projects/': {
        'repo': ERP,
        'source': [f'{_PM}/project/views.py', f'{_PM}/project/utils.py'],
        'params': {'company_id', 'project_type', 'location', 'manager', 'search'},
    },
    '/api/project-management/project-works/fetch-project-works/': {
        'repo': ERP,
        'source': [f'{_PM}/project_work/views.py', f'{_PM}/project_work/utils.py'],
        'params': {'company_id', 'project', 'status', 'parent_work', 'search'},
        # `project_code` is accepted as an alias through `first_param`.
        'aliases': {'project_code'},
    },
    '/api/project-management/project-management-utils/project/utils/': {
        'repo': ERP,
        'source': [f'{_PM}/project/utils.py', _BUILDER],
        'params': {'company_id', 'project_types', 'location', 'project_work',
                   'project_code'},
        # One page key per list: `<key>_page`, built in `add_queryset`.
        'dynamic': {'project_works_page', 'project_types_page', 'location_page'},
    },
    # ── ERP: BOQ ──────────────────────────────────────────────────────────
    '/api/project-management/boq-management/boq-header/fetch-boq-header/': {
        'repo': ERP,
        'source': [f'{_BOQ}/boq_header/views.py', f'{_BOQ}/boq_header/utils.py'],
        'params': {'company_id', 'project_code', 'project_work_id', 'status', 'search'},
    },
    '/api/project-management/boq-management/boq-header-line-items/fetch-boq-header-line-items/': {
        'repo': ERP,
        'source': [f'{_BOQ}/boq_header_lineitem/views.py'],
        'params': {'boq_header_pk', 'boq_header_code', 'search'},
        # Sent by habit, not read here; ERP's unknown-filter check allows it
        # on every list.
        'tolerated': {'company_id'},
    },
    '/api/project-management/boq-management/boq-header-line-items/fetch-company-boq-header-line-items/': {
        'repo': ERP,
        'source': [f'{_BOQ}/boq_header_lineitem/views.py'],
        'params': {'company_id', 'project_code', 'work_breakdown_id',
                   'boq_header_code', 'search'},
    },
    '/api/project-management/project-management-utils/boq-header-line-items/utils/': {
        'repo': ERP,
        'source': [f'{_BOQ}/boq_header_lineitem/utils.py', _BUILDER],
        'params': {'company_id', 'project_code', 'boq_header', 'uom',
                   'work_type', 'work_breakdown'},
        'dynamic': {'boq_header_page', 'uom_page', 'work_breakdown_page',
                    'work_type_page'},
    },
    # ── ERP: budgets ──────────────────────────────────────────────────────
    '/api/project-management/budgeting-and-estimation/boq-budgeting-header/fetch-boq-budgeting-header/': {
        'repo': ERP,
        'source': [f'{_BUD}/boq_budgeting_header/views.py',
                   f'{_BUD}/boq_budgeting_header/utils.py'],
        # NOT `boq_header_code`, although it filters on the BOQ header's code.
        'params': {'company_id', 'boq_budgeting_header_code', 'project_code',
                   'status', 'search'},
        'aliases': {'boq_header_code'},
    },
    '/api/project-management/budgeting-and-estimation/boq-budgeting-line/fetch-company-boq-budgeting-line/': {
        'repo': ERP,
        'source': [f'{_BUD}/boq_budgeting_line/views.py'],
        'params': {'company_id', 'project_code', 'boq_header_pk',
                   'boq_header_line_item_pk', 'boq_budgeting_header_id',
                   'version_id', 'search'},
    },
    # ── ERP: Item Catalogue ───────────────────────────────────────────────
    '/api/inventory-management/item/search/': {
        'repo': ERP,
        'source': [f'{_INV}/utils/inventory_utils.py'],
        'params': {'company_id', 'q', 'limit'},
    },
    '/api/inventory-management/item/utils/': {
        'repo': ERP,
        'source': [f'{_INV}/utils/inventory_utils.py'],
        'params': {'company_id', 'category_id'},
    },
    '/api/inventory-management/item-category/fetch-sub-categories/': {
        'repo': ERP,
        'source': [f'{_INV}/utils/inventory_utils.py'],
        'params': {'company_id', 'search', 'category_id'},
    },
    '/api/inventory-management/item/fetch-items/': {
        'repo': ERP,
        'source': [f'{_INV}/utils/inventory_utils.py'],
        'params': {'company_id', 'search', 'category_id', 'sub_category_id',
                   'is_active', 'is_stock_item', 'is_service', 'is_producible',
                   'is_tool', 'sort_by'},
    },
    # ── ERP: stock, transfers, material issues ────────────────────────────
    '/api/inventory-management/stock/balance/utils/': {
        'repo': ERP,
        'source': [f'{_STOCK}/views/stock_views.py'],
        'params': {'company_id'},
    },
    '/api/inventory-management/stock/balance/fetch/': {
        'repo': ERP,
        'source': [f'{_STOCK}/views/stock_views.py'],
        'params': {'company_id', 'item', 'warehouse', 'stock_status',
                   'has_stock', 'search'},
    },
    '/api/inventory-management/transfer/stock-transfer/fetch/': {
        'repo': ERP,
        'source': [f'{_TRANSFER}/views/stock_transfer_views.py'],
        'params': {'company_id', 'status', 'source_warehouse',
                   'destination_warehouse', 'date_from', 'date_to',
                   'is_reversed', 'search'},
    },
    '/api/inventory-management/issue/material-issue/fetch/': {
        'repo': ERP,
        'source': [f'{_ISSUE}/views/material_issue_views.py'],
        'params': {'company_id', 'status', 'warehouse', 'project', 'requisition',
                   'cost_center', 'purchase_order', 'source_grn', 'grn', 'item',
                   'source_link_basis', 'date_from', 'date_to', 'is_reversed',
                   'search'},
    },
    '/api/inventory-management/issue/material-issue/utils/': {
        'repo': ERP,
        'source': [f'{_ISSUE}/utils/material_issue_utils.py'],
        'params': {'company_id', 'project_code', 'warehouse_id',
                   'requisition_id', 'item_id'},
    },
    # ── ERP: requisitions ─────────────────────────────────────────────────
    # No `company_id`: ERP scopes this list to the caller's own company.
    '/api/requisition-management/requisitions/fetch-requisitions/': {
        'repo': ERP,
        'source': ['requisition_management/views/requisition_views.py'],
        'params': {'project', 'cost_center', 'status', 'priority', 'from_store',
                   'to_store', 'requested_by', 'created_by', 'search',
                   'date_from', 'date_to', 'required_by_from', 'required_by_to',
                   'raised_for_po', 'approval_date_from', 'approval_date_to'},
    },
    # ── ERP: governed analytics ───────────────────────────────────────────
    # Every name here is read through `param_utils.get_*(query, '<name>')` --
    # the view (`dataset`, `limit`) and `ERPAnalyticsContext.build`
    # (`company_id`, `warehouse`) -- which the source check's
    # `query_params.get` pattern does not see, so they are listed as dynamic.
    #
    # The second row of names is `query_ledger`'s: the dates every context
    # parses, and `context.LEDGER_PARAMS`, which `build` copies into `extra`
    # for `analytics/finance/ledger.py` to read.
    '/api/ai-access/query/': {
        'repo': ERP,
        'source': ['ai_access/views.py', 'analytics/core/context.py'],
        'params': set(),
        'dynamic': {'dataset', 'warehouse', 'company_id', 'limit',
                    'date_from', 'date_to', 'as_of', 'fy', 'coa_entity',
                    'account', 'party', 'entity_type', 'comparative',
                    'include_grir'},
    },
    # ── HRM ───────────────────────────────────────────────────────────────
    '/api/employee/employee/fetch-employees/': {
        'repo': HRM,
        'source': ['employee/utils/utils_employee/employee_utils.py'],
        'params': {'company_id', 'search'},
        # Read through `_get_list_param(name)`, not `query_params.get`.
        'dynamic': {'status', 'location_id', 'department_id', 'designation_id'},
    },
    '/api/service_leave_management/employee-leave-balances/fetch/': {
        'repo': HRM,
        'source': [f'{_LEAVE}/utils/leave_balance.py'],
        'params': {'company_id', 'year', 'leave_policy_id', 'employee_id', 'search'},
    },
    '/api/service_leave_management/leave-management/fetch/': {
        'repo': HRM,
        'source': [f'{_LEAVE}/utils/leave_management.py'],
        'params': {'company_id', 'leave_policy_id', 'location_ids', 'status',
                   'start_date', 'end_date', 'search', 'employee_id'},
    },
    '/api/service_leave_management/leave-management/eligible-leave-policies/': {
        'repo': HRM,
        'source': [f'{_LEAVE}/utils/leave_management.py'],
        'params': {'employee_id'},
    },
    '/api/service_leave_management/leave-management/leave-request-preview/': {
        'repo': HRM,
        'source': [f'{_LEAVE}/utils/leave_management.py'],
        'params': {'employee_id', 'leave_policy_id', 'leave_start_date',
                   'leave_end_date', 'leave_request_id'},
    },
    '/api/business_company/company-location/fetch-all/': {
        'repo': HRM,
        'source': ['business_company/utils/utils_company_location.py'],
        'params': {'company_id', 'location_type', 'search'},
    },
}


def accepted(path):
    """Every parameter a call to ``path`` may carry, or ``None`` if unlisted."""
    entry = ENDPOINTS.get(path)
    if entry is None:
        return None
    return (PAGINATION | entry['params'] | entry.get('aliases', set())
            | entry.get('dynamic', set()) | entry.get('tolerated', set()))
