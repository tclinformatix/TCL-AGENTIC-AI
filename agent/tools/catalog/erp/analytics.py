"""Governed ERP dataset queries -- the ERP twin of `..datasets.query_dataset`.

Reached through ERP's own `ai_access` app (see `TCL ERP API/ai_access/views.py`)
rather than a bespoke endpoint -- same allowlist rule as HRM's side
(`analytics.core.provider.AnalyticsProvider.ai_summary`), same envelope, same
`?limit=` truncation of the one ranked list a provider declares.

A separate tool from `query_dataset`, not a shared one, because the two talk
to different services through different clients (`._http` vs `.._erp_http`,
see that module's own docstring for why they are not unified) and ERP
degrades to `UNAVAILABLE` rather than sitting on the authentication path the
way HRM does.

Twenty-one datasets across three ERP domains: nine `analytics.finance` (the
whole tab, `finance.alerts` through `finance.budget_variance`), six
`analytics.inventory` and six `analytics.procurement` (both newly declared,
see the ERP repo's `analytics/{inventory,procurement}/*.py`). They span five
different ERP permissions (`accounting-reports`, `cash-management`,
`project-reports`, `stock-analytics`, `procurement-reports`, plus two ANY-of
grant tuples for the two work queues), which a single `ToolSpec.requires`
OR-tuple (`requires_mode='any'`) only gets the tool OFFERED past, not the
per-dataset gate itself -- `_REQUIRES` below is checked against
`context.access` before every call, so a caller who can see the ledger but
not the cash-management tiles gets a clean `DENIED` naming the missing
permission rather than a `?dataset=finance_cash_position` request that
reaches ERP and comes back 403, misread as `UNAVAILABLE`.

`inventory_inbound` needs `stock-analytics` AND (`purchase-order` OR
`procurement-reports`) -- `InboundGoods.is_permitted()`'s own AND-of-two
shape, see that provider -- so it is the one entry in `_REQUIRES` whose
value is a `(all_of, any_of)` pair rather than a flat OR tuple; every other
entry is checked with `has_any`, this one with `has_all(all_of) and
has_any(any_of)`.
"""
import logging

from ...registry import Scope, ToolSpec, register_tool
from ...results import denied, empty, invalid, ok, unavailable
from .._company import COMPANY_ARGUMENT
from .._erp_http import get
from .._erp_http import money as _money
from ._scope import (
    CompanyAmbiguous, CompanyUnavailable, companies_for, company_problem,
    resolve_company,
)
from ._warehouse import WarehouseProblem, label as warehouse_label
from ._warehouse import resolve_warehouse, warehouse_problem

logger = logging.getLogger('nexora_ai.agent')

#: Name the model uses -> the dataset key ERP's `ai_access` will accept.
#: Grows by one line per ERP provider that declares `ai_summary`.
_DATASETS = {
    'finance_alerts': 'finance.alerts',
    'finance_cashflow': 'finance.cashflow',
    'finance_cashflow_series': 'finance.cashflow_series',
    'finance_cash_position': 'finance.cash_position',
    'finance_cash_forecast': 'finance.cash_forecast',
    'finance_margins': 'finance.margins',
    'finance_ap_ageing': 'finance.ap_ageing',
    'finance_ar_by_party': 'finance.ar_by_party',
    'finance_budget_variance': 'finance.budget_variance',
    'inventory_attention': 'inventory.attention',
    'inventory_summary': 'inventory.summary',
    'inventory_flow': 'inventory.flow',
    'inventory_series': 'inventory.series',
    'inventory_inbound': 'inventory.inbound',
    'inventory_work': 'inventory.work',
    'procurement_summary': 'procurement.summary',
    'procurement_series': 'procurement.series',
    'procurement_attention': 'procurement.attention',
    'procurement_work': 'procurement.work',
    'procurement_prices': 'procurement.prices',
    'procurement_payables': 'procurement.payables',
}

#: The `(feature, action)` pair each dataset's ERP provider actually checks
#: in `is_permitted()` -- see `analytics/finance/*.py` (ERP repo). Written
#: out rather than introspected, the same reasoning as ERP's own
#: `tests/analytics/test_provider_registry.py::EXPECTED`: a change to either
#: side has to be made here too, and cannot pass unnoticed.
#: (feature, action) pairs OR'd together -- checked with `has_any`.
_REQUIRES = {
    'finance_alerts': (('accounting-reports', 'view'),),
    'finance_cashflow': (('accounting-reports', 'view'),),
    'finance_cashflow_series': (('accounting-reports', 'view'),),
    'finance_cash_position': (('cash-management', 'view'),),
    'finance_cash_forecast': (('cash-management', 'view'),),
    'finance_margins': (('accounting-reports', 'view'),),
    'finance_ap_ageing': (('accounting-reports', 'view'),),
    'finance_ar_by_party': (('accounting-reports', 'view'),),
    'finance_budget_variance': (('project-reports', 'view'),),
    'inventory_attention': (('stock-analytics', 'view'),),
    'inventory_summary': (('stock-analytics', 'view'),),
    'inventory_flow': (('stock-analytics', 'view'),),
    'inventory_series': (('stock-analytics', 'view'),),
    # `InboundGoods.is_permitted()` ANDs `stock-analytics` with either
    # purchasing viewer grant -- the AND half lives in `_REQUIRES_ALL` below,
    # this is the OR half.
    'inventory_inbound': (('purchase-order', 'view'), ('procurement-reports', 'view')),
    # `WorkQueue.requires` is ANY of ten grants, the caller's own -- see
    # `analytics/inventory/work.py::GRANTS` (ERP repo).
    'inventory_work': (
        ('manage-meterials-received', 'create'), ('manage-meterials-received', 'submit'),
        ('material-issue', 'create'), ('material-issue', 'submit'),
        ('stock-transfer', 'create'), ('stock-transfer', 'submit'),
        ('stock-adjustment', 'submit'), ('physical-count', 'create'),
        ('qc-inspection', 'submit'), ('opening-stock', 'submit'),
    ),
    'procurement_summary': (('procurement-reports', 'view'),),
    'procurement_series': (('procurement-reports', 'view'),),
    'procurement_attention': (('procurement-reports', 'view'),),
    # See `analytics/procurement/work.py::GRANTS` (ERP repo).
    'procurement_work': (
        ('purchase-order', 'submit'), ('purchase-order', 'create'),
        ('comparative-statement', 'create'), ('comparative-statement', 'submit'),
        ('manage-meterials-received', 'create'), ('manage-meterials-received', 'submit'),
        ('vendor-bill', 'create'), ('vendor-bill', 'submit'),
        ('payment-management', 'create'),
    ),
    'procurement_prices': (('procurement-reports', 'view'),),
    'procurement_payables': (('procurement-reports', 'view'),),
}

#: (feature, action) pairs that must ALL be held -- checked with `has_all`,
#: alongside `_REQUIRES`'s OR check for the same dataset. Empty for every
#: dataset except `inventory_inbound`.
_REQUIRES_ALL = {
    'inventory_inbound': (('stock-analytics', 'view'),),
}

#: Human label for a dataset, used in the `needs_company`/`has_scope`/
#: `available` refusal sentences below -- one place, so all nine read the
#: same way rather than each formatter inventing its own phrasing.
_LABELS = {
    'finance_alerts': 'Finance risk alerts',
    'finance_cashflow': 'The cash flow statement',
    'finance_cashflow_series': 'The cash flow trend',
    'finance_cash_position': 'The cash position',
    'finance_cash_forecast': 'The cash forecast',
    'finance_margins': 'Margins',
    'finance_ap_ageing': 'Payables ageing',
    'finance_ar_by_party': 'Receivables by party',
    'finance_budget_variance': 'Budget variance',
    'inventory_attention': 'Inventory attention list',
    'inventory_summary': 'The stock position',
    'inventory_flow': 'Stock movement',
    'inventory_series': 'The stock movement trend',
    'inventory_inbound': 'Goods on order',
    'inventory_work': 'Your inventory work queue',
    'procurement_summary': 'The procurement pipeline',
    'procurement_series': 'The procurement trend',
    'procurement_attention': 'Procurement attention list',
    'procurement_work': 'Your procurement work queue',
    'procurement_prices': 'Item price movements',
    'procurement_payables': 'Supplier payables',
}

#: Ceiling on how many rows/groups/buckets are named in the reply -- a panel
#: with two dozen rows is still one sentence per row past the point a person
#: reads it, and the summary figures already say how many there are in total.
_GROUP_LIMIT = 8
_ROW_LIMIT = 8
_SERIES_LIMIT = 12


def _format_finance_alerts(data):
    groups = data.get('groups') or []
    total = data.get('total', 0)
    by_severity = data.get('by_severity') or {}

    if not groups:
        text = f"No open finance risk signals ({total} checked, none fired)."
        return text, {'total': total, 'by_severity': by_severity, 'groups': []}

    severity_text = ', '.join(
        f"{count} {severity}" for severity, count in
        sorted(by_severity.items(), key=lambda kv: {'critical': 0, 'warning': 1,
                                                     'info': 2}.get(kv[0], 3))
    )
    lines = [
        f"- {g.get('label', g.get('key'))} ({g.get('severity')}): {g.get('count')}"
        for g in groups[:_GROUP_LIMIT]
    ]
    if len(groups) > _GROUP_LIMIT:
        lines.append(f"- ...and {len(groups) - _GROUP_LIMIT} more group(s).")

    text = (
        f"Finance risk alerts: {total} finding(s) across {len(groups)} group(s) "
        f"({severity_text}), most severe first:\n" + '\n'.join(lines)
    )
    return text, {'total': total, 'by_severity': by_severity, 'groups': groups}


def _format_finance_cashflow(data):
    sections = data.get('sections') or []
    if data.get('net_change') is None and not sections:
        return None

    window = (data.get('window') or {}).get('label', 'the period')
    lines = [f"- {s.get('label', s.get('activity'))}: {_money(s.get('amount'))}"
             for s in sections]
    text = (
        f"Cash flow for {window}: net change {_money(data.get('net_change'))}, "
        f"opening cash {_money(data.get('opening_cash'))}, closing cash "
        f"{_money(data.get('closing_cash'))}."
    )
    if lines:
        text += '\n' + '\n'.join(lines)
    if data.get('reconciles') is False:
        text += (f" (A variance of {_money(data.get('variance'))} against the ledger's "
                  f"own cash movement -- see the widget for detail.)")

    return text, {
        'sections': sections, 'opening_cash': data.get('opening_cash'),
        'closing_cash': data.get('closing_cash'), 'net_change': data.get('net_change'),
        'cash_movement': data.get('cash_movement'), 'variance': data.get('variance'),
        'reconciles': data.get('reconciles'),
    }


def _format_finance_cashflow_series(data):
    buckets = data.get('buckets') or []
    if not buckets:
        return None

    window = (data.get('window') or {}).get('label', '')
    granularity = data.get('granularity') or 'per period'
    shown = buckets[-_SERIES_LIMIT:]
    lines = [f"- {b.get('label', b.get('bucket'))}: net {_money(b.get('net'))}, "
             f"closing cash {_money(b.get('closing_cash'))}" for b in shown]
    text = f"Cash flow trend, {granularity}, {window}:\n" + '\n'.join(lines)
    if len(buckets) > len(shown):
        text += f"\n(showing the most recent {len(shown)} of {len(buckets)} buckets)"

    return text, {'granularity': data.get('granularity'), 'buckets': buckets}


def _format_finance_cash_position(data):
    totals = data.get('totals') or {}
    rows = data.get('rows') or []
    if not totals and not rows:
        return None

    text = (
        f"Cash position as of {data.get('as_of', 'today')}: "
        f"{_money(totals.get('available'))} available across {len(rows)} bank "
        f"account(s) ({_money(totals.get('gl_balance'))} GL balance, "
        f"{_money(totals.get('restricted'))} restricted, "
        f"{_money(totals.get('outstanding_cheques'))} outstanding cheques not deducted)."
    )
    if data.get('concentrated'):
        text += (f" {data.get('concentration_pct')}% of it sits in "
                  f"{data.get('concentration_account', 'one account')}.")

    lines = [f"- {r.get('label')}: {_money(r.get('value'))}" for r in rows[:_ROW_LIMIT]]
    if lines:
        text += '\n' + '\n'.join(lines)

    return text, {
        'totals': totals, 'rows': rows,
        'concentrated': data.get('concentrated'),
        'concentration_pct': data.get('concentration_pct'),
    }


def _format_finance_cash_forecast(data):
    buckets = data.get('buckets') or []
    if not buckets:
        return None

    generated = (data.get('generated_at') or '')[:10] or 'recently'
    text = (
        f"Cash forecast (generated {generated}, {data.get('stale_days', 0)} day(s) old): "
        f"opening {_money(data.get('opening_balance'))}, projected closing "
        f"{_money(data.get('closing_balance'))} over a {data.get('horizon', '')} horizon."
    )
    if data.get('first_negative_date'):
        text += (f" Projected to go negative on {data.get('first_negative_date')} "
                  f"({data.get('runway_days')} day(s) away).")
    else:
        text += " Never projected to go negative within the horizon."

    return text, {
        'opening_balance': data.get('opening_balance'),
        'closing_balance': data.get('closing_balance'),
        'first_negative_date': data.get('first_negative_date'),
        'runway_days': data.get('runway_days'),
        'buckets': buckets,
    }


def _format_finance_margins(data):
    if data.get('net_margin') is None and not data.get('income') and not data.get('expenditure'):
        return None

    window = (data.get('window') or {}).get('label', 'the period')
    text = (
        f"Margins for {window}: income {_money(data.get('income'))}, "
        f"expenditure {_money(data.get('expenditure'))}, result {_money(data.get('result'))}"
    )
    if data.get('net_margin') is not None:
        text += f", net margin {data.get('net_margin')}%."
    else:
        text += " (no net margin -- nothing was posted to an income account)."
    if data.get('gross_available'):
        # `gross_margin` is `ratio(gross_profit, income)`, which is `None`
        # -- not zero -- when income itself is zero, the same "no ratio
        # exists" convention `net_margin` already uses. Found live against
        # real true_test data (a month with income 0.00): printing it
        # unconditionally read "Gross margin None%", which is not a
        # sentence a person should ever see.
        if data.get('gross_margin') is not None:
            text += (f" Gross margin {data.get('gross_margin')}% "
                      f"(cost of sales {_money(data.get('cogs'))}).")
        else:
            text += (f" No gross margin -- income was zero, so there is no "
                      f"ratio (cost of sales {_money(data.get('cogs'))}).")

    mix = data.get('expense_mix') or []
    lines = [f"- {row.get('label')}: {_money(row.get('value'))} ({row.get('share')}% of spend)"
             for row in mix[:_ROW_LIMIT]]
    if lines:
        text += "\nLargest expense accounts this period:\n" + '\n'.join(lines)

    return text, {
        'income': data.get('income'), 'expenditure': data.get('expenditure'),
        'result': data.get('result'), 'net_margin': data.get('net_margin'),
        'gross_available': data.get('gross_available'),
        'gross_margin': data.get('gross_margin'), 'expense_mix': mix,
    }


def _format_finance_ap_ageing(data):
    ap = data.get('ap') or {}
    gr_ir = data.get('gr_ir') or {}
    if not ap and not gr_ir:
        return None

    text = (
        f"Payables as of {data.get('as_of', 'today')}: {_money(ap.get('total'))} invoiced "
        f"accounts payable ({_money(ap.get('overdue_90'))} over 90 days), "
        f"{_money(gr_ir.get('total'))} goods received not yet invoiced (GR-IR), "
        f"{_money(data.get('grand_total'))} combined."
    )
    suppliers = data.get('suppliers') or []
    lines = [f"- {s.get('label')}: {_money(s.get('value'))}" for s in suppliers[:_ROW_LIMIT]]
    if lines:
        text += "\nLargest exposures:\n" + '\n'.join(lines)

    return text, {
        'ap': ap, 'gr_ir': gr_ir, 'grand_total': data.get('grand_total'),
        'suppliers': suppliers, 'supplier_count': data.get('supplier_count'),
    }


def _format_finance_ar_by_party(data):
    rows = data.get('rows') or []
    if not rows and data.get('total') is None:
        return None

    reason = data.get('ageing_reason') or 'this system records no sales invoice to age from'
    text = (
        f"Receivables (AR control balance) as of {data.get('as_of', 'today')}: "
        f"{_money(data.get('total'))} across {data.get('party_count', 0)} part(y/ies). "
        f"Not an ageing -- {reason}"
    )
    lines = [f"- {r.get('label')}: {_money(r.get('value'))}" for r in rows[:_ROW_LIMIT]]
    if lines:
        text += '\n' + '\n'.join(lines)

    return text, {
        'total': data.get('total'), 'rows': rows,
        'party_count': data.get('party_count'),
    }


def _format_finance_budget_variance(data):
    """`variance = planned - spent`, so a large POSITIVE variance is money
    left over (under budget), not an overrun -- reported live against real
    true_test data where this was first read backwards: a project 97% under
    its plan was worded "over budget by 115,190,980" because the number was
    large and the section was unconditionally headed "Worst overruns," with
    nothing on the line itself saying which direction it went. Every number
    below now states its own direction, and the overrun section only lists
    rows whose `over_budget` is actually true."""
    totals = data.get('totals') or {}
    if not totals:
        return None

    stale = f" ({data.get('stale_days')} day(s) old)" if data.get('is_stale_sync') else ''
    direction = 'over budget' if totals.get('over_budget') else 'under budget'
    text = (
        f"Budget variance as at {data.get('as_at', 'the last sync')}{stale}: "
        f"planned {_money(totals.get('planned'))}, spent {_money(totals.get('spent'))} "
        f"(committed {_money(totals.get('committed'))} + actual {_money(totals.get('actual'))}), "
        f"{_money(totals.get('variance'))} {direction}."
    )
    projects = data.get('by_project') or []
    overruns = [p for p in projects if p.get('over_budget')]
    lines = [f"- {p.get('label')}: {_money(p.get('variance'))} over budget"
             for p in overruns[:_ROW_LIMIT]]
    if lines:
        text += "\nProjects over budget:\n" + '\n'.join(lines)
    elif projects:
        text += " No individual project is over budget."

    return text, {
        'totals': totals, 'by_project': projects,
        'version_count': data.get('version_count'),
        'project_count': data.get('project_count'),
    }


def _severity_text(by_severity):
    return ', '.join(
        f"{count} {severity}" for severity, count in
        sorted(by_severity.items(), key=lambda kv: {'danger': 0, 'critical': 0, 'warning': 1,
                                                     'info': 2}.get(kv[0], 3))
    )


def _format_inventory_attention(data):
    groups = data.get('groups') or []
    total = data.get('total', 0)
    by_severity = data.get('by_severity') or {}
    unavailable = data.get('unavailable') or []

    if not groups:
        text = f"No open stock attention items ({total} checked, none fired)."
    else:
        severity_text = _severity_text(by_severity)
        lines = [f"- {g.get('label', g.get('key'))} ({g.get('severity')}): {g.get('count')}"
                 for g in groups[:_GROUP_LIMIT]]
        if len(groups) > _GROUP_LIMIT:
            lines.append(f"- ...and {len(groups) - _GROUP_LIMIT} more group(s).")
        text = (f"Stock attention: {total} finding(s) across {len(groups)} group(s) "
                f"({severity_text}), most severe first:\n" + '\n'.join(lines))

    if unavailable:
        reasons = '; '.join(u.get('reason', '') for u in unavailable if u.get('reason'))
        text += f"\n(Some checks could not run: {reasons})"

    return text, {'total': total, 'by_severity': by_severity, 'groups': groups,
                  'unavailable': unavailable}


def _format_inventory_summary(data):
    position = data.get('position') or {}
    if not position:
        return None

    text = (
        f"Stock position as of {data.get('as_of', 'today')}: "
        f"{_money(position.get('value'))} across {position.get('items')} item(s), "
        f"{position.get('lines')} line(s). "
        f"{_money(position.get('held_value'))} held back in quarantine/rejected "
        f"({position.get('held_lines')} line(s))."
    )
    shortage = data.get('shortage') or {}
    if shortage.get('available'):
        text += (f" {shortage.get('below', 0)} item(s) below minimum stock, "
                  f"{shortage.get('out', 0)} of them out of stock.")

    # Where it sits. Only worth saying across several warehouses -- narrowed to
    # one, the ranking is that one warehouse again. Without it "which warehouse
    # holds the most stock" had no answer in the text the model reads.
    ranked = (data.get('by_warehouse') or {}).get('top') or []
    if len(ranked) > 1:
        lines = [
            f"- {warehouse_label({'code': r.get('code'), 'name': r.get('label')})}: "
            f"{_money(r.get('value'))} ({r.get('items')} item(s))"
            for r in ranked[:_ROW_LIMIT]
        ]
        text += "\nBy warehouse, largest first:\n" + '\n'.join(lines)

    return text, {
        'position': position, 'by_status': data.get('by_status'),
        'by_category': data.get('by_category'), 'by_warehouse': data.get('by_warehouse'),
        'shortage': shortage,
    }


def _format_inventory_flow(data):
    totals = data.get('totals') or {}
    if not totals:
        return None

    turnover = data.get('turnover') or {}
    period = data.get('period') or {}
    text = (
        f"Stock movement for {period.get('from')} to {period.get('to')}: "
        f"received {_money(totals.get('received'))}, consumed {_money(totals.get('consumed'))}, "
        f"{totals.get('movements')} movement(s)."
    )
    if turnover.get('days_on_hand') is not None:
        text += (f" Turnover {turnover.get('annualised')} annualised, "
                  f"{turnover.get('days_on_hand')} days on hand "
                  f"({turnover.get('rating', '')}).")

    top_issued = data.get('top_issued') or []
    lines = [f"- {r.get('name')}: {_money(r.get('value'))}" for r in top_issued[:_ROW_LIMIT]]
    if lines:
        text += "\nMost issued:\n" + '\n'.join(lines)

    return text, {'totals': totals, 'turnover': turnover, 'top_issued': top_issued,
                  'cover': data.get('cover'), 'destinations': data.get('destinations')}


def _format_inventory_series(data):
    buckets = data.get('buckets') or []
    if not buckets:
        return None

    shown = buckets[-_SERIES_LIMIT:]
    lines = [f"- {b.get('month')}: received {_money(b.get('received'))}, "
             f"consumed {_money(b.get('consumed'))}" for b in shown]
    text = "Stock movement trend, oldest first:\n" + '\n'.join(lines)
    if len(buckets) > len(shown):
        text += f"\n(showing the most recent {len(shown)} of {len(buckets)} months)"

    return text, {'buckets': buckets}


def _due_text(days):
    """`InboundGoods._next_due`'s `days` is `(expected - today).days` --
    negative for an order already past its expected date, not a small
    positive number. Printing it bare read "-302 day(s)" live against real
    true_test data (146 of 148 open orders here are overdue), which reads as
    a typo, not an overdue order. Every value states its own direction now,
    the same fix `finance_budget_variance` needed for the same reason:
    magnitude alone, without a stated direction, is misleading whichever way
    it points.
    """
    if days is None:
        return "no expected date"
    if days < 0:
        return f"overdue by {-days} day(s)"
    if days == 0:
        return "due today"
    return f"due in {days} day(s)"


def _format_inventory_inbound(data):
    open_ = data.get('open') or {}
    if not open_:
        return None

    text = (
        f"Goods on order: {_money(open_.get('pending_value'))} across "
        f"{open_.get('orders')} order(s) not fully received. "
        f"{open_.get('overdue_orders', 0)} overdue "
        f"({_money(open_.get('overdue_value'))}), "
        f"{open_.get('due_soon_orders', 0)} due within "
        f"{open_.get('due_soon_days', 7)} days."
    )
    next_due = data.get('next_due') or []
    lines = [f"- {r.get('po_no')} ({r.get('supplier')}): {_due_text(r.get('days'))}, "
             f"{_money(r.get('value'))}" for r in next_due[:_ROW_LIMIT]]
    if lines:
        text += "\nDue next:\n" + '\n'.join(lines)

    return text, {'open': open_, 'next_due': next_due, 'by_supplier': data.get('by_supplier')}


def _format_inventory_work(data):
    groups = data.get('groups') or []
    total = data.get('total', 0)

    if not groups:
        return "Nothing is waiting on you in inventory right now.", {'total': 0, 'groups': []}

    lines = [f"- {g.get('label')}: {g.get('count')} (oldest {g.get('oldest_days')} day(s))"
             for g in groups[:_GROUP_LIMIT]]
    text = f"Inventory work waiting on you, {total} item(s):\n" + '\n'.join(lines)
    return text, {'total': total, 'groups': groups}


def _format_procurement_summary(data):
    orders = data.get('orders') or {}
    flow = data.get('flow') or {}
    payables = data.get('payables') or {}
    pipeline = data.get('pipeline') or {}
    if not orders and not flow:
        return None

    text = (
        f"Procurement pipeline: {pipeline.get('total', 0)} requisition(s) raised "
        f"({pipeline.get('awaiting_po', 0)} still awaiting a PO), "
        f"{_money(flow.get('committed'))} committed, "
        f"{_money(flow.get('received'))} received, {_money(flow.get('billed'))} billed. "
        f"Owed to suppliers: {_money(payables.get('invoiced_open'))} invoiced, "
        f"{_money(payables.get('gr_ir_open'))} received not yet invoiced."
    )
    suppliers = (data.get('suppliers') or {}).get('top') or []
    lines = [f"- {s.get('label')}: {_money(s.get('value'))}" for s in suppliers[:_ROW_LIMIT]]
    if lines:
        text += "\nLargest suppliers by committed value:\n" + '\n'.join(lines)

    return text, {'pipeline': pipeline, 'orders': orders, 'flow': flow,
                  'payables': payables, 'suppliers': data.get('suppliers')}


def _format_procurement_series(data):
    buckets = data.get('buckets') or []
    if not buckets:
        return None

    shown = buckets[-_SERIES_LIMIT:]
    lines = [f"- {b.get('month')}: committed {_money(b.get('committed'))}, "
             f"received {_money(b.get('received'))}, billed {_money(b.get('billed'))}"
             for b in shown]
    text = "Procurement trend, oldest first:\n" + '\n'.join(lines)
    if len(buckets) > len(shown):
        text += f"\n(showing the most recent {len(shown)} of {len(buckets)} months)"

    return text, {'buckets': buckets}


def _format_procurement_attention(data):
    groups = data.get('groups') or []
    total = data.get('total', 0)
    by_severity = data.get('by_severity') or {}

    if not groups:
        return "No open procurement attention items.", {'total': total, 'by_severity': by_severity, 'groups': []}

    severity_text = _severity_text(by_severity)
    lines = [f"- {g.get('label', g.get('key'))} ({g.get('severity')}): {g.get('count')}"
             for g in groups[:_GROUP_LIMIT]]
    if len(groups) > _GROUP_LIMIT:
        lines.append(f"- ...and {len(groups) - _GROUP_LIMIT} more group(s).")
    text = (f"Procurement attention: {total} finding(s) across {len(groups)} group(s) "
            f"({severity_text}), most urgent first:\n" + '\n'.join(lines))

    return text, {'total': total, 'by_severity': by_severity, 'groups': groups}


def _format_procurement_work(data):
    groups = data.get('groups') or []
    total = data.get('total', 0)

    if not groups:
        return "Nothing is waiting on you in procurement right now.", {'total': 0, 'groups': []}

    lines = [f"- {g.get('label')}: {g.get('count')} (oldest {g.get('oldest_days')} day(s))"
             for g in groups[:_GROUP_LIMIT]]
    text = f"Procurement work waiting on you, {total} item(s):\n" + '\n'.join(lines)
    return text, {'total': total, 'groups': groups}


def _format_procurement_prices(data):
    rising = data.get('rising') or []
    falling = data.get('falling') or []
    if not rising and not falling:
        return None

    text = (f"Item prices, {data.get('items_compared', 0)} item(s) compared: "
            f"net cost impact {_money(data.get('net_impact'))}.")
    if rising:
        lines = [f"- {r.get('item')}: +{r.get('change_pct')}% (impact {_money(r.get('impact'))})"
                 for r in rising[:_ROW_LIMIT]]
        text += "\nRising:\n" + '\n'.join(lines)
    if falling:
        lines = [f"- {r.get('item')}: {r.get('change_pct')}% (impact {_money(r.get('impact'))})"
                 for r in falling[:_ROW_LIMIT]]
        text += "\nFalling:\n" + '\n'.join(lines)

    return text, {'rising': rising, 'falling': falling,
                  'items_compared': data.get('items_compared'),
                  'net_impact': data.get('net_impact')}


def _format_procurement_payables(data):
    ap = data.get('ap') or {}
    if not ap and data.get('grand_total') is None:
        return None

    text = (
        f"Supplier payables as of {data.get('as_of', 'today')}: "
        f"{_money(ap.get('total'))} invoiced ({_money(ap.get('overdue_90'))} over 90 days), "
        f"{_money(data.get('gr_ir_total'))} goods received not yet invoiced, "
        f"{_money(data.get('grand_total'))} combined across "
        f"{data.get('supplier_count', 0)} supplier(s)."
    )
    suppliers = data.get('suppliers') or []
    lines = [f"- {s.get('label')}: {_money(s.get('total'))}" for s in suppliers[:_ROW_LIMIT]]
    if lines:
        text += "\nLargest exposures:\n" + '\n'.join(lines)

    return text, {'ap': ap, 'gr_ir_total': data.get('gr_ir_total'),
                  'grand_total': data.get('grand_total'), 'suppliers': suppliers,
                  'supplier_count': data.get('supplier_count')}


_FORMATTERS = {
    'finance_alerts': _format_finance_alerts,
    'finance_cashflow': _format_finance_cashflow,
    'finance_cashflow_series': _format_finance_cashflow_series,
    'finance_cash_position': _format_finance_cash_position,
    'finance_cash_forecast': _format_finance_cash_forecast,
    'finance_margins': _format_finance_margins,
    'finance_ap_ageing': _format_finance_ap_ageing,
    'finance_ar_by_party': _format_finance_ar_by_party,
    'finance_budget_variance': _format_finance_budget_variance,
    'inventory_attention': _format_inventory_attention,
    'inventory_summary': _format_inventory_summary,
    'inventory_flow': _format_inventory_flow,
    'inventory_series': _format_inventory_series,
    'inventory_inbound': _format_inventory_inbound,
    'inventory_work': _format_inventory_work,
    'procurement_summary': _format_procurement_summary,
    'procurement_series': _format_procurement_series,
    'procurement_attention': _format_procurement_attention,
    'procurement_work': _format_procurement_work,
    'procurement_prices': _format_procurement_prices,
    'procurement_payables': _format_procurement_payables,
}


def _erp_refusal(data, label):
    """The answer when an ERP provider declined to give figures, or ``None``.

    Every `ai_access` dataset refuses the same three ways, inside a 200, so
    this is read here once -- for this tool and for `.ledger.query_ledger` --
    rather than in every formatter.
    """
    # Same shape as HRM's `payroll_summary`: a chart of accounts belongs to
    # one company, so a caller in scope of more than one gets asked to choose
    # rather than a total summed across unrelated ledgers.
    if data.get('needs_company'):
        return empty(
            f"{label} needs one company chosen first -- you have "
            f"{data.get('company_count', 'more than one')} companies in scope, and their "
            f"ledgers don't share one total. Pick a company on the relevant ERP tab and "
            f"ask again."
        )
    if data.get('has_scope') is False:
        return empty(f"No company is in your scope, so there is no {label.lower()} to read.")
    # `finance.cash_position`/`cash_forecast`/`ap_ageing`/`ar_by_party`/
    # `budget_variance` each report `available: False` with their own
    # `reason` (no bank account set up, no forecast generated, no sync has
    # run, ...) rather than a confident zero.
    if data.get('available') is False:
        return empty(data.get('reason') or f"{label} is not available.")
    return None


def query_erp_dataset(arguments, context):
    name = arguments.get('dataset')
    erp_key = _DATASETS.get(name)
    if not erp_key:
        known = ', '.join(_DATASETS) or 'none'
        return invalid(
            f"{name!r} is not a dataset this can query. Datasets available: "
            f"{known}."
        )

    label = _LABELS.get(name, name.replace('_', ' '))

    # A pre-check, not just belt-and-braces: the tool's own `requires` is an
    # OR across all three ERP finance permissions (so the tool is offered to
    # anyone who can see any part of the tab), but each dataset needs ONE
    # specific one. Without this, a caller holding only `accounting-reports`
    # asking for `finance_cash_position` would reach ERP, get a 403, and read
    # as UNAVAILABLE ("could not be reached") rather than DENIED -- the wrong
    # sentence for a permission the caller was never going to have.
    requires = _REQUIRES.get(name, ())
    requires_all = _REQUIRES_ALL.get(name, ())
    if context.access is not None:
        if requires_all and not context.access.has_all(requires_all):
            return denied(
                f"{label} needs a permission you don't hold.",
                missing_permissions=tuple(f'{f}:{a}' for f, a in requires_all),
            )
        if requires and not context.access.has_any(requires):
            return denied(
                f"{label} needs a permission you don't hold.",
                missing_permissions=tuple(f'{f}:{a}' for f, a in requires),
            )

    # Their own company unless they named another. Resolved against ERP's own
    # company list (a UUID, not HRM's integer id) -- see `_scope`.
    params = {'dataset': erp_key}
    covering = ''
    try:
        companies = companies_for(context)
        if len(companies) > 1:
            company_id = resolve_company(context, arguments.get('company'))
            params['company_id'] = company_id
            chosen = next((c for c in companies if c['id'] == company_id), {})
            covering = (
                f"These figures are for {chosen.get('name', 'one company')} only. "
                f"Say which company in a few words. The user has access to others "
                f"and can ask for one by name."
            )
    except CompanyAmbiguous as exc:
        return company_problem(exc)
    except CompanyUnavailable:
        # The company list could not be read. Ask anyway, unscoped, as before:
        # ERP answers a single-company caller, and tells a multi-company one
        # that it needs a company.
        pass

    # One warehouse, when the user named one. ERP's inventory providers narrow
    # every figure to `?warehouse=<uuid>` (`analytics/inventory/base.py::
    # narrow`); before this argument existed the name was dropped and the user
    # got the company total with an apology for it.
    wanted = (arguments.get('warehouse') or '').strip()
    if wanted and name.startswith('inventory_'):
        try:
            company_id = params.get('company_id') or resolve_company(
                context, arguments.get('company'))
            warehouse = resolve_warehouse(context, company_id, wanted)
        except (CompanyAmbiguous, CompanyUnavailable) as exc:
            return company_problem(exc)
        except WarehouseProblem as exc:
            return warehouse_problem(exc)
        params['warehouse'] = warehouse['id']
        covering = (
            f"These figures are for the {warehouse_label(warehouse)} warehouse "
            f"only, not the whole company. Say so in a few words."
        )
    elif wanted:
        covering = (
            f"{label} cannot be narrowed to one warehouse; these figures cover "
            f"every warehouse. Say so in a few words."
        )

    try:
        payload = get('/api/ai-access/query/', context, params)
    except Exception:
        logger.warning("query_erp_dataset(%s) failed", name)
        return unavailable(
            "ERP could not be reached for this, so it could not be looked up."
        )

    data = (payload or {}).get('data') or {}

    refusal = _erp_refusal(data, label)
    if refusal is not None:
        return refusal

    formatted = _FORMATTERS[name](data)
    if formatted is None:
        return empty(f"No {label.lower()} data available.")

    text, result_data = formatted
    return ok(text, data=result_data, note=covering)


register_tool(ToolSpec(
    name='query_erp_dataset',
    description=(
        "Look up a governed ERP dataset -- finance, inventory or "
        "procurement. finance_alerts: every open risk signal on the Finance "
        "& Accounting tab, most severe first ('finance alerts', 'accounting "
        "issues'). finance_cashflow: operating/investing/financing cash "
        "flow for a period, reconciled to the cash movement ('cash flow', "
        "'cash flow statement'). finance_cashflow_series: the same, per "
        "bucket, as a trend ('cash flow trend', 'cash flow over time'). "
        "finance_cash_position: GL, restricted and available cash per bank "
        "account, as at now ('cash position', 'bank balances', 'how much "
        "cash do we have'). finance_cash_forecast: the most recently "
        "generated cash forecast, read back as left, including when it "
        "goes negative ('cash forecast', 'projected cash', 'will we run "
        "out of cash'). finance_margins: income, expenditure, net margin "
        "and (when the chart of accounts allows it) gross margin, plus "
        "where the period's spend went ('margins', 'profit margin', "
        "'gross margin', 'net margin'). finance_ap_ageing: invoiced "
        "accounts payable and goods received not yet invoiced (GR-IR), "
        "bucketed by age ('payables ageing', 'accounts payable', 'what do "
        "we owe suppliers'). finance_ar_by_party: the accounts-receivable "
        "control balance split by party -- not an ageing, this system has "
        "no sales invoice to age from ('receivables', 'accounts "
        "receivable', 'who owes us money'). finance_budget_variance: "
        "planned vs committed vs actual project budgets as at the last "
        "budget-engine sync, not recomputed live ('budget variance', 'over "
        "budget', 'budget vs actual'). "
        "inventory_attention: what needs doing in stock -- idle stock, "
        "below minimum, expiring or quarantined -- most severe first "
        "('inventory attention', 'stock issues', 'what needs attention in "
        "stock'). inventory_summary: the stock position right now -- "
        "value, quantity, held-back and below-minimum -- for the caller's "
        "warehouses ('stock position', 'inventory value', 'how much stock "
        "do we have', 'how much stock is in <warehouse>') -- pass "
        "warehouse to narrow it to one warehouse; across several it also "
        "ranks the warehouses. Its item count is distinct items IN STOCK, "
        "not the Item Catalogue size. inventory_flow: what moved in stock "
        "over the period "
        "-- received, consumed, turnover, most issued ('stock movement', "
        "'inventory turnover', 'what did we consume'). inventory_series: "
        "the same, per month, as a trend ('stock movement trend', "
        "'inventory trend over time'). inventory_inbound: goods on order "
        "not yet fully received -- open value, overdue, due soon ('goods "
        "on order', 'inbound shipments', 'what deliveries are overdue'). "
        "inventory_work: the caller's own inventory work queue -- drafts "
        "to submit, requisitions to issue or transfer ('my inventory "
        "tasks', 'inventory work queue', 'what do I need to do in "
        "inventory'). "
        "procurement_summary: the procurement pipeline -- requisitions, "
        "order status, committed value, what is owed to suppliers "
        "('procurement pipeline', 'purchase order summary', 'procurement "
        "overview'). procurement_series: the same, per month, as a trend "
        "('procurement trend', 'purchasing trend over time'). "
        "procurement_attention: procurement work stuck on somebody -- "
        "overdue deliveries, stalled orders, unrecorded receipts, most "
        "urgent first ('procurement attention', 'purchasing issues', 'what "
        "needs attention in procurement'). procurement_work: the caller's "
        "own procurement work queue -- draft orders, receipts to bill "
        "('my procurement tasks', 'procurement work queue', 'what do I "
        "need to do in procurement'). procurement_prices: which items are "
        "getting more or less expensive to buy, ranked by cost impact "
        "('price movers', 'item price trend', 'what got more expensive'). "
        "procurement_payables: what is owed to each supplier, invoiced and "
        "GR-IR combined, largest first ('supplier payables', 'what do we "
        "owe suppliers', 'accounts payable by vendor'). "
        "Each asks the caller to pick a company first if they hold more "
        "than one, and each is refused by name if the caller lacks that "
        "dataset's specific permission, even though the tool itself may "
        "still be offered.\n\n"
        "These are company-level summaries. They are NOT for one record named "
        "by its code: for a BOQ (BOQH-...) or its line items use boq_summary, "
        "for a BOQ line's budget or budget items (BOQI-...) use "
        "budget_status, and for a catalogue item use search_catalogue_items. "
        "They are NOT record counts either: for how many items, stock "
        "transfers, material issues or requisitions there are, use "
        "list_items, list_stock_transfers, list_material_issues or "
        "list_requisitions, which give the same total as the list screen. "
        "They are NOT ledger totals: for total assets, liabilities, equity, "
        "income, expenses or profit, one account's balance, or which "
        "supplier is owed the most, use query_ledger."
    ),
    summary='Look up a governed ERP finance, inventory or procurement dataset',
    # It reads ERP. Left unset this defaulted to 'hrm', so an ERP outage on
    # this tool was reported to the user as HRM not responding.
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'dataset': {
                'type': 'string',
                'enum': list(_DATASETS.keys()),
                'description': 'Which ERP dataset to look up.',
            },
            'warehouse': {
                'type': 'string',
                'description': (
                    'One warehouse, by its code or name exactly as the user '
                    'said it (e.g. "JS.R"). Only for the inventory_* '
                    'datasets, and only when the user named a warehouse.'
                ),
            },
            'company': COMPANY_ARGUMENT,
        },
        'required': ['dataset'],
    },
    handler=query_erp_dataset,
    # The union of every dataset's own permission (see `_REQUIRES`), 'any' so
    # the tool is offered to anyone who can see at least one -- the
    # per-dataset gate that actually matters runs inside the handler. The
    # two work-queue GRANTS tuples are each ANY-of-ten on their own side, so
    # only one representative pair from each is added here (the tool being
    # offered is a superset check; the handler's own `_REQUIRES` is exact).
    requires=(('accounting-reports', 'view'), ('cash-management', 'view'),
              ('project-reports', 'view'), ('stock-analytics', 'view'),
              ('procurement-reports', 'view'),
              ('manage-meterials-received', 'create'),
              ('purchase-order', 'submit')),
    requires_mode='any',
    scope=Scope.COMPANY,
    triggers=('finance alerts', 'accounting alerts', 'risk alerts',
              'finance risk', 'accounting issues', 'cash flow',
              'cash position', 'cash forecast', 'profit margin',
              'gross margin', 'net margin', 'accounts payable',
              'accounts receivable', 'payables ageing', 'budget variance',
              'inventory attention', 'stock issues', 'stock position',
              'inventory value', 'stock movement', 'inventory turnover',
              'goods on order', 'inbound shipments', 'inventory work',
              'inventory tasks', 'procurement pipeline', 'procurement trend',
              'procurement attention', 'procurement work', 'procurement tasks',
              'price movers', 'item price trend', 'supplier payables'),
    phrases=('finance alerts', 'finance risk alerts', 'accounting alerts',
             'what needs attention in accounting', 'accounting issues',
             'finance issues', 'what needs attention in finance',
             'cash flow statement', 'cash flow trend', 'cash position',
             'bank balances', 'how much cash do we have', 'cash forecast',
             'projected cash', 'will we run out of cash', 'profit margins',
             'gross margin', 'net margin', 'what did we spend on',
             'payables ageing', 'accounts payable', 'what do we owe',
             'accounts receivable', 'who owes us money', 'budget variance',
             'over budget', 'budget vs actual',
             'what needs attention in stock', 'stock issues',
             'inventory attention', 'stock position', 'inventory value',
             'how much stock do we have', 'stock movement',
             'inventory turnover', 'what did we consume',
             'stock movement trend', 'inventory trend over time',
             'goods on order', 'inbound shipments',
             'what deliveries are overdue', 'my inventory tasks',
             'inventory work queue', 'what do I need to do in inventory',
             'procurement pipeline', 'purchase order summary',
             'procurement overview', 'procurement trend',
             'purchasing trend over time', 'what needs attention in procurement',
             'purchasing issues', 'procurement attention', 'my procurement tasks',
             'procurement work queue', 'what do I need to do in procurement',
             'price movers', 'item price trend', 'what got more expensive',
             'supplier payables', 'accounts payable by vendor'),
))
