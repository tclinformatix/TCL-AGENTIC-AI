"""Building a budget for a BOQ line, and saying whether it fits.

The flow the user asked for: point at a BOQ item, get a costed breakdown inside
its rate, and -- when it does not fit -- be told *what* is stopping it rather
than just that it does not.

Two phases like every write tool, but the first phase does real work: the
preview decomposes, resolves, prices and totals, and puts the finished budget
on a card. That is deliberate. A confirmation is only worth reading if it says
what will happen, and "this will cost 15,291,265 against a BOQ line of
21,542,314, mostly cement and stone chips at last-purchase prices" is a
decision somebody can actually make. A card saying "create a budget?" is not.

Nothing is written until the click. The preview reads ERP and calls the model;
`agent.tools.executor` marks a preview's result non-mutating precisely so this
cannot read as a completed write.
"""
import logging
import re

from agent import links
from agent.interactions import (ON_SCREEN, Fact, Interaction, Kind, Option,
                                Stage, Variant)

from ...registry import Confirm, Scope, ToolSpec, register_tool
from ...results import invalid, ok, proposed, unavailable
from .._erp_http import body, get, money, number, quantity as qty_text
from ._scope import CompanyAmbiguous, CompanyUnavailable, company_problem, resolve_company

logger = logging.getLogger('nexora_ai.agent')

LINES = ('/api/project-management/boq-management/boq-header-line-items/'
         'fetch-company-boq-header-line-items/')

#: ERP generates both, they differ by one letter, and they are not
#: interchangeable: ``BOQH-PB2-0926-0005`` is a Bill of Quantities and
#: ``BOQI-PB2-0926-0006`` is one line on it. See
#: ``project_management/boq_management/models.py`` -- ``BOQHeader.save`` and
#: ``BOQHeaderLineItem.save`` build them.
HEADER_CODE = re.compile(r'^\s*BOQH[-\s]', re.IGNORECASE)
LINE_CODE = re.compile(r'^\s*BOQI[-\s]', re.IGNORECASE)

#: How many lines a "which one did you mean?" card offers before it stops being
#: a choice and starts being the BOQ.
CHOICE_LIMIT = 12


def _same(left, right):
    """Two ways of writing the same name. Case and spacing only."""
    return ' '.join(str(left or '').split()).casefold() == \
           ' '.join(str(right or '').split()).casefold()


def _identify(boq_code, reference):
    """Sort what the model gave us into (header code, line code, free text).

    Neither parameter can be trusted to hold what its name says. A model that
    has just been told a BOQ is ``BOQH-2609-0005`` and a line is
    ``BOQI-PB2-0926-0006`` will put either into either slot, and the cost of
    guessing wrong is silent: a line code sent as ``boq_header_code`` filters
    for a BOQ that does not exist, ERP returns nothing, and the user is told
    their item was not found. That is what happened to BOQI-PB2-0926-0006 --
    four times in one conversation, to a line that was sitting there all along.

    So the codes are sorted by their own prefix rather than by which argument
    carried them, and anything that is not a code is treated as words: a client
    reference like ``RHD 05/01/03(i)``, an item name, or a description.
    """
    header = line = text = ''
    for value in (boq_code, reference):
        value = str(value or '').strip()
        if not value:
            continue
        if LINE_CODE.match(value):
            line = line or value
        elif HEADER_CODE.match(value):
            header = header or value
        else:
            text = text or value
    return header, line, text


def _pick(found, line_code, text):
    """One line, or the candidates to ask about. Matching is exact, never fuzzy.

    ERP's search is ``icontains`` across six fields, so it is a net, not an
    answer -- searching ``PWD 09.3`` also returns ``PWD 09.31``. The narrowing
    is done here, field by field, and only an exact match wins. Everything else
    becomes a question.
    """
    if line_code:
        exact = [row for row in found if _same(row.get('code'), line_code)]
        if len(exact) == 1:
            return exact[0], ()
        if exact:
            found = exact

    if text:
        # In order of how specifically each field identifies a line. The client
        # reference is first because it is what a BOQ document prints beside
        # every row, and therefore what a user reads back.
        for field in ('code', 'reference_to_client_BOQ', 'item_name', 'description'):
            exact = [row for row in found if _same(row.get(field), text)]
            if len(exact) == 1:
                return exact[0], ()
            if exact:
                return None, tuple(exact)

    if len(found) == 1:
        return found[0], ()
    return None, tuple(found)


def _label(row):
    """One line, as a person would recognise it on a button."""
    reference = str(row.get('reference_to_client_BOQ') or '').strip()
    name = str(row.get('item_name') or row.get('description') or '').strip()
    code = str(row.get('code') or '').strip()
    shown = f'{reference} — {name}' if reference else name
    return (shown[:70] or code or 'Unnamed line')


def _which_one(candidates, arguments, company_id):
    """The "which line?" card.

    Deliberately a card and not a sentence. The sentence version listed client
    references and asked the user to type one back -- and then could not find
    what it had just listed, because ERP's line search did not cover that
    field. Two round trips to arrive nowhere. An option carries the line's own
    ERP code, which is unique and which the next pass matches exactly, so
    answering this cannot fail to resolve.
    """
    shown = candidates[:CHOICE_LIMIT]
    more = len(candidates) - len(shown)
    summary = f'{len(candidates)} lines match'
    if more:
        summary += f' — the first {len(shown)} are below'

    return proposed(
        'You do not know which BOQ line they mean, and the real list is on '
        'screen for them to tap. Ask which one, in one short sentence. Do NOT '
        'list, name or guess any of them. Nothing has been worked out or '
        'created.',
        Interaction(
            kind=Kind.CHOICE,
            title='Which BOQ line?',
            summary=summary,
            options=tuple(
                Option(str(row.get('code') or row.get('id')), _label(row))
                for row in shown
            ),
            # Answering re-runs the preview with the line pinned down, which
            # returns the costed budget card. Picking a line writes nothing.
            stage=Stage.PREVIEW,
            option_argument='item_reference',
            arguments={'company': arguments.get('company') or '',
                       'boq_code': arguments.get('boq_code') or '',
                       'details': arguments.get('details') or ''},
            references=links.references(links.boq_list()),
        ),
    )

#: Components named on the card. The rest are counted -- a card with twenty
#: rows is one nobody reads to the bottom of, and the total is the decision.
CARD_LIMIT = 6


def _fetch(context, company_id, header, search):
    """The candidate lines, or ``(None, problem)``."""
    params = {'company_id': company_id}
    if header:
        params['boq_header_code'] = header
    if search:
        params['search'] = search

    from .._erp_http import fetch_all
    try:
        found, _total, _truncated = fetch_all(
            LINES, context, params, 'boq_header_line_items', fetch=get,
        )
    except Exception:
        return None, unavailable(
            'The BOQ could not be read, so nothing has been worked out. Tell '
            'the user to try again shortly.'
        )

    if found is None:
        return None, unavailable(
            'ERP returned the BOQ lines in a shape this assistant could not read.'
        )
    return found, None


def _find_line(context, company_id, boq_code, reference):
    """``(line, problem, candidates)`` -- exactly one of the three is filled.

    Three passes, narrowest first, because a user naming a line can be holding
    any of three different codes -- and the tool has no way to tell which from
    the words alone. `candidates` is the "which one?" case: not a failure, a
    question, and handled by the caller because only it knows the arguments to
    ask it with.
    """
    header, line_code, text = _identify(boq_code, reference)

    if line_code:
        # A line code is unique across the company, so it needs no BOQ to go
        # with it. Sending the header as well would only narrow it wrongly when
        # the model paired the code with the wrong BOQ.
        found, problem = _fetch(context, company_id, '', line_code)
        if problem:
            return None, problem, ()
        chosen, candidates = _pick(found, line_code, '')
        if chosen is not None:
            return chosen, None, ()
        if not found:
            return None, invalid(
                f'No BOQ line has the code {line_code}.',
                note='Ask the user to check the code, or offer to list the '
                     'BOQ so they can pick a line.',
            ), ()

    if not (header or text):
        return None, invalid(
            f'No BOQ line matching "{reference or boq_code}" was found. Ask '
            f'the user which item they mean, or use boq_summary to list them.'
        ), ()

    found, problem = _fetch(context, company_id, header, text)
    if problem:
        return None, problem, ()

    if not found and text and header:
        # ERP found nothing for those words *inside* that BOQ. The words may
        # still name a line there -- ERP's search covers six fields but an
        # older deployment's covers four -- so fall back to the whole BOQ and
        # match here. This is also the only pass that can offer a choice.
        found, problem = _fetch(context, company_id, header, '')
        if problem:
            return None, problem, ()

    if not found:
        return None, invalid(
            f'No BOQ line matching "{text or header or reference or boq_code}" '
            f'was found. Ask the user which item they mean, or use boq_summary '
            f'to list them.'
        ), ()

    chosen, candidates = _pick(found, line_code, text)
    if chosen is not None:
        return chosen, None, ()

    # Several. A question, not a pick -- budgeting the wrong line produces a
    # budget that is entirely plausible and about something else.
    return None, None, candidates


def build_budget_preview(arguments, context):
    """Work the whole budget out, and show it."""
    from agent.budgeting import decompose, fit, rates, resolve

    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    reference = (arguments.get('item_reference') or '').strip()
    boq_code = (arguments.get('boq_code') or '').strip()
    if not (reference or boq_code):
        return invalid(
            'No BOQ item was given. Use boq_summary to find the BOQ and its '
            'line items, then call this with the item reference code.'
        )

    line, problem, candidates = _find_line(context, company_id, boq_code, reference)
    if problem:
        return problem
    if candidates:
        return _which_one(candidates, arguments, company_id)

    description = str(line.get('description') or line.get('item_name') or '')
    unit = str(line.get('unit_symbol') or line.get('unit') or '')
    boq_quantity = number(line.get('quantity'))
    boq_rate = number(line.get('rate'))

    if boq_quantity is None or boq_rate is None:
        return invalid(
            f'That BOQ line has no {"quantity" if boq_quantity is None else "rate"}, '
            f'so there is nothing to budget against yet.',
            note='Tell the user the BOQ line needs that filling in first.',
        )

    # What the user has said about the work, alongside what the BOQ line
    # says. Until this was passed on, a line described only as "picket brick"
    # could never be budgeted: the tool read the line and nothing else, so
    # whatever the user added in reply had no way in and the same refusal came
    # back every time.
    details = ' '.join(str(arguments.get('details') or '').split())
    if details:
        description = f'{description}\nThe user adds: {details}'.strip()

    try:
        components, needs = decompose.decompose(
            description, unit, str(boq_quantity), str(line.get('item_name') or ''),
        )
    except decompose.CannotDecompose as exc:
        logger.info('Could not decompose BOQ line %s: %s', line.get('code'), exc)
        return invalid(
            f'The budget for "{_label(line)}" could not be worked out '
            f'automatically from its description.',
            note='Nothing is wrong with the BOQ line. Tell the user this in '
                 'one sentence, then offer the two ways forward: they can name '
                 'the budget items themselves -- each item with its quantity '
                 'and rate -- and you add them with add_budget_item; or they '
                 'can say in a sentence what the work includes and you try '
                 'again with that in `details`. Do NOT ask for a list of '
                 'dimensions, sizes, mixes or specifications: none of that is '
                 'needed to add a budget item.',
        )

    components, unresolved = resolve.resolve_all(components, context, company_id)
    # Before pricing, so one item is looked up once, and before the rows are
    # built, because ERP's budget spec refuses a document that names the same
    # item twice -- and it refuses the whole document, not the row.
    components = resolve.merge_by_item(components)
    components = rates.price_all(components, context, company_id)

    priced = fit.price_components(components, boq_quantity)
    summary = fit.summarise(priced, boq_quantity, boq_rate)
    explanation = fit.explain(priced, summary, boq_quantity, boq_rate)

    facts = [
        Fact('BOQ item', str(line.get('item_name') or reference)[:80]),
        Fact('BOQ line value', money(summary['allowed'])),
        Fact('This budget', money(summary['planned']), emphasis=True),
    ]
    if summary['fits']:
        facts.append(Fact('Headroom', money(summary['gap'])))
    elif summary['complete']:
        facts.append(Fact('Over by', money(summary['over_by']), emphasis=True))

    for component in priced[:CARD_LIMIT]:
        rate_text = (f"{money(component['rate'])} "
                     f"({component.get('rate_source_label') or 'no rate'})"
                     if component.get('rate') else 'no rate known')
        facts.append(Fact(
            str(component['name'])[:48],
            f"{qty_text(component['quantity'])} {component.get('unit') or ''} "
            f"@ {rate_text}",
        ))
    if len(priced) > CARD_LIMIT:
        facts.append(Fact('And', f'{len(priced) - CARD_LIMIT} more component(s)'))

    warnings = list(explanation)

    # A rate from outside the company is a different kind of number from one
    # out of its own purchase history, and the difference has to be visible at
    # a glance rather than buried in a label. So it is said again here, as a
    # warning -- `Fact` is for figures this service computed or read from the
    # company's own records.
    from_web = [c for c in priced if c.get('rate_source') == 'web']
    if from_web:
        named = ', '.join(str(c['name'])[:40] for c in from_web[:3])
        more = f' and {len(from_web) - 3} more' if len(from_web) > 3 else ''
        warnings.append(
            f'{len(from_web)} rate(s) came from a published price list, not '
            f'from your own purchases: {named}{more}. Check them before this '
            f'goes into a tender.'
        )

    for item in unresolved[:4]:
        warnings.append(
            f'"{item["name"]}" does not match one item in your catalogue, so '
            f'it has no rate.'
        )
    for need in needs[:2]:
        warnings.append(f'Assumed rather than specified: {need}')

    # Nothing to commit when nothing resolved -- a budget of unmatched names
    # would be refused by ERP row by row, after the user had agreed to it.
    committable = [c for c in priced if c.get('item') and c.get('rate')]
    if not committable:
        return ok(
            f'None of the components for this item match anything in your item '
            f'catalogue, so there is nothing that can be budgeted yet. '
            f'{" ".join(warnings[:2])}',
            note='Tell the user which items are missing from the Item '
                 'Catalogue and offer to add them with create_catalogue_item, '
                 'then budget the line again. If they already know the item, '
                 'quantity and rate, add_budget_item adds it directly.',
            data={'summary': summary, 'unresolved': unresolved},
            references=links.references(links.budget_list()),
        )

    card = Interaction(
        kind=Kind.CONFIRM,
        title='Create this budget?',
        summary=(f'{len(committable)} line(s) totalling {money(summary["planned"])} '
                 f'against a BOQ line of {money(summary["allowed"])}'),
        facts=tuple(facts),
        warnings=tuple(warnings),
        options=(Option('create', 'Create the budget', Variant.PRIMARY),),
        references=links.references(links.budget_list()),
        arguments={
            'company_id': company_id,
            'boq_line_id': str(line.get('id')),
            'budget_header_id': str(line.get('boq_budgeting_header_pk') or ''),
            # Used only when the line has no budget yet and one is created on
            # the way. Named after the BOQ item so it is recognisable on the
            # budget list rather than being one of forty called "Budget".
            'budget_title': str(line.get('item_name')
                                or line.get('description') or 'Budget')[:120],
            'rows': [
                {
                    'boq_item_sku': component['item']['sku'],
                    'boq_item_type': component['kind'],
                    'planned_quantity': component['quantity'],
                    'unit_code': component['item'].get('base_uom') or component.get('unit') or '',
                    'planned_rate': str(component['rate']),
                    'consumption': '0',
                }
                for component in committable
            ],
        },
    )

    return proposed(
        "Nothing has been created. The budget has been worked out and is shown "
        "on screen. " + ON_SCREEN + " Do NOT say the budget has been created "
        "or saved.",
        card,
        data={'summary': summary},
    )


BUDGET_HEADER = ('/api/project-management/budgeting-and-estimation/'
                 'boq-budgeting-header/create-boq-budgeting-header/')


def _make_header(arguments, context):
    """The BOQ line's budget container, created on the way. Id, or a result.

    `created_by` is ERP's to set from the caller's token, not ours to send --
    the same rule as every other derived field.
    """
    from .._erp_http import post

    line_id = arguments.get('boq_line_id')
    if not line_id:
        return invalid(
            'This budget is not attached to a BOQ line, so it cannot be '
            'created.',
            note='Ask the user which BOQ item they mean and start again.',
        )

    answer = body(post(BUDGET_HEADER, context, {
        'boq_header_line': line_id,
        'title': (arguments.get('budget_title')
                  or 'Budget')[:120],
    }) or {})
    header_id = answer.get('id') or answer.get('pk')
    if not header_id:
        return unavailable(
            'The budget could not be started for this BOQ item, so no lines '
            'were added. Tell the user to try again shortly.'
        )
    return str(header_id)


def build_budget(arguments, context):
    """Send the budget lines to ERP. Reached only from a confirmed card."""
    from .._erp_http import post

    rows = arguments.get('rows') or []
    if not rows:
        return invalid('There are no budget lines to create.')

    header_id = arguments.get('budget_header_id')
    if not header_id:
        # A BOQ line has no budget until something makes one. The **bulk**
        # import path creates it per row; the single-create endpoint does not,
        # so an item added one at a time -- through this assistant or through
        # ERP's own form -- has nowhere to put budget lines.
        #
        # This used to stop here and tell the user to "open the BOQ item
        # once", which was both a dead end and not true. The header is an
        # empty container with a title and a version 1, so creating it is part
        # of budgeting rather than a separate decision, and the user has
        # already agreed to the budget on the card.
        header_id = _make_header(arguments, context)
        if not isinstance(header_id, str):
            return header_id

    endpoint = ('/api/project-management/budgeting-and-estimation/'
                'boq-budgeting-line/bulk/rows/json/')
    payload = {
        'spec': 'budget-item',
        'company_id': arguments.get('company_id'),
        # `update` applies the rows to the header's current draft version. The
        # alternative, `revision`, supersedes an approved budget, and that is
        # not something to do off the back of one click on a card.
        'params': {'budget_header_id': header_id, 'mode': 'update'},
        'rows': rows,
    }

    answer = post(endpoint, context, payload, timeout=30) or {}
    job = body(answer).get('id') or ''

    # The one write in this service that is not over when it returns. ERP has
    # the rows and is checking them; nothing is saved, and nothing will be
    # until somebody confirms. So the link is to the **job**, not to the budget
    # -- the budget still has no lines on it, and sending the user to an empty
    # page to wait would read as the thing having failed. `boq_job`/`budget_job`
    # carry `?bulk_job=` and the page opens its history modal expanded on it,
    # which is where the confirm button lives and where the rows that did not
    # pass say why.
    destination = links.budget_job(header_id, arguments.get('company_id'), job)

    return ok(
        f'{len(rows)} budget line(s) sent to ERP. They are being checked there '
        f'before anything is saved.',
        note='Do not describe the result -- nothing has been saved. Say the '
             'lines are being checked and that the user is being taken to '
             'them to confirm.',
        data={'bulk_job_id': str(job), 'budget_header_id': str(header_id)},
        references=links.references(destination, links.budget_list()),
    )


register_tool(ToolSpec(
    name='build_budget',
    description=(
        "Work out a budget for one BOQ line item: what it is made of, how much "
        "of each, priced from this company's own purchase history, and whether "
        "it fits inside the BOQ rate. Use this when the user asks you to "
        "budget, cost or estimate a BOQ item.\n\n"
        "This does NOT create anything. It works the budget out and shows it "
        "for confirmation. Every figure it reports was computed by the system, "
        "not estimated — report them exactly and never recalculate. If it does "
        "not fit, the card says why; do not add your own explanation."
    ),
    summary='Build a budget for a BOQ item and check it fits the BOQ rate',
    service='erp',
    parameters={
        'type': 'object',
        'properties': {
            'item_reference': {
                'type': 'string',
                'description': (
                    "Which line to budget, in whatever words the user used: "
                    "its ERP code (BOQI-PB2-0926-0006), the reference its own "
                    "BOQ prints beside it (4.07.05, RHD 05/01/03(i)), or its "
                    "description. Pass it through unchanged."
                ),
            },
            'boq_code': {
                'type': 'string',
                'description': (
                    'Which BOQ the line is on, e.g. BOQH-2609-0001. Only when '
                    'the user named the BOQ itself. A BOQI- code is a line, '
                    'not a BOQ — that goes in item_reference.'
                ),
            },
            'details': {
                'type': 'string',
                'description': (
                    'Anything the user has said about what the work includes '
                    '— materials, sizes, mix, what is in or out of scope. '
                    'Pass their words; it is read alongside the BOQ line.'
                ),
            },
            'company': {
                'type': 'string',
                'description': (
                    'Which company, by name. Only needed if the user works in '
                    'more than one and has said which.'
                ),
            },
        },
        'required': [],
    },
    handler=build_budget,
    preview=build_budget_preview,
    requires=(('budget-items', 'bulk-upload-json'), ('budget-items', 'create')),
    scope=Scope.COMPANY,
    mutating=True,
    confirm=Confirm.ALWAYS,
    triggers=('budget', 'cost', 'costing', 'estimate', 'breakdown', 'price',
              'materials', 'build'),
    # "budget for" is deliberately absent, and so is it from `budget_status`:
    # "the budget for the foundation" is a question and "budget the foundation"
    # is an instruction to write one, and a phrase both tools claimed made the
    # winner a matter of which had more trigger words in common with the rest
    # of the sentence. "budget the" and "the budget" cannot both match.
    phrases=('make a budget', 'build a budget', 'budget this', 'budget the',
             'cost this item', 'break this down', 'what does it cost',
             'does it fit'),
))
