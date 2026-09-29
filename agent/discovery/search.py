"""Scoring a message against the whole catalogue, not just tools.

:mod:`agent.tools.router` narrows *tools* to what a message is relevant to,
by phrase and trigger matching against a fixed 25-entry catalogue. This
module is the same idea, generalised: it scores any
:class:`~agent.discovery.catalogue.Entry` -- tool, definition, or (from
Phase 3) dataset -- against a message, using each entry's ``synonyms``
exactly the way the router uses a tool's ``triggers`` and ``phrases``. It
does not replace the router for tools; :func:`find_capability` is for the
case the router cannot help with at all: **nothing matched, and the
question is whether that is because the router missed something or
because there is truly nothing here.** A miss on this search means the
latter, and that is the one thing worth telling the model plainly instead
of a generic "I can't do that".
"""
import re

_WORD = re.compile(r"[a-z0-9']+")

#: Below this, a match is noise -- one summary word in common with a long
#: message is not a reason to say "did you mean". Kept low on purpose: this
#: module runs on a miss, where the bar is "is there anything at all", not
#: "is this clearly the one".
_MIN_SCORE = 1.5


def _terms(text):
    return _WORD.findall((text or '').lower())


def score_entry(entry, terms, text=''):
    """How well ``entry`` matches a message, already split into ``terms``.

    Mirrors :func:`agent.tools.router.score`'s weighting -- a phrase found
    verbatim outweighs any amount of word overlap, because a phrase is a
    deliberate, discriminating signal and a shared word is often
    coincidence ("rate" appears in "attendance rate" and "interest rate"
    alike).
    """
    total = 0.0
    haystack = f' {(text or "").lower()} '

    for synonym in entry.synonyms:
        lowered = synonym.lower()
        if ' ' in lowered.strip():
            if lowered in haystack:
                total += 5.0
        elif lowered in terms:
            total += 3.0

    name_words = set(entry.name.replace('_', ' ').split())
    summary_words = set(_terms(entry.summary))

    for term in terms:
        if term in name_words:
            total += 2.0
        elif term in summary_words:
            total += 0.5

    return total


def find(entries, message, limit=None):
    """Every entry that scores above the noise floor, best match first.

    An empty result is the answer, not a failure to compute one: it says
    the catalogue -- tools, definitions, and (once Phase 3 lands) datasets
    together -- has nothing for this message, which is what lets a caller
    say so plainly instead of guessing at a tool that half-fits.
    """
    terms = _terms(message)
    scored = [
        (entry, score_entry(entry, terms, message))
        for entry in entries
    ]
    matches = sorted(
        (pair for pair in scored if pair[1] >= _MIN_SCORE),
        key=lambda pair: pair[1], reverse=True,
    )
    if limit is not None:
        matches = matches[:limit]
    return [entry for entry, _score in matches]


def find_capability(query, entries, limit=5):
    """What :func:`find` returns for a query, capped for a meta-tool reply.

    The function a ``find_capability`` tool would call once one exists
    (see ``docs/claude-tasks/ai-request-understanding/plan.md``, Phase 2) --
    not wired into the loop yet, so this is exercised directly today.
    """
    return find(entries, query, limit=limit)
