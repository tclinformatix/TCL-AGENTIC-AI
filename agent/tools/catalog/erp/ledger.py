"""Ledger questions answered with a verdict: `query_ledger`.

"Which supplier do we owe the most?", "total assets and liabilities last
year", "expenses on 3 March", "the balance of trade payables". Four views over
ERP's `analytics.finance.ledger` providers, which read the same functions the
reports hub's Balance Sheet and Income Statement are built from -- so a figure
quoted here is the figure on the page behind it.

A separate tool from `.analytics.query_erp_dataset`, not four more datasets on
it. That one sends no dates and its description is already four thousand
characters; these are all *about* a date, an account or a party, and their
phrases ("what do we owe") sit right beside its own.

**Nothing here is arithmetic.** ERP ranks, totals and works out every share and
percentage; this module turns what came back into sentences and a table. The
verdict line is composed in Python for the same reason: a model asked to pick
the largest row and work out its share will, often enough to matter, pick a
plausible one -- and a sentence built here is one the grounding check can hold
the reply to.

**A year is a fiscal year.** "This year" on a ledger means the books' year, and
only ERP knows when that starts, so a year-sized period is sent as
`fy=current|previous|<end year>` and never as dates
(:func:`agent.intent.periods.fiscal_selector`). The reply states the dates ERP
used.
"""
import logging
from datetime import date

from agent.intent import periods
from service_gateway.client import ServiceError

from ...registry import Scope, ToolSpec, register_tool
from ...results import denied, empty, invalid, layout, ok, unavailable
from .._company import COMPANY_ARGUMENT
from .._erp_http import get
from .._erp_http import money as _money
from .._erp_http import number
from ._scope import (
    CompanyAmbiguous, CompanyUnavailable, companies_for, company_problem,
    resolve_company,
)
from .analytics import _erp_refusal

logger = logging.getLogger('nexora_ai.agent')

#: The one ERP permission every view needs -- `LedgerProvider.requires`.
REQUIRES = (('accounting-reports', 'view'),)

#: View the model names -> the dataset key ERP's `ai_access` accepts.
_VIEWS = {
    'position': 'finance.position',
    'performance': 'finance.performance',
    'account_balance': 'finance.account_balance',
    'party_balances': 'finance.party_balances',
}

_LABELS = {
    'position': 'The financial position',
    'performance': 'Income and expenses',
    'account_balance': 'The account balance',
    'party_balances': 'Party balances',
}

_PERIODS = periods.KINDS | periods.FISCAL_KINDS

#: This tool's comparison names -> ERP's `comparative` values.
_COMPARE = {
    'previous_period': 'prior_period',
    'same_period_last_year': 'prior_year',
}

_PARTY_TYPES = ('supplier', 'customer', 'employee', 'project')

#: Rows a reply lists. More than this and a 3B model starts dropping them.
_ROWS = 8

_NOTE = (
    'Every figure above was worked out by ERP. State them exactly as given: '
    'do not add, subtract, re-rank or work out a percentage yourself.'
)


# ---------------------------------------------------------------------------
# small formatting helpers


def _day(value):
    """`2026-03-31` as `31 Mar 2026`; anything unparseable as it came."""
    try:
        parsed = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return str(value or '')
    return f'{parsed.day} {parsed:%b %Y}'


def _pct(value):
    return '' if value is None else f'{float(value):.1f}%'


def _with_share(amount, share):
    """`1,000.00 (66.7%)`, or just the amount when ERP gave no share.

    ERP gives none when the total it would be a share OF is zero or negative
    -- a payables account in net debit, say -- and `(-12.0%)` or `()` after a
    figure is worse than nothing after it.
    """
    return f'{_money(amount)} ({_pct(share)})' if share is not None else _money(amount)


def _signed(value):
    """A change with its sign: `+1,200.00`, `-300.00`."""
    amount = number(value)
    if amount is None:
        return '—'
    return f"{'+' if amount > 0 else ''}{_money(amount)}"


def _account(row):
    code, name = row.get('code'), row.get('name') or row.get('label') or ''
    return f'{code} {name}'.strip() if code else name


def _short_year(label):
    """`FY2026 (1 Jul 2025 – 30 Jun 2026)` -> `FY2026`."""
    return (label or '').split(' (')[0]


def _span(window):
    start, end = window.get('from'), window.get('to')
    if not start:
        return f'up to {_day(end)}'
    if start == end:
        return _day(start)
    return f'{_day(start)} – {_day(end)}'


def _basis(data, *extra):
    parts = ['ledger, posted vouchers', f"{data.get('chart') or 'Mother COA'} chart"]
    return 'Basis: ' + ', '.join(parts + [part for part in extra if part]) + '.'


# ---------------------------------------------------------------------------
# position


def _format_position(data):
    as_of = _day(data.get('as_of'))
    year = _short_year(data.get('fiscal_year'))
    profit_label = (f'profit for {year} to that date' if year
                    else 'profit for the period' if data.get('period_start')
                    else 'result since the ledger opened')

    text = (
        f"As at {as_of}: total assets {_money(data.get('assets'))}, total "
        f"liabilities {_money(data.get('liabilities'))}, total equity "
        f"{_money(data.get('equity_total'))} (posted equity "
        f"{_money(data.get('equity_posted'))}, retained earnings brought forward "
        f"{_money(data.get('retained_brought_forward'))}, {profit_label} "
        f"{_money(data.get('profit_for_period'))})."
    )
    verdict = []
    if (number(data.get('liabilities')) or 0) < 0:
        # Seen on a real ledger: suppliers paid ahead of their bills put the
        # whole liabilities side in debit. "Liabilities fund -380% of assets"
        # is arithmetic, and not a sentence.
        verdict.append('Total liabilities are NEGATIVE: the liability accounts '
                       'are in net debit.')
    elif data.get('liabilities_to_assets') is not None:
        verdict.append(f"Liabilities fund {_pct(data['liabilities_to_assets'])} of assets.")
    if data.get('negative_equity'):
        verdict.append('Equity is NEGATIVE: liabilities exceed assets.')
    if data.get('balances'):
        verdict.append('The balance sheet balances.')
    else:
        difference = number(data.get('difference')) or 0
        verdict.append(
            f"The balance sheet does NOT balance: assets are "
            f"{_money(abs(difference))} {'more' if difference > 0 else 'less'} than "
            f"liabilities plus equity.")
    text += '\n' + ' '.join(verdict)

    rows = []
    for section, key, limit in (('Assets', 'top_assets', 3),
                                ('Liabilities', 'top_liabilities', 3),
                                ('Equity', 'top_equity', 2)):
        found = (data.get(key) or [])[:limit]
        if found:
            text += f"\nLargest {section.lower()}: " + '; '.join(
                f"{_account(row)} {_with_share(row.get('value'), row.get('share'))}"
                for row in found) + '.'
        rows += [[section, _account(row), _money(row.get('value')), _pct(row.get('share'))]
                 for row in found]
    text += '\n' + _basis(data)

    display = layout(
        title=f'Financial position as at {as_of}',
        facts=[('Total assets', _money(data.get('assets'))),
               ('Total liabilities', _money(data.get('liabilities'))),
               ('Total equity', _money(data.get('equity_total'))),
               ('Liabilities to assets', _pct(data.get('liabilities_to_assets'))),
               ('Difference', _money(data.get('difference')))],
        columns=('Section', 'Account', 'Balance', 'Share of section'),
        align=('', '', 'right', 'right'),
        rows=rows,
        notes=[_basis(data)],
    )
    return text, display


# ---------------------------------------------------------------------------
# performance


def _change_clause(label, change):
    verb = 'are' if label.endswith('s') else 'is'
    direction = change.get('direction')
    if direction == 'flat':
        return f'{label} {verb} unchanged'
    clause = f"{label} {verb} {direction} {_money(abs(number(change.get('amount')) or 0))}"
    if change.get('pct') is not None:
        clause += f" ({float(change['pct']):+.1f}%)"
    return clause


def _format_performance(data):
    window = data.get('window') or {}
    year = _short_year(data.get('fiscal_year'))
    if year:
        heading = f"{year}{' to date' if data.get('to_date') else ''} ({_span(window)})"
    else:
        heading = _span(window)

    result = (f"a LOSS of {_money(abs(number(data.get('profit')) or 0))}"
              if data.get('loss') else f"profit {_money(data.get('profit'))}")
    text = (f"{heading}: income {_money(data.get('income'))}, expenses "
            f"{_money(data.get('expenses'))}, {result}")
    if data.get('loss'):
        # No margin on a loss: against a sliver of income it reads -26,951%.
        text += '.' if number(data.get('income')) else ' (there was no income).'
    elif data.get('margin') is not None:
        text += f" (margin {_pct(data['margin'])})."
    else:
        text += ' (no margin: there was no income).'

    comparison = data.get('comparison')
    if comparison:
        change = data.get('change') or {}
        against = ('the same period last year' if comparison.get('mode') == 'prior_year'
                   else 'the previous period')
        text += (
            f"\nAgainst {against} ({_span(comparison)}, profit "
            f"{_money(comparison.get('profit'))}): "
            + '; '.join(_change_clause(label, change.get(key) or {})
                        for label, key in (('profit', 'profit'), ('income', 'income'),
                                           ('expenses', 'expenses')))
            + '.')

    rows = []
    for section, key, noun in (('Expenses', 'top_expenses', 'expense'),
                               ('Income', 'top_revenue', 'income')):
        found = (data.get(key) or [])[:_ROWS // 2]
        if found:
            first = found[0]
            text += f"\nLargest {noun} account: {_account(first)} {_money(first.get('value'))}"
            text += (f" ({_pct(first['share'])} of {section.lower()})."
                     if first.get('share') is not None else '.')
        rows += [[section, _account(row), _money(row.get('value')), _pct(row.get('share'))]
                 for row in found]

    movers = (data.get('top_changes') or [])[:3]
    if movers:
        text += '\nBiggest movers: ' + '; '.join(
            f"{_account(row)} {_signed(row.get('change'))}" for row in movers) + '.'
    text += '\n' + _basis(data, 'movement within the window')

    facts = [('Income', _money(data.get('income'))),
             ('Expenses', _money(data.get('expenses'))),
             ('Profit', _money(data.get('profit'))),
             ('Margin', _pct(data.get('margin')))]
    if comparison:
        facts.append(('Profit, comparison period', _money(comparison.get('profit'))))
    display = layout(
        title=f'Income and expenses, {heading}',
        facts=facts,
        columns=('Section', 'Account', 'Amount', 'Share of section'),
        align=('', '', 'right', 'right'),
        rows=rows,
        notes=[_basis(data, 'movement within the window')],
    )
    return text, display


# ---------------------------------------------------------------------------
# one account


def _format_account_balance(data):
    account = data.get('account') or {}
    name = _account(account)
    window = data.get('window') or {}
    children = (data.get('children') or [])[:_ROWS]

    if data.get('statement') == 'profit_loss':
        # Nothing closes a year in this ledger, so an income or expense
        # account's closing balance runs from the day the books opened. The
        # figure for the window is its movement.
        text = (
            f"{name}: {_money(data.get('movement'))} for {_span(window)} (debits "
            f"{_money(data.get('debit'))}, credits {_money(data.get('credit'))}). "
            f"Cumulative since the ledger opened: {_money(data.get('closing'))}."
        )
        headline = ('Movement in the period', _money(data.get('movement')))
    else:
        opening_on = f" on {_day(window['from'])}" if window.get('from') else ''
        text = (
            f"{name} closed at {_money(data.get('closing'))} on "
            f"{_day(data.get('as_of'))}. Opening {_money(data.get('opening'))}"
            f"{opening_on}, debits {_money(data.get('debit'))}, credits "
            f"{_money(data.get('credit'))}, net movement {_signed(data.get('movement'))}."
        )
        headline = ('Closing balance', _money(data.get('closing')))

    if data.get('contrary'):
        normal = (data.get('normal_side') or '').lower()
        other = 'credit' if normal == 'debit' else 'debit'
        text += (f"\nThis is a {other} balance on an account that normally holds a "
                 f"{normal} -- the wrong side for its type.")
    if children:
        text += '\nLargest accounts under it: ' + '; '.join(
            f"{_account(row)} {_money(row.get('closing'))}"
            + (f" ({_pct(row['share'])})" if row.get('share') is not None else '')
            for row in children) + '.'
        if (data.get('child_count') or 0) > len(children):
            text += f" ({data['child_count']} accounts under it in all.)"
    text += '\n' + _basis(data, f"account path {account.get('path')}" if account.get('path') else '')

    display = layout(
        title=name,
        facts=[headline,
               ('Opening', _money(data.get('opening'))),
               ('Debits', _money(data.get('debit'))),
               ('Credits', _money(data.get('credit'))),
               ('Period', _span(window))],
        columns=('Account', 'Closing balance', 'Share'),
        align=('', 'right', 'right'),
        rows=[[_account(row), _money(row.get('closing')), _pct(row.get('share'))]
              for row in children],
        total=data.get('child_count') if children else None,
        notes=[_basis(data)],
    )
    return text, display


# ---------------------------------------------------------------------------
# parties


def _party_words(data):
    """`(noun, plural, control, relation)` for the kind of party asked about."""
    noun = (data.get('entity_type') or 'supplier').lower()
    receivable = data.get('meaning') == 'owed_by_party'
    control = {'supplier': 'accounts payable',
               'customer': 'accounts receivable'}.get(noun, f'{noun} balances')
    return noun, f'{noun}s', control, ('owed by' if receivable else 'owed to')


def _party_basis(data):
    accounts = ', '.join(_account(row) for row in data.get('control_accounts') or [])
    how = (f'control account {accounts}' if accounts
           else 'every balance-sheet line tagged to the party')
    return _basis(data, how, f"as at {_day(data.get('as_of'))}")


def _party_caveats(data, top_value):
    noun, plural, control, _ = _party_words(data)
    caveats = []

    untagged = number(data.get('untagged_amount')) or 0
    if untagged < 0:
        caveats.append(
            f"Postings not tagged to any {noun} net to {_money(abs(untagged))} on the "
            f"wrong side of {control}.")
    elif untagged:
        share = f" ({_pct(data['untagged_share'])})" if data.get('untagged_share') is not None else ''
        line = f"{_money(untagged)}{share} of {control} is not tagged to any {noun}"
        if top_value is not None and untagged > top_value:
            line += (f" -- more than the largest {noun} holds, so the ranking may "
                     f"be missing whoever that belongs to")
        caveats.append(line + '.')

    if data.get('contrary_count'):
        side = 'credit' if data.get('meaning') == 'owed_by_party' else 'debit'
        what = 'advances or overpayments' if side == 'debit' else 'receipts in advance'
        caveats.append(
            f"{data['contrary_count']} {noun if data['contrary_count'] == 1 else plural} "
            f"{'is' if data['contrary_count'] == 1 else 'are'} in {side} by "
            f"{_money(abs(number(data.get('contrary_total')) or 0))} in total "
            f"({what}), listed apart from the ranking.")

    if data.get('excluded_bill_count'):
        accounts = ', '.join(_account(row) for row in data.get('excluded_ap_accounts') or [])
        caveats.append(
            f"{data['excluded_bill_count']} vendor bill(s) were posted to other payables "
            f"accounts ({accounts}) and are NOT in these figures.")

    if data.get('grir_available'):
        caveats.append(
            f"Goods received but not yet invoiced: {_money(data.get('grir_total'))} "
            f"in total, not included above.")
    elif data.get('grir_reason'):
        caveats.append(data['grir_reason'])
    return caveats


def _format_one_party(data):
    noun, _, control, relation = _party_words(data)
    party = data.get('party') or {}
    name = f"{party.get('name')} ({party['code']})" if party.get('code') else party.get('name')
    balance = number(data.get('party_balance')) or 0
    as_of = _day(data.get('as_of'))

    if balance > 0:
        text = f"{name}: {_money(balance)} {relation} them as at {as_of}"
        if data.get('party_share') is not None:
            text += f", {_pct(data['party_share'])} of {control} ({_money(data.get('total'))})"
        if data.get('party_rank'):
            text += f"; ranked {data['party_rank']} of {data.get('party_count')} by balance"
        text += '.'
    elif balance < 0:
        text = (f"{name} is on the wrong side by {_money(abs(balance))} as at {as_of}: "
                f"an advance or overpayment, not an amount {relation} them.")
    else:
        text = f"Nothing is {relation} {name} on the ledger as at {as_of}."

    row = (data.get('rows') or [{}])[0]
    if data.get('grir_available') and row.get('grir') is not None:
        text += (f"\nGoods received from them but not yet invoiced: "
                 f"{_money(row.get('grir'))}, not included above.")
    text += '\n' + _party_basis(data)

    display = layout(
        title=f'{name}, ledger balance',
        facts=[('Balance', _money(data.get('party_balance'))),
               (f'Share of {control}', _pct(data.get('party_share'))),
               ('Rank', data.get('party_rank')),
               ('As at', as_of)],
        notes=[_party_basis(data)],
    )
    return text, display


def _format_party_balances(data):
    if data.get('party'):
        return _format_one_party(data)

    noun, plural, control, relation = _party_words(data)
    rows = (data.get('rows') or [])[:_ROWS]
    top = data.get('top') or {}
    as_of = _day(data.get('as_of'))
    caveats = _party_caveats(data, number(top.get('value')) if top else None)

    if not top:
        total = number(data.get('total')) or 0
        if not total and not caveats:
            return None
        text = (f"No {noun} has a balance {relation} them on the ledger as at {as_of}. "
                f"The {control} balance is {_money(total)}.")
    else:
        kind = 'liability' if relation == 'owed to' else 'balance'
        text = f"Largest {noun} {kind}: {top.get('label')} ({_money(top.get('value'))})"
        if top.get('share') is not None:
            text += (f", {_pct(top['share'])} of {control} "
                     f"({_money(data.get('total'))}) as at {as_of}.")
        else:
            # The control account as a whole is on the wrong side, so there is
            # no total for a share to be a share of.
            wrong = 'credit' if relation == 'owed by' else 'debit'
            text += (f" as at {as_of}. {control.capitalize()} as a whole is in net "
                     f"{wrong.upper()} by {_money(abs(number(data.get('total')) or 0))}, "
                     f"so no share of it is given.")
        if data.get('concentration_top3_share') is not None and len(rows) > 3:
            text += f" The three largest hold {_pct(data['concentration_top3_share'])}."
        text += '\n' + '\n'.join(
            f"- {row.get('label')}: {_with_share(row.get('value'), row.get('share'))}"
            for row in rows)
        if (data.get('party_count') or 0) > len(rows):
            text += f"\n({data['party_count']} {plural} with a balance in all.)"

    if caveats:
        text += '\n' + '\n'.join(caveats)
    text += '\n' + _party_basis(data)
    if noun == 'supplier':
        text += ' For overdue or aged bills, ask for payables ageing.'

    columns, align = [noun.capitalize(), 'Balance', 'Share'], ['', 'right', 'right']
    table = [[row.get('label'), _money(row.get('value')), _pct(row.get('share'))]
             for row in rows]
    if data.get('grir_available'):
        columns.append('Received, not invoiced')
        align.append('right')
        for cells, row in zip(table, rows):
            cells.append(_money(row.get('grir')))
    display = layout(
        title=f'{noun.capitalize()} balances as at {as_of}',
        facts=[(control.capitalize(), _money(data.get('total'))),
               (f'{plural.capitalize()} with a balance', data.get('party_count')),
               ('Not tagged', _money(data.get('untagged_amount')))],
        columns=columns, align=align, rows=table,
        notes=caveats + [_party_basis(data)],
    )
    return text, display


_FORMATTERS = {
    'position': _format_position,
    'performance': _format_performance,
    'account_balance': _format_account_balance,
    'party_balances': _format_party_balances,
}


# ---------------------------------------------------------------------------
# arguments -> ERP parameters


class _BadArgument(Exception):
    pass


def _iso(arguments, name):
    value = arguments.get(name)
    if isinstance(value, str):
        value = value.strip()
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise _BadArgument(f"'{name}' must be a date written YYYY-MM-DD.")


def _window_params(arguments, view, today):
    """
    The date parameters for one view, most specific argument first: a single
    `date`, then `date_from`/`date_to`, then `fiscal_year`, then `period`.

    A position and a party ranking are as at ONE date, so a range becomes its
    last day. A year-sized period is never turned into dates here -- see
    :func:`agent.intent.periods.fiscal_selector`.
    """
    at_a_date = view in ('position', 'party_balances')

    def ranged(start, end):
        if at_a_date:
            return {'as_of': min(end, today).isoformat()}
        return {'date_from': start.isoformat(), 'date_to': end.isoformat()}

    day = _iso(arguments, 'date')
    if day:
        return {'as_of': day.isoformat()} if at_a_date else ranged(day, day)

    start, end = _iso(arguments, 'date_from'), _iso(arguments, 'date_to')
    if start or end:
        if not (start and end):
            if at_a_date:
                return {'as_of': (end or start).isoformat()}
            raise _BadArgument("Give both 'date_from' and 'date_to', or neither.")
        if start > end:
            start, end = end, start
        return ranged(start, end) if not at_a_date else {'as_of': end.isoformat()}

    fiscal_year = arguments.get('fiscal_year')
    if fiscal_year not in (None, ''):
        try:
            fiscal_year = int(fiscal_year)
        except (TypeError, ValueError):
            raise _BadArgument("'fiscal_year' must be the year it ends in, such as 2026.")
        if not 1990 <= fiscal_year <= 2200:
            raise _BadArgument("'fiscal_year' must be the year it ends in, such as 2026.")
        return {'fy': str(fiscal_year)}

    kind = arguments.get('period')
    if not kind:
        return {}
    if kind not in _PERIODS:
        raise _BadArgument(
            f"{kind!r} is not a period this can use. Periods available: "
            f"{', '.join(sorted(_PERIODS))}.")
    selector = periods.fiscal_selector(kind)
    if selector:
        return {'fy': selector}
    resolved = periods.resolve(kind, today)
    # A period still running stops at today, so "this month against last" is
    # compared over the days that have actually happened.
    return ranged(resolved.start, min(resolved.end, today))


def _params(arguments, view, today):
    params = {'dataset': _VIEWS[view], **_window_params(arguments, view, today)}

    chart = (arguments.get('chart') or '').strip()
    if chart:
        params['coa_entity'] = chart

    if view == 'performance':
        compare = arguments.get('compare')
        if compare:
            if compare not in _COMPARE:
                raise _BadArgument(
                    f"{compare!r} is not a comparison this can make. Available: "
                    f"{', '.join(sorted(_COMPARE))}.")
            params['comparative'] = _COMPARE[compare]

    if view == 'account_balance':
        account = (arguments.get('account') or '').strip()
        if not account:
            raise _BadArgument(
                "An account balance needs 'account': the account's code or name, "
                "as the user said it. Ask the user which account they mean.")
        params['account'] = account

    if view == 'party_balances':
        party_type = (arguments.get('party_type') or 'supplier').strip().lower()
        if party_type not in _PARTY_TYPES:
            raise _BadArgument(
                f"{party_type!r} is not a kind of party this can rank. Available: "
                f"{', '.join(_PARTY_TYPES)}.")
        params['entity_type'] = party_type.upper()
        party = (arguments.get('party') or '').strip()
        if party:
            params['party'] = party
        if arguments.get('include_grir') in (True, 'true', 'True', 1):
            params['include_grir'] = 'true'
    return params


def _candidates(data):
    """`12 Receivables (under Assets); 21 Payables (under Liabilities)`.

    The parent, not the whole path: eight five-level paths is twelve hundred
    characters of "Current Liability / Current Liability", and what tells two
    accounts of the same name apart is the head each one sits under.
    """
    def one(entry):
        parents = [part for part in (entry.get('path') or '').split(' / ')][:-1]
        return ' '.join(str(part) for part in (
            entry.get('code'), entry.get('name'),
            f'(under {parents[-1]})' if parents else '') if part)

    return '; '.join(one(entry) for entry in data.get('candidates') or [])


# ---------------------------------------------------------------------------
# the tool


def query_ledger(arguments, context):
    view = arguments.get('view')
    if view not in _VIEWS:
        return invalid(
            f"{view!r} is not a view this can give. Views available: "
            f"{', '.join(_VIEWS)}.")
    label = _LABELS[view]

    if context.access is not None and not context.access.has_any(REQUIRES):
        return denied(
            f"{label} needs a permission you don't hold.",
            missing_permissions=tuple(f'{f}:{a}' for f, a in REQUIRES),
        )

    try:
        params = _params(arguments, view, date.today())
    except _BadArgument as exc:
        return invalid(str(exc))

    # Their own company unless they named another -- the same resolution as
    # `query_erp_dataset`, against ERP's own company list.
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
        # The company list could not be read. Ask anyway, unscoped: ERP answers
        # a single-company caller and tells a multi-company one to choose.
        pass

    try:
        payload = get('/api/ai-access/query/', context, params)
    except ServiceError as exc:
        if exc.status_code == 400:
            # ERP read the request and said what was wrong with it -- a chart
            # of accounts it does not know, with the ones it does. That is a
            # question for the user, not an outage.
            return empty(
                str(exc.message),
                note='Ask the user to choose from what ERP listed. Do not choose for them.')
        logger.warning("query_ledger(%s) failed: %s", view, exc)
        return unavailable(
            "ERP could not be reached for this, so it could not be looked up.")
    except Exception:
        logger.warning("query_ledger(%s) failed", view)
        return unavailable(
            "ERP could not be reached for this, so it could not be looked up.")

    data = (payload or {}).get('data') or {}

    # Several accounts or parties fit what was said. Never pick one: the wrong
    # supplier's balance, stated confidently, is worse than a question.
    if data.get('ambiguous'):
        what = 'account' if view == 'account_balance' else 'one'
        more = ''
        if (data.get('candidate_count') or 0) > len(data.get('candidates') or []):
            more = f" ({data['candidate_count']} match in all; be more specific.)"
        return empty(
            f"Which {what} do you mean: {_candidates(data)}?{more}",
            note='Ask the user to pick one of these. Do not pick for them.')

    refusal = _erp_refusal(data, label)
    if refusal is not None:
        return refusal

    formatted = _FORMATTERS[view](data)
    if formatted is None:
        return empty(f"No {label.lower()} on the ledger for that.")

    text, display = formatted
    return ok(text, data=data, display=display,
              note=f'{_NOTE} {covering}'.strip())


register_tool(ToolSpec(
    name='query_ledger',
    description=(
        "Answer an accounting question from the general ledger, with the "
        "figures already totalled and ranked. view=position: total assets, "
        "liabilities and equity as at a date, and whether the balance sheet "
        "balances ('total assets', 'what are our liabilities', 'equity last "
        "year', 'balance sheet totals'). view=performance: income, expenses, "
        "profit and margin for a year, a period or one day, optionally "
        "against the previous period or the same period last year ('income "
        "and expenses this year', 'profit last month', 'expenses on 3 March', "
        "'profit this year vs last year'). view=account_balance: the balance "
        "of one account or ledger head, named in `account` by code or name "
        "('balance of trade payables', 'what is in account 2101', 'ledger "
        "balance of cash at bank'). view=party_balances: balances per "
        "supplier, customer, employee or project from the ledger, largest "
        "first ('which supplier has the biggest liability', 'who do we owe "
        "the most', 'how much do we owe Acme' -- put the name in `party`). "
        "Say when with ONE of: `period`, `fiscal_year`, `date`, or "
        "`date_from` with `date_to`; leave them all out for the current "
        "fiscal year to date. A year here is the company's FISCAL year. "
        "For overdue or aged supplier bills use query_erp_dataset "
        "finance_ap_ageing instead."
    ),
    summary='Ledger totals, account balances and who is owed the most',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'view': {
                'type': 'string',
                'enum': list(_VIEWS),
                'description': 'Which ledger answer to give.',
            },
            'period': {
                'type': 'string',
                'enum': sorted(_PERIODS),
                'description': (
                    'A period the user named in words. this_year and last_year '
                    'mean the fiscal year.'),
            },
            'fiscal_year': {
                'type': 'integer',
                'description': (
                    'A fiscal year the user named by number: the year it ENDS '
                    'in (FY2026, "fiscal 2025-26" -> 2026).'),
            },
            'date': {
                'type': 'string',
                'description': 'One day, YYYY-MM-DD, when the user named a single date.',
            },
            'date_from': {
                'type': 'string',
                'description': 'Start of a range, YYYY-MM-DD. Needs date_to.',
            },
            'date_to': {
                'type': 'string',
                'description': 'End of a range, YYYY-MM-DD. Needs date_from.',
            },
            'account': {
                'type': 'string',
                'description': (
                    "For account_balance: the account's code or name exactly as "
                    "the user said it."),
            },
            'party': {
                'type': 'string',
                'description': (
                    'For party_balances: one supplier, customer, employee or '
                    'project, by name or code as the user said it. Leave out to '
                    'rank all of them.'),
            },
            'party_type': {
                'type': 'string',
                'enum': list(_PARTY_TYPES),
                'description': 'For party_balances: the kind of party. Default supplier.',
            },
            'compare': {
                'type': 'string',
                'enum': sorted(_COMPARE),
                'description': 'For performance: what to compare the period against.',
            },
            'chart': {
                'type': 'string',
                'description': (
                    'A branch, project or sister-concern chart of accounts, by '
                    'name, ONLY when the user named one. Leave out otherwise.'),
            },
            'include_grir': {
                'type': 'boolean',
                'description': (
                    'For supplier party_balances: also show goods received but '
                    'not yet invoiced.'),
            },
            'company': COMPANY_ARGUMENT,
        },
        'required': ['view'],
    },
    handler=query_ledger,
    requires=REQUIRES,
    scope=Scope.COMPANY,
    # No bare 'income' or 'expenses' here: "income tax this month" and "my
    # expense claim" are payroll questions, and a single-word trigger put this
    # tool in front of them. Those two words are matched as phrases instead.
    triggers=('assets', 'liabilities', 'liability', 'equity', 'ledger',
              'profit', 'payables', 'receivables', 'creditors', 'debtors'),
    phrases=('total assets', 'total liabilities', 'total liability',
             'total equity', 'assets and liabilities',
             'liabilities and equity', 'balance sheet', 'financial position',
             'profit and loss', 'income statement', 'income and expense',
             'income and expenditure', 'total income', 'total expense',
             'our income', 'our expenses', 'our profit', 'income this',
             'income last', 'income for', 'expenses this', 'expenses last',
             'expenses for', 'expenses on', 'net profit', 'profit this',
             'profit last', 'profit for', 'account balance', 'ledger balance',
             'balance of', 'biggest liability', 'largest liability',
             'highest liability', 'owe the most', 'which supplier',
             'how much do we owe', 'supplier balance', 'payables balance',
             'receivables balance', 'subsidiary ledger',
             'sub ledger', 'sub-ledger'),
))
