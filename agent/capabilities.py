"""Turning "who is this" into "what may they ask for", before the model runs.

This is the join between an access snapshot from HRM and the tool catalogue,
and it is deliberately the most boring module in the agent: ordinary Python,
no model involved, fully testable. Everything it decides would otherwise have
to be decided by the model, and a model deciding who may see payroll is not a
design, it is a hope.

The economics matter as much as the safety. A permission resolved here costs
nothing at generation time. The same question answered by putting the rules in
the prompt and asking the model to apply them costs hundreds of tokens on every
turn, forever, and gets the wrong answer some fraction of the time. On a small
local model that fraction is not small.

So the split is:

* **Python decides** what the caller may do, which locations an answer may
  cover, and which tools therefore exist as far as this turn is concerned.
* **The model decides** only which of the tools it has been handed to call,
  and how to say the answer.

A tool the caller may not use is not described to the model, not mentioned, and
not callable. It is not "hidden" -- there is nothing to hide from, because the
model was never told it exists.

The one thing the model *is* told about missing access is the shape of it, in
:meth:`Capabilities.refusal_for`: when somebody asks for something adjacent to
a tool they lack, the assistant should say which thing they lack and what would
grant it, rather than pretending the request was incomprehensible. Refusing
informatively is the difference between a permission system users can live with
and one they file tickets about.
"""
import logging

from .tools.registry import Confirm, Scope, all_specs

logger = logging.getLogger('nexora_ai.agent')


class Capabilities:
    """What one person, this turn, may ask the assistant to do."""

    __slots__ = ('access', 'allowed', 'denied', 'degraded')

    def __init__(self, access, allowed, denied, degraded=False):
        self.access = access
        #: Specs the caller holds the permissions for.
        self.allowed = tuple(allowed)
        #: ``(spec, missing_permission_labels)`` for the rest. Kept rather than
        #: discarded so a refusal can name what is missing.
        self.denied = tuple(denied)
        #: HRM could not be reached and this was assembled from its last
        #: answer. Writes are refused while set; the assistant is told to say
        #: its view of access may be out of date.
        self.degraded = degraded

    # -- lookups ----------------------------------------------------------

    def allows(self, name):
        return any(spec.name == name for spec in self.allowed)

    def spec(self, name):
        for spec in self.allowed:
            if spec.name == name:
                return spec
        return None

    def denied_spec(self, name):
        for spec, missing in self.denied:
            if spec.name == name:
                return spec, missing
        return None, ()

    @property
    def names(self):
        return [spec.name for spec in self.allowed]

    def __bool__(self):
        return bool(self.allowed)

    def __len__(self):
        return len(self.allowed)

    # -- what the person is told ------------------------------------------

    def summaries(self):
        """One line each, in the user's language.

        This is what the assistant is allowed to claim it can do, and it is
        generated from the same tuple the executor will enforce -- so the list
        the assistant recites and the list it can actually run cannot drift
        apart. They were never the same object in the version that lied; the
        model's idea of its own abilities came from nowhere at all.
        """
        return [spec.summary or spec.name for spec in self.allowed]

    def refusal_for(self, name):
        """Why this person cannot use a tool, in a sentence for them.

        Returns ``None`` when the name is not a tool at all, which is a
        different failure and needs different words -- the model invented it.
        """
        spec, missing = self.denied_spec(name)
        if spec is None:
            return None
        if spec.denied_hint:
            return spec.denied_hint
        what = spec.summary or f'use {spec.name}'
        needed = ', '.join(missing) or 'an additional permission'
        return (
            f"You do not have permission to {what[0].lower()}{what[1:]} "
            f"Your Nexora administrator would need to grant you {needed}."
        )

    def location_note(self, company_id=None):
        """What the caller's location access lets an answer cover.

        Rendered into the prompt so the assistant can say what its numbers
        include. An answer that silently covers two of a company's nine sites
        is not wrong, but presented without that sentence it is misleading, and
        a manager will act on it as though it were company-wide.
        """
        locations = self.access.locations_in(company_id) if self.access else []
        if not locations:
            return ''
        names = [loc.get('name') or str(loc['id']) for loc in locations]
        if len(names) == 1:
            return f'{names[0]} only'
        if len(names) <= 4:
            return ', '.join(names[:-1]) + f' and {names[-1]}'
        return f'{len(names)} locations including ' + ', '.join(names[:3])

    def describe(self):
        return {
            'allowed': self.names,
            'denied': [spec.name for spec, _ in self.denied],
            'locations': len(self.access.locations) if self.access else 0,
            'degraded': self.degraded,
        }


def _missing(spec, access):
    """Which of a tool's requirements the caller does not hold.

    ``requires_mode='any'`` mirrors HRM's multi-feature decorators, where
    ``@require_permission(['hr-leave-requests', 'leave-approval'], ['view'])``
    passes on either. Encoding the mode per tool rather than picking one
    globally is what keeps this module's answer identical to HRM's, which is
    the only way a refusal here can be trusted to predict a refusal there.
    """
    if not spec.requires:
        return ()

    held = [access.has(feature, action) for feature, action in spec.requires]

    if spec.requires_mode == 'any':
        if any(held):
            return ()
        return spec.permission_labels()

    return tuple(
        label for label, ok in zip(spec.permission_labels(), held) if not ok
    )


def resolve(access, specs=None, budget=None):
    """Split the catalogue into what this person may use and what they may not.

    ``budget`` is the model-tier ceiling from :mod:`agent.budget`. A write tool
    refused by the tier lands in ``denied`` with a plain reason rather than
    vanishing, so the assistant can still say "I can't submit that for you"
    instead of behaving as though leave requests were not a thing.

    The write rule reads differently from how it used to, and the difference is
    the point. A tool that asks before it writes is judged on the caller's
    permission alone -- not on the model -- because the model cannot execute it:
    it produces a card, and :mod:`agent.tools.confirmed` runs the write from a
    click. Only an unconfirmed write consults the tier.

    A **degraded** snapshot still refuses every write, confirmed or not. That is
    not about trust in the model, it is that the permission list itself may be
    out of date, and a card is only as good as the "you may do this" behind it.
    """
    allowed, denied = [], []
    allow_direct = getattr(budget, 'allow_direct_writes', False) if budget else True
    allow_proposals = getattr(budget, 'allow_proposals', True) if budget else True

    for spec in (specs if specs is not None else all_specs()):
        if spec.meta:
            # Never in `allowed` or `denied` -- see ToolSpec.meta. A caller
            # that wants it reaches it directly (agent.loop), not through
            # this permission list.
            continue
        if spec.mutating:
            confirmed = spec.confirm == Confirm.ALWAYS
            permitted = allow_proposals if confirmed else allow_direct
            if access.degraded or not permitted:
                reason = (
                    'currently unavailable while the permission service is unreachable'
                    if access.degraded else
                    'not enabled on this deployment'
                )
                denied.append((spec, (reason,)))
                continue

        missing = _missing(spec, access)
        if missing:
            denied.append((spec, missing))
            continue

        # A tool that reads data about sites is useless -- and quietly
        # misleading -- to someone with no location access: HRM's endpoints do
        # not all self-scope, so an unfiltered call would return the whole
        # company. Denying it here is what makes "the runtime fills the scope
        # in" a rule with no hole in it.
        if spec.scope == Scope.LOCATION and not access.locations and not access.is_superuser:
            denied.append((spec, ('access to at least one company location',)))
            continue

        allowed.append(spec)

    return Capabilities(access, allowed, denied, degraded=access.degraded)
