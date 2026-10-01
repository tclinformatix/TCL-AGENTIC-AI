"""Which company an answer is about, for a person who works in several.

The rule, as the people using it put it: **answer for the user's own company
first; look in another only when they name it.**

Before this, a question that needed one company -- payroll, a ledger -- was
answered "pick a company on the dashboard and ask again" to anyone with access
to more than one, and a question that did not was answered with every company
added together. Neither is what somebody asking "what is the payroll trend"
means: they mean their own.

"Own" is the company HRM says the person belongs to
(``context.company_reference_id``). A name the user said is matched against
the companies their access covers and nothing else, so this cannot reach a
company they have no grant for -- and HRM and ERP both check the id again.

A person with one company is untouched: nothing is sent, nothing is said.
"""
from ..results import invalid

COMPANY_ARGUMENT = {
    'type': 'string',
    'description': (
        "A company NAME, only when the user explicitly names a company other "
        "than their own in their message. Leave it out otherwise: the user's "
        "own company is used. Never guess one and never ask which."
    ),
}


class Choice:
    """The company to look in. ``id`` is ``None`` when there is nothing to choose."""

    __slots__ = ('id', 'name', 'own', 'several')

    def __init__(self, id=None, name='', own=True, several=False):
        self.id, self.name, self.own, self.several = id, name, own, several

    @property
    def note(self):
        """What the model should say about coverage, or ``''``."""
        if not self.several:
            return ''
        if self.own:
            return (
                f"These figures are for {self.name or 'the user own company'} "
                f"only -- the user's own company. Say which company in a few "
                f"words. The user has access to others and can ask for one by "
                f"name."
            )
        return f"These figures are for {self.name} only. Say which company."


def _companies(context):
    access = getattr(context, 'access', None)
    return [c for c in (getattr(access, 'companies', None) or ()) if c.get('id') is not None]


def choose(context, wanted=None):
    """``(Choice, None)``, or ``(None, result)`` when a named company is not theirs."""
    companies = _companies(context)
    if len(companies) < 2:
        return Choice(), None

    if wanted:
        needle = str(wanted).strip().casefold()
        matches = [c for c in companies if str(c.get('name') or '').casefold() == needle]
        if not matches:
            matches = [c for c in companies if needle in str(c.get('name') or '').casefold()]
        own = str(getattr(context, 'company_reference_id', '') or '')
        if len(matches) == 1:
            company = matches[0]
            return Choice(company['id'], company.get('name') or '',
                          own=str(company['id']) == own, several=True), None
        names = ', '.join(str(c.get('name') or c['id']) for c in (matches or companies))
        return None, invalid(
            f'"{wanted}" does not match one company this user has access to. '
            f'Their companies are: {names}.',
            note='Nothing was looked up. Tell the user which companies they can '
                 'ask about, in one short sentence.',
        )

    own = getattr(context, 'company_reference_id', None)
    home = next((c for c in companies if str(c['id']) == str(own)), None)
    if home is None:
        # No home company on record: leave the call as it was.
        return Choice(), None
    return Choice(home['id'], home.get('name') or '', own=True, several=True), None
