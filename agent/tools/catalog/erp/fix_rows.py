"""Picking up the rows ERP rejected, and fixing the ones that can be fixed.

An import does not end when the job does. Sixty-seven BOQ lines go in and
eighteen come back saying `Unit "Sqm" was not found for this company` -- and
the company does hold that unit, spelled `Sq.m`. Nothing is wrong with the
data except a full stop.

The user has a screen for this now (`BulkFixPanel`), and that screen is the
right place for the corrections only a person can make. This tool is for the
other kind: the ones where the right answer is already in ERP and the only
work is recognising it. Eighteen dropdowns, thirteen of which have the same
answer, is a chore rather than a decision.

**The matching is done in Python against ERP's own reference lists**, never by
the model. `_squash` reduces both sides to letters and digits, so `Sqm`,
`Sq. m`, `SQ.M` and `Sq.m` are one value -- which is the entire difference
between a rejected row and an accepted one here. A value that matches nothing,
or matches more than one thing, is left alone and named on the card: the model
does not get to pick a unit, and neither does this module.

Two phases like every write tool. The preview reads the rejected rows, works
out what it can fix and shows the corrections; the click sends them, and they
are validated from scratch like any other rows. A correction that is still
wrong comes back rejected again.
"""
import logging
import re

from agent import links
from agent.interactions import (ON_SCREEN, Fact, Field, Interaction, Kind,
                                Option, Variant)

from ...registry import Confirm, Scope, ToolSpec, register_tool
from ...results import empty, invalid, ok, proposed, unavailable
from .._erp_http import body, get, post, rows as row_list
from ._scope import (CompanyAmbiguous, CompanyUnavailable, company_problem,
                     resolve_company)

logger = logging.getLogger('nexora_ai.agent')

#: The bulk prefixes this can reach, by the spec they carry. Only the two the
#: assistant itself creates jobs for: offering to fix an import it has no
#: business touching is a bigger surface than the feature needs.
BULK = {
    'boq-item': ('/api/project-management/boq-management/'
                 'boq-header-line-items/bulk'),
    'budget-item': ('/api/project-management/budgeting-and-estimation/'
                    'boq-budgeting-line/bulk'),
}

#: Corrections named on the card. Past this they are counted -- the decision is
#: "apply these", not a reading of eighteen rows.
CARD_LIMIT = 6

#: A bulk job id. Checked because the model does not always send one: asked
#: which import to fix, it has answered with the **attached file's name**,
#: which ERP then 404s on and the user is told their import is unavailable.
#: An argument that is not an id is not a worse id, it is not an id at all --
#: so it is dropped and the newest rejected job is used, which is what the
#: user meant by "my last import" in the first place.
JOB_ID = re.compile(r'^[0-9a-fA-F-]{32,36}$')


def _squash(text):
    """``Sq.m`` and ``Sqm`` and ``SQ M`` all come out as ``sqm``."""
    return re.sub(r'[^a-z0-9]', '', str(text or '').lower())


def _resolve(entries, wanted):
    """``(match, candidates)`` for one value against a reference list.

    Exact first, then squashed. **Never a partial match**: `m` is a substring
    of `mm`, `MT` and `Meter of Weld`, and a BOQ line measured in the wrong one
    of those is a mistake nobody catches by reading a total.

    ``candidates`` carries the several entries that squashed to the same thing
    when there was more than one, and it exists because that case is common in
    real data rather than theoretical: one catalogue here holds *both* `Sq.m`
    and `Sq. m`, so a document written `Sqm` has two equally good answers.
    Picking one would be a coin flip on a unit of measure. Saying "it is one
    of these two, and only you know which" is an answer the user can act on in
    one click, and it is the same rule `_match_policy` applies to leave types.
    """
    key = _squash(wanted)
    if not key:
        return None, ()
    exact = [e for e in entries if e.get('value') == wanted]
    if exact:
        return exact[0], ()
    squashed = [e for e in entries if _squash(e.get('value')) == key]
    if len(squashed) == 1:
        return squashed[0], ()
    return None, tuple(squashed)


def _one_match(entries, wanted):
    """Just the match. Kept because most callers do not care why there wasn't one."""
    return _resolve(entries, wanted)[0]


def _form(context, prefix, job_id):
    """ERP's fix form for one job, or ``None``."""
    try:
        return body(get(f'{prefix}/{job_id}/fix/', context, {}) or {})
    except Exception:
        logger.warning('Could not read the fix form for job %s', job_id,
                       exc_info=True)
        return None


def _latest_rejected(context, prefix, company_id):
    """The newest job for this feature that has rows needing attention."""
    try:
        answer = get(f'{prefix}/history/', context,
                     {'company_id': company_id, 'page_size': 20}) or {}
    except Exception:
        logger.warning('Could not read bulk history', exc_info=True)
        return None
    found = row_list(answer, 'jobs')
    if not found:
        return None
    for job in found:
        if not isinstance(job, dict):
            continue
        if (job.get('invalid_rows') or 0) + (job.get('failed_rows') or 0):
            return job
    return None


#: Where a corrected import lands, per spec. `fetch-boq-header` turns the code
#: the rows carry into the id the page needs.
HEADERS = '/api/project-management/boq-management/boq-header/fetch-boq-header/'


def _destination(context, spec, form, company_id, rows):
    """The page that will show the corrected job, or ``None``.

    Worked out at **preview** time, while the form and the rows are in hand,
    and stored on the card. By the time the click runs there is nothing left to
    look it up from -- the new job knows its own id and not which BOQ it is
    for -- and a second round trip after a write is a redirect that arrives
    late enough to feel like a glitch.
    """
    if spec == 'budget-item':
        header = ((form.get('job') or {}).get('params') or {}).get('budget_header_id')
        return ('budget', str(header)) if header else None

    code = next((str(entry['values'].get('boq_header_code') or '')
                 for entry in rows if entry.get('values')), '')
    if not code:
        return None
    try:
        found = row_list(get(HEADERS, context, {
            'company_id': company_id, 'search': code, 'page_size': 5,
        }) or {}, 'boq_headers', 'boq_header')
    except Exception:
        logger.warning('Could not resolve BOQ %s for a redirect', code,
                       exc_info=True)
        return None
    match = next((row for row in (found or [])
                  if isinstance(row, dict) and row.get('code') == code), None)
    return ('boq', str(match.get('id'))) if match and match.get('id') else None


def _link(destination, company_id, job_id):
    """The reference the runtime follows after the corrections are sent."""
    if not destination:
        return None
    kind, header_id = destination
    builder = links.budget_job if kind == 'budget' else links.boq_job
    return builder(header_id, company_id, job_id,
                   label='Review the corrected rows')


def _corrections(form):
    """``(rows, asks, stuck, changes)`` -- what happens to each rejected row.

    * ``rows`` are the corrected values, one per row that can go back. A row
      whose only remaining problem is an **ambiguity** is in here too, with its
      unresolved field left as it was and its question recorded in ``asks`` --
      the answer fills it in.
    * ``asks`` is one entry per *distinct* ambiguous value, not per row.
      Eighteen rows written `Sqm` against a catalogue holding both `Sq.m` and
      `Sq. m` is one question, and asking it eighteen times is how a feature
      meant to save work creates it.
    * ``stuck`` rows need a judgement call no list can settle -- a duplicate
      reference, a quantity that is not a number -- and are left out, named.
    * ``changes`` is what was corrected outright, for the card.
    """
    columns = {c['key']: c for c in (form.get('columns') or {}).get('rows') or []}
    references = form.get('references') or {}

    rows, stuck, changes = [], [], []
    asks = {}
    for row in form.get('rows') or []:
        values = dict(row.get('values') or {})
        unresolved, pending = [], []
        for problem in row.get('errors_list') or []:
            field = problem.get('field')
            column = columns.get(field)
            entries = ((references.get(column['reference']) or {}).get('rows')
                       if column and column.get('reference') else None)
            if not entries:
                # Not a lookup, so there is no list to be right against.
                unresolved.append(problem.get('message') or field or 'a value')
                continue
            sent = values.get(field)
            match, candidates = _resolve(entries, sent)
            if match:
                changes.append((column.get('header') or field,
                                str(sent), match['value']))
                values[field] = match['value']
                continue
            if candidates:
                # Several entries mean the same thing and only the user knows
                # which this company uses for this work. Asked, not guessed:
                # `m` against `mm` is not a difference a total reveals.
                key = (field, str(sent))
                asks.setdefault(key, {
                    'field': field,
                    'header': column.get('header') or field,
                    'was': str(sent),
                    'candidates': [c['value'] for c in candidates[:8]],
                    'rows': 0,
                })
                asks[key]['rows'] += 1
                pending.append(list(key))
                continue
            unresolved.append(problem.get('message') or field or 'a value')

        if unresolved:
            stuck.append({'row_number': row.get('row_number'),
                          'why': unresolved[0]})
        else:
            rows.append({'values': values, 'pending': pending})
    return rows, list(asks.values()), stuck, changes


def _summarise(changes):
    """``[('Unit', 'Sqm', 'Sq.m', 13), …]`` -- one line per distinct correction."""
    counted = {}
    for header, was, now in changes:
        counted[(header, was, now)] = counted.get((header, was, now), 0) + 1
    return [(h, w, n, count) for (h, w, n), count in
            sorted(counted.items(), key=lambda item: -item[1])]


def fix_rows_preview(arguments, context):
    """Read the rejected rows and show what can be corrected."""
    try:
        company_id = resolve_company(context, arguments.get('company'))
    except (CompanyUnavailable, CompanyAmbiguous) as exc:
        return company_problem(exc)

    spec = (arguments.get('kind') or 'boq-item').strip()
    prefix = BULK.get(spec)
    if not prefix:
        return invalid(
            f'"{spec}" is not an import this can fix.',
            note='Only BOQ line items and budget lines. Say so plainly.',
        )

    job_id = (arguments.get('job') or '').strip()
    if job_id and not JOB_ID.match(job_id):
        logger.info('Ignoring a job argument that is not an id: %r', job_id)
        job_id = ''
    if not job_id:
        job = _latest_rejected(context, prefix, company_id)
        if job is None:
            return unavailable(
                'The list of imports could not be read from ERP, so the '
                'rejected rows cannot be found.'
            )
        job_id = str(job.get('id') or '')
        if not job_id:
            return empty('No recent import has rows that need attention.')

    form = _form(context, prefix, job_id)
    if form is None:
        return unavailable(
            'That import could not be read from ERP, so its rejected rows '
            'cannot be fixed. Tell the user to try again shortly.'
        )

    rejected = form.get('rows') or []
    if not rejected:
        return empty('That import has no rows waiting to be fixed.')

    rows, asks, stuck, changes = _corrections(form)
    if not rows:
        return ok(
            f'None of the {len(rejected)} rejected row(s) can be fixed from '
            f'your own lists — every one needs a decision.',
            note='Tell the user to open the import and use "Fix these rows", '
                 'and say what the first few need. Do NOT guess values.',
            data={'stuck': stuck[:CARD_LIMIT]},
            references=links.references(links.boq_list()),
        )

    named = [f'{header} "{was}" → "{now}" ({count} row(s))'
             for header, was, now, count in _summarise(changes)[:CARD_LIMIT]]
    facts = [Fact('Rejected', f'{len(rejected)} row(s)'),
             Fact('Going back', f'{len(rows)} row(s)')]
    if stuck:
        facts.append(Fact('Left out', f'{len(stuck)} row(s)'))

    warnings = []
    if stuck:
        warnings.append(
            f'{len(stuck)} row(s) are not included because they need a '
            f'decision rather than a spelling. The first is row '
            f'{stuck[0]["row_number"]}: {stuck[0]["why"]}'
        )

    stored = {'company_id': company_id, 'prefix': prefix, 'job_id': job_id,
              'rows': rows, 'asks': asks,
              'destination': _destination(context, spec, form, company_id, rows)}

    # ── One question per ambiguous value, when there are any ────────────────
    #
    # This is the difference between "2 of 18 can be fixed" and all eighteen.
    # A catalogue that holds both `Sq.m` and `Sq. m` makes every `Sqm` row
    # unfixable *automatically* and trivial to fix *with one answer*, so the
    # card asks for the answer instead of reporting the problem. Which of two
    # spellings a company uses is exactly the kind of thing the person knows
    # and neither this module nor the model does.
    if asks:
        budget = getattr(context, 'max_interaction_fields', 8) or 8
        if len(asks) > budget:
            # More distinct questions than a card may ask. Saying so beats a
            # truncated form that silently drops the rest.
            return ok(
                f'{len(rejected)} row(s) were rejected and {len(asks)} '
                f'different values are spelled more than one way in your '
                f'lists, which is too many to settle here.',
                note='Tell the user to open the import and use "Fix these '
                     'rows", where the dropdowns are. Do NOT guess values.',
                data={'asks': asks[:CARD_LIMIT], 'stuck': stuck[:CARD_LIMIT]},
                references=links.references(links.boq_list()),
            )

        fields = tuple(
            Field(f'choice_{index}',
                  f'{ask["header"]} for "{ask["was"]}" ({ask["rows"]} row(s))',
                  'select', required=True,
                  options=tuple(Option(value, value)
                                for value in ask['candidates']))
            for index, ask in enumerate(asks)
        )
        card = Interaction(
            kind=Kind.FORM,
            title='Which of these did you mean?',
            summary=(f'{len(rows)} row(s) can go back once '
                     f'{len(asks)} value(s) are settled'),
            facts=tuple(facts),
            warnings=tuple(warnings + [
                f'"{ask["was"]}" matches more than one entry in your list '
                f'({", ".join(ask["candidates"][:4])}).'
                for ask in asks[:3]
            ]),
            fields=fields,
            options=(Option('fix', 'Send the corrections', Variant.PRIMARY),),
            references=links.references(links.boq_list()),
            arguments=stored,
        )
        return proposed(
            'Nothing has been sent. The rows cannot go back until the user '
            'says which spelling they use; the card asks. ' + ON_SCREEN +
            ' Do NOT say anything has been imported or fixed, and do NOT '
            'pick a value yourself.',
            card,
            data={'asks': asks, 'stuck': stuck[:CARD_LIMIT]},
        )

    card = Interaction(
        kind=Kind.CONFIRM,
        title='Send these corrections?',
        summary=f'{len(rows)} row(s), re-checked by ERP before anything is saved',
        facts=tuple(facts),
        warnings=tuple(warnings),
        options=(Option('fix', 'Send the corrections', Variant.PRIMARY),),
        references=links.references(links.boq_list()),
        arguments=stored,
    )

    return proposed(
        'Nothing has been sent. The corrections are on screen for '
        'confirmation. ' + ON_SCREEN + ' The changes are: ' + '; '.join(named) +
        '. Do NOT say anything has been imported or fixed.',
        card,
        data={'changes': named, 'stuck': stuck[:CARD_LIMIT]},
    )


def fix_rows(arguments, context):
    """Send the corrected rows. Reached only from a confirmed card.

    The answers to the card's questions are applied **here**, against the rows
    stored when the card was built. That is the same rule every write tool
    follows: the browser sends "the user chose `fix`, and answered these
    fields", and the arguments that decide what is written are the ones the
    server put away. A response carrying an extra row would be ignored.
    """
    stored = arguments.get('rows') or []
    if not stored:
        return invalid('There are no corrected rows to send.')

    # `choice_0`, `choice_1`, … in the order `asks` was built.
    answers = {}
    for index, ask in enumerate(arguments.get('asks') or []):
        chosen = arguments.get(f'choice_{index}')
        if chosen:
            answers[(ask['field'], ask['was'])] = chosen

    rows, unanswered = [], 0
    for entry in stored:
        values = dict(entry.get('values') or {})
        missing = False
        for field, was in (entry.get('pending') or []):
            chosen = answers.get((field, was))
            if not chosen:
                missing = True
                break
            values[field] = chosen
        if missing:
            unanswered += 1
            continue
        rows.append(values)

    if not rows:
        return invalid(
            'None of those rows can be sent until the values are chosen.',
            note='Say the question was not answered and offer to ask again.',
        )

    prefix = arguments.get('prefix')
    job_id = arguments.get('job_id')
    answer = body(post(f'{prefix}/{job_id}/fix/submit/', context,
                       {'rows': rows}, timeout=30) or {})
    new_job = str(answer.get('id') or '')

    left = (f' {unanswered} row(s) were left out because their value was not '
            f'chosen.' if unanswered else '')

    # Same rule as every other bulk write here: the corrections are not saved,
    # they are queued for checking, so the destination is the **job** -- the
    # page with its review modal open on it, where the confirm button is. A
    # correction the user has to go and find is a correction that expires.
    destination = _link(arguments.get('destination'),
                        arguments.get('company_id'), new_job)

    return ok(
        f'{len(rows)} corrected row(s) sent to ERP. They are being checked '
        f'there before anything is saved.{left}',
        note='Do not describe the result -- nothing has been saved. Say the '
             'corrected rows are being checked and that the user is being '
             'taken to them to confirm.',
        data={'bulk_job_id': new_job},
        references=links.references(destination, links.boq_list()),
    )


register_tool(ToolSpec(
    name='fix_rejected_rows',
    description=(
        "Fix the rows an import rejected, where ERP's own lists already hold "
        "the right answer. Use this when the user asks you to fix, correct or "
        "retry rows that failed an import, or asks what to do about rejected "
        "line items.\n\n"
        "It matches a rejected value against the real reference list — a unit "
        "written \"Sqm\" against a company that spells it \"Sq.m\" — and "
        "corrects only what matches exactly one entry. Rows needing a judgement "
        "call are left out and reported, not guessed at. This does NOT change "
        "anything: it shows the corrections for confirmation, and ERP checks "
        "them again afterwards."
    ),
    summary='Fix rows an import rejected, using the values ERP already holds',
    service='erp',
    scope=Scope.COMPANY,
    requires=(('boq-items', 'create'),),
    mutating=True,
    confirm=Confirm.ALWAYS,
    preview=fix_rows_preview,
    handler=fix_rows,
    parameters={
        'type': 'object',
        'properties': {
            'kind': {
                'type': 'string',
                'enum': ['boq-item', 'budget-item'],
                'description': (
                    'Which import: BOQ line items, or budget lines. Defaults '
                    'to BOQ line items.'
                ),
            },
            'job': {
                'type': 'string',
                'description': (
                    "The import's id, ONLY if the user gave you one. This is "
                    "a UUID like 3424b6cd-ab80-4fd5-8df1-67c1dff4ca23. It is "
                    "NOT a file name and NOT a BOQ code. Leave it out — which "
                    "is almost always right — and the most recent import with "
                    "rejected rows is used."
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
    },
    phrases=('fix the rejected', 'fix those rows', 'failed rows',
             'rejected rows', 'retry the import', 'correct the rows'),
))
