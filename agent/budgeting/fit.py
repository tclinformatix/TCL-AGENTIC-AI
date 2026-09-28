"""Does the budget fit inside the BOQ line, and if not, what is stopping it.

All of it in Python. `agent.interactions.Fact` states the rule this follows --
numbers the user is about to act on must not have been through a language
model -- and a budget total is the most consequential number this feature
produces: somebody commits to it in a tender.

The second half of this module is the part the user actually asked for. "It
does not fit" is useless; a person already knows that from the total. What they
need is **which components are responsible and by how much**, because that is
what tells them whether to raise the BOQ rate, change a specification, or
accept the gap. So :func:`explain` ranks the components by what they cost and
names the ones that account for the overrun.
"""
from decimal import Decimal, ROUND_HALF_UP

#: Cost share above which a component is worth naming when a budget overruns.
#: Below this, listing it is noise -- three components at 4% each do not
#: explain a 30% overrun and mentioning them hides the one that does.
MATERIAL_SHARE = Decimal('0.08')


#: Decimal places ERP stores a quantity to.
#: `system_manager/utils/model_utils.py::ModelSettings.DECIMAL_PLACES`, which
#: every `planned_quantity` field is declared with.
#:
#: This has to be applied *here*, where the quantity is worked out, and not
#: left to ERP. Two reasons, and the second is the one that bit:
#:
#: * a coefficient times a BOQ quantity keeps both operands' decimal places --
#:   `0.84 x 120.5` is `101.22000`, five of them -- and ERP's serialiser
#:   rejects that outright rather than rounding it;
#: * it rejects it **at commit, not at validation**. So the job passed its
#:   checks, told the user all rows were valid, and then failed every one of
#:   them after they had pressed the button.
QUANTITY_PLACES = Decimal('0.001')


def _money(amount):
    return amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _quantity(amount):
    return amount.quantize(QUANTITY_PLACES, rounding=ROUND_HALF_UP)


def _grouped(value):
    """``1,235,871.65`` -- for prose a person reads, not for stored data.

    The summary dict keeps plain strings because they are figures other code
    parses. These sentences go onto the card as warnings, where an ungrouped
    49434800.00 is a number nobody can take in at a glance -- which for a
    warning about money is the same as not showing it.
    """
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    return f'{_money(amount):,}'


def price_components(components, boq_quantity):
    """Extend per-unit coefficients to the BOQ's own quantity, and cost them.

    ``components`` are resolved and priced: each carries ``per_unit``, ``rate``
    and the item it matched. Returns a new list; the inputs are not touched.
    """
    quantity = Decimal(str(boq_quantity))
    priced = []
    for component in components:
        per_unit = component.get('per_unit')
        rate = component.get('rate')
        if per_unit is None:
            continue

        # Rounded before it is costed, not after. The card shows this figure
        # and the written row carries it, so costing the unrounded one would
        # put a total on screen that the saved budget does not add up to --
        # and `Fact` exists precisely so that cannot happen.
        total_quantity = _quantity(Decimal(str(per_unit)) * quantity)
        entry = dict(component)
        entry['quantity'] = str(total_quantity)

        if rate is None:
            entry['cost'] = None
            priced.append(entry)
            continue

        cost = total_quantity * Decimal(str(rate))
        entry['cost'] = str(_money(cost))
        priced.append(entry)
    return priced


def summarise(priced, boq_quantity, boq_rate):
    """``{planned, allowed, fits, gap, unpriced, by_kind}`` — the arithmetic.

    ``allowed`` is the BOQ line's own value: its quantity times its rate. That
    is what the budget has to fit inside, and it is per line -- not the project
    value and not the whole BOQ.
    """
    planned = Decimal('0')
    unpriced = []
    by_kind = {}

    for component in priced:
        if component.get('cost') is None:
            unpriced.append(component.get('name') or 'unnamed component')
            continue
        cost = Decimal(component['cost'])
        planned += cost
        kind = component.get('kind') or 'raw_material'
        by_kind[kind] = by_kind.get(kind, Decimal('0')) + cost

    allowed = Decimal(str(boq_quantity)) * Decimal(str(boq_rate))
    gap = allowed - planned

    return {
        'planned': str(_money(planned)),
        'allowed': str(_money(allowed)),
        # `fits` is only meaningful when everything has a price. A budget with
        # three unpriced components is not "fitting" -- it is incomplete, and
        # reporting it as fitting is how somebody tenders below cost.
        'fits': gap >= 0 and not unpriced,
        'complete': not unpriced,
        'gap': str(_money(gap)),
        'over_by': str(_money(-gap)) if gap < 0 else '0.00',
        'unpriced': unpriced,
        'by_kind': {kind: str(_money(value)) for kind, value in by_kind.items()},
    }


def explain(priced, summary, boq_quantity, boq_rate):
    """Why it does not fit, in terms of specific components.

    Returns a list of sentences. Empty when the budget fits and is complete --
    there is nothing to explain, and saying "this fits comfortably" about a
    figure the reader can see is padding.

    The ranking is by **cost**, not by overrun share, because a component
    cannot individually "cause" an overrun -- the total does. What a person can
    act on is "these two are 70% of your cost", which is a true statement about
    where the money is and points at the decisions that would change it.
    """
    lines = []

    if summary['unpriced']:
        names = ', '.join(summary['unpriced'][:5])
        more = (f' and {len(summary["unpriced"]) - 5} more'
                if len(summary['unpriced']) > 5 else '')
        lines.append(
            f'No rate is known for {names}{more}, so this budget is '
            f'incomplete — the real total will be higher than '
            f'{_grouped(summary["planned"])}.'
        )

    planned = Decimal(summary['planned'])
    if planned <= 0:
        return lines

    over = Decimal(summary['over_by'])
    if over > 0:
        per_unit_planned = planned / Decimal(str(boq_quantity))
        lines.append(
            f'This comes to {_grouped(summary["planned"])} against a BOQ line '
            f'of {_grouped(summary["allowed"])} — over by '
            f'{_grouped(summary["over_by"])}. That is '
            f'{_grouped(per_unit_planned)} per unit against a BOQ rate of '
            f'{_grouped(boq_rate)}.'
        )

        # The components worth naming: the big ones, in order, until most of
        # the cost is accounted for.
        ranked = sorted(
            (component for component in priced if component.get('cost')),
            key=lambda component: Decimal(component['cost']),
            reverse=True,
        )
        named = []
        for component in ranked:
            cost = Decimal(component['cost'])
            share = cost / planned
            if share < MATERIAL_SHARE and named:
                break
            source = component.get('rate_source_label') or 'no source recorded'
            named.append(
                f'{component.get("name")} is '
                f'{(share * 100).quantize(Decimal("1"))}% of it '
                f'({_grouped(component["cost"])}, {source})'
            )
            if len(named) >= 3:
                break
        if named:
            lines.append('Most of the cost is ' + '; '.join(named) + '.')

    return lines
