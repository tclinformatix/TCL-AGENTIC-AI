"""What this company has actually paid, and saying so.

The ordering below is the whole module, and it is an ordering by **how well a
figure can be defended**, not by how recent or how convenient it is:

1. the last purchase price from a preferred supplier,
2. any last purchase price,
3. a rate in a budget that was actually approved,
4. a page on a host the operator allowlisted, with the sentence it came from,
5. the user, asked.

A rate from the first three can be pointed at in a review meeting. A rate a
language model recalled cannot, which is why the model is never asked for one
(see :mod:`.prompts`) and why every figure here carries the label of where it
came from all the way onto the card.

Position four is :mod:`agent.rates.web`, and it is **off unless an operator has
named hosts** -- ``NEXORA_AI_RATE_SOURCES`` is empty by default. When it is on,
a web figure is still a different kind of thing from the three above it: it
carries its source and its date, and the card renders it as a warning rather
than a fact, so nobody mistakes a stranger's price list for their own purchase
history.
"""
import logging

from agent.tools.catalog._erp_http import get

logger = logging.getLogger('nexora_ai.agent')

RATE_HISTORY = '/api/inventory-management/item/{sku}/rate-history/'

#: How a source reads on the card. Short, because it sits beside a number in a
#: narrow panel, and specific, because "internal" would tell nobody anything.
SOURCE_LABELS = {
    'last_purchase_price': 'last purchase',
    'approved_budget': 'an approved budget',
}

PREFERENCE = ('last_purchase_price', 'approved_budget')


def price(item, context, company_id, unit=None):
    """``(rate, source, label)`` for one resolved item, or ``(None, None, None)``.

    ``None`` is a real answer and the caller must treat it as one: "we have
    never bought this and nowhere vetted publishes it" leads to asking the
    person for a rate, which is a good outcome. Substituting anything for it
    would be inventing the number this whole module exists to avoid inventing.
    """
    rate, source, label = _from_erp(item, context, company_id)
    if rate is not None:
        return rate, source, label
    return _from_web(item, unit)


def _from_erp(item, context, company_id):
    """What this company has paid, in the order it can be defended."""
    sku = item.get('sku')
    if not sku:
        return None, None, None

    try:
        payload = get(
            RATE_HISTORY.format(sku=sku), context, {'company_id': company_id},
        ) or {}
    except Exception:
        # Not fatal, and not retried. A missing rate becomes a question for the
        # user; a slow one would hold up the whole budget.
        logger.info('No rate history for %s', sku, exc_info=True)
        return None, None, None

    entries = payload.get('entries')
    if not isinstance(entries, list) or not entries:
        return None, None, None

    def rank(entry):
        source = entry.get('source')
        position = PREFERENCE.index(source) if source in PREFERENCE else len(PREFERENCE)
        # A preferred supplier's price is the one this company would actually
        # pay, so it outranks another supplier's within the same source.
        return (position, 0 if entry.get('preferred_supplier') else 1)

    best = sorted(entries, key=rank)[0]
    rate = best.get('rate')
    if rate in (None, ''):
        return None, None, None

    source = best.get('source')
    label = best.get('label') or SOURCE_LABELS.get(source, source)
    if best.get('as_of'):
        label = f'{label}, {best["as_of"]}'
    return rate, source, label


def _from_web(item, unit):
    """A published price, if an operator has allowlisted anywhere to look.

    Searched on the item's **name**, not its SKU: a SKU is this company's
    internal code and means nothing to anybody else's price list.
    """
    from agent.rates import web

    if not web.enabled():
        return None, None, None

    found = web.lookup(item.get('name'), unit)
    if not found:
        return None, None, None

    # The label carries the source and the date onto the card, and
    # `web_source` marks the line so the card can render it as a warning
    # rather than a fact. A figure from a stranger's website must not look
    # like one from this company's own purchase history.
    label = f"{found['source_label']}, {found['fetched_on']}"
    if found.get('unit'):
        label += f", per {found['unit']}"
    return found['rate'], 'web', label


def price_all(components, context, company_id):
    """Price every resolved component. Returns a new list.

    Sequential rather than concurrent on purpose: these are cheap, cached
    lookups against ERP over the mesh, and a burst of forty signed requests
    would be a worse neighbour than it is a faster budget.
    """
    priced = []
    for component in components:
        entry = dict(component)
        item = component.get('item')
        if not item:
            entry['rate'] = None
            entry['rate_source'] = None
            entry['rate_source_label'] = None
            priced.append(entry)
            continue

        rate, source, label = price(item, context, company_id,
                                    unit=component.get('unit'))
        entry['rate'] = rate
        entry['rate_source'] = source
        entry['rate_source_label'] = label
        priced.append(entry)
    return priced
