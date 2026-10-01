"""Turning what a person called a project into the code ERP knows it by.

`Project`'s primary key is a generated string -- `CE2E-369-11` -- and nobody
says that out loud. They say "the Purbachal bridge", or "CE2E", or the full
name off the contract, and any of the three is the same project. A tool that
insists on the code makes the assistant a worse way of doing the job than the
screen it is meant to save a trip to.

So every tool here that needs a project code accepts **whatever the user
said**, and resolves it through ERP's own search -- which already matches on
name, short name and code together (`project/utils.py::fetch_projects`). The
model is not asked to guess the code and never sees a list to pick from: the
matching is done in Python against real rows.

Three outcomes, and the third is the one that matters:

* one match, or an exact code -- use it, say nothing;
* no match -- say so, naming what was searched for, so the user can correct a
  typo rather than wonder;
* **several matches -- ask.** Not "pick the first", which is how the assistant
  ends up adding a work to the wrong project and nobody notices until the BOQ
  is built on it. `_match_policy` already applies this rule to leave types, and
  a project is a great deal more expensive to get wrong.
"""
import re

from .._erp_http import clean, get, rows

PROJECTS = '/api/project-management/projects/fetch-projects/'

#: Candidates named back to the model when a term is ambiguous. Past this it
#: stops being a question and becomes a list, and the user should search.
NAME_LIMIT = 6


class ProjectProblem(Exception):
    """Could not settle on one project. Carries the sentence to say."""

    def __init__(self, message, note=''):
        super().__init__(message)
        self.message = message
        self.note = note


def _looks_like_code(row, wanted):
    return clean(row.get('project_code')).lower() == wanted


_SEPARATORS = re.compile(r'[\s_\-/]+')
#: Words people add that the project's own name often does not carry.
_FILLER = frozenset({'project', 'the', 'site'})


def _key(text):
    """A name with its separators and case flattened: ``shanto sqa project``."""
    return ' '.join(_SEPARATORS.split(clean(text).lower())).strip()


def search_projects(context, company_id, term, page_size=50, fetch=None):
    """Projects matching ``term`` the way a person would expect, or ``None``.

    ERP's search is a plain substring match, so "Shanto SQA" does not find
    "Shanto_SQA Project" -- a space is not an underscore -- and a project
    somebody could see in the list was reported as not existing. When the
    exact text finds nothing, the most distinctive word is searched for
    instead and the results are kept only if every word the user said is in
    the name, whatever sits between them.
    """
    read = fetch or get

    def fetch(search):
        return rows(read(PROJECTS, context, {
            'company_id': company_id, 'search': search, 'page_size': page_size,
        }), 'projects')

    found = fetch(term)
    if found is None or found:
        return found

    words = [w for w in _key(term).split() if w not in _FILLER]
    if not words:
        return found
    wanted = set(words)
    for probe in sorted(words, key=len, reverse=True)[:2]:
        if len(probe) < 3:
            continue
        candidates = fetch(probe)
        if candidates is None:
            return None
        kept = [
            row for row in candidates
            if wanted <= set(_key(f"{row.get('project_name')} {row.get('short_name')} "
                                  f"{row.get('project_code')}").split())
        ]
        if kept:
            return kept
    return []


def resolve_project(context, company_id, wanted):
    """The project code for what the user said, or raise :class:`ProjectProblem`.

    ``wanted`` may be a code, a short name, a full name, or a fragment of one.
    """
    term = (wanted or '').strip()
    if not term:
        raise ProjectProblem(
            'No project was given.',
            note='Ask the user which project, or use find_project to list '
                 'them, then call this again.',
        )

    found = search_projects(context, company_id, term)
    if found is None:
        raise ProjectProblem(
            'ERP returned a project list this assistant could not read, so '
            'the project could not be identified.',
            note='Tell the user to try again shortly.',
        )
    if not found:
        raise ProjectProblem(
            f'No project in this company matches "{term}".',
            note='Tell the user exactly that, and offer to list their '
                 'projects with find_project. Do NOT invent a project code.',
        )

    # An exact code beats everything, including a name that happens to contain
    # it -- a person who typed the code meant the code.
    exact_code = [row for row in found if _looks_like_code(row, term.lower())]
    if exact_code:
        return clean(exact_code[0].get('project_code'))

    if len(found) == 1:
        return clean(found[0].get('project_code'))

    # An exact name or short name, when the search also caught longer ones:
    # "Padma Bridge" must not be ambiguous merely because "Padma Bridge
    # Approach Road" exists.
    lowered = term.lower()
    exact_name = [
        row for row in found
        if clean(row.get('project_name')).lower() == lowered
        or clean(row.get('short_name')).lower() == lowered
    ]
    if len(exact_name) == 1:
        return clean(exact_name[0].get('project_code'))

    named = '; '.join(
        f"{clean(row.get('project_name'))} ({clean(row.get('project_code'))})"
        for row in found[:NAME_LIMIT]
    )
    more = f' and {len(found) - NAME_LIMIT} more' if len(found) > NAME_LIMIT else ''
    raise ProjectProblem(
        f'"{term}" matches {len(found)} projects, so it is not clear which '
        f'one is meant.',
        note=f'Ask the user which of these they mean: {named}{more}. Give '
             f'them the codes. Do NOT pick one yourself.',
    )
