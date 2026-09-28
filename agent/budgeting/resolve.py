"""Matching a component the model named to an Item the ERP has.

`BOQBudgetingLine.boq_item` is a hard foreign key and ERP's bulk spec resolves
it by **exact SKU**, so "Cement OPC 42.5N" has to become a SKU before anything
can be budgeted. Nothing here guesses: the matching rule is the same one
`leave_self._match_policy` uses for leave types, and for the same reason --
picking the first of two plausible cements is how a budget quietly prices the
wrong material.

An unmatched component is **kept**, with no item and no rate. It still appears
on the card, still counts as a gap, and still stops the budget being reported
as fitting. Dropping it would make the budget look complete and cheap at the
same time, which is the worst pair of errors available here.
"""
import logging

from agent.tools.catalog._erp_http import get

logger = logging.getLogger('nexora_ai.agent')

SEARCH = '/api/inventory-management/item/search/'


#: Words that describe a material rather than name it. Dropped when narrowing
#: a search, because they are exactly what a catalogue leaves out.
_QUALIFIERS = frozenset("""
grade type class standard ordinary portland local imported approved quality
fine coarse clean mixing placing
""".split())


def _one_search(term, context, company_id):
    try:
        payload = get(SEARCH, context, {
            'company_id': company_id, 'q': term, 'limit': 25,
        }) or {}
    except Exception:
        logger.info('Item search failed for %r', term, exc_info=True)
        return None
    found = payload.get('results')
    return found if isinstance(found, list) else None


def _narrowings(term):
    """The search terms to try, most specific first.

    An estimator names a material in full — "Cement OPC 42.5N", "Coarse sand
    FM 2.5", "20mm stone chips" — and a store catalogue holds "Cement",
    "Sand", "Stone". A substring search for the full phrase matches nothing at
    all, so every component came back unresolved and budgets that should have
    priced perfectly ordinary materials priced none of them.

    So the phrase is progressively shortened: the whole thing, then its
    meaningful words without the qualifiers, then the head noun on its own.
    **Specific first** matters — if the catalogue really does hold "Cement OPC
    42.5N" that wins, and the generic fallback is only reached when nothing
    better exists.
    """
    text = ' '.join(str(term or '').replace('-', ' ').split())
    if not text:
        return []

    tries = [text]
    words = [w for w in text.split() if w]

    # Words that are not a measurement, a grade code, or a qualifier: what is
    # left is usually the material itself.
    nouns = [
        w for w in words
        if w.lower() not in _QUALIFIERS
        and not any(ch.isdigit() for ch in w)
        and len(w) > 2
    ]
    if nouns and nouns != words:
        tries.append(' '.join(nouns))
    if nouns and len(nouns) > 1:
        # The head noun. "stone chips" -> "stone"; "sand FM 2.5" -> "sand".
        tries.append(nouns[0])

    seen = set()
    return [t for t in tries if not (t.lower() in seen or seen.add(t.lower()))]


def _candidates(term, context, company_id):
    """Rows for the most specific phrasing that finds anything.

    ``None`` still means the search itself failed, which is a different thing
    from finding nothing and has to stay distinguishable.
    """
    unavailable = True
    for attempt in _narrowings(term):
        found = _one_search(attempt, context, company_id)
        if found is None:
            continue
        unavailable = False
        if found:
            return found
    return None if unavailable else []


def _pick(term, candidates):
    """``(item, alternatives)``. ``item`` is ``None`` when it is not clear."""
    if not candidates:
        return None, []

    needle = term.strip().lower()

    exact = [c for c in candidates if (c.get('name') or '').lower() == needle]
    if len(exact) == 1:
        return exact[0], []

    # Every word of the search term present in the name. "20mm stone chips"
    # against "Stone chips 20mm downgraded" -- word order differs constantly
    # between an estimator's phrasing and a store's catalogue.
    words = [word for word in needle.replace('-', ' ').split() if len(word) > 2]
    if words:
        scored = []
        for candidate in candidates:
            name = (candidate.get('name') or '').lower()
            hits = sum(1 for word in words if word in name)
            if hits:
                scored.append((hits, candidate))
        scored.sort(key=lambda pair: -pair[0])
        if scored:
            best = scored[0][0]
            leaders = [candidate for hits, candidate in scored if hits == best]
            if len(leaders) == 1:
                return leaders[0], [c for _h, c in scored[1:4]]
            # Two equally good matches is a question, not a coin flip.
            return None, leaders[:4]

    return None, candidates[:4]


def resolve_all(components, context, company_id):
    """Attach an ``item`` to every component that has an unambiguous match.

    Returns ``(components, unresolved)`` where ``unresolved`` lists what needs
    a person -- each with the alternatives found, so the question put to them
    is "which of these" rather than "what did you mean".
    """
    resolved = []
    unresolved = []

    for component in components:
        entry = dict(component)
        name = (component.get('name') or '').strip()
        if not name:
            continue

        candidates = _candidates(name, context, company_id)
        if candidates is None:
            entry['item'] = None
            entry['match_note'] = 'The item catalogue could not be searched.'
            resolved.append(entry)
            unresolved.append({'name': name, 'alternatives': [],
                               'reason': 'unavailable'})
            continue

        item, alternatives = _pick(name, candidates)
        entry['item'] = item
        entry['alternatives'] = alternatives
        if item is None:
            entry['match_note'] = (
                'No single item in your catalogue matches this.'
                if not alternatives else
                'More than one item could be this.'
            )
            unresolved.append({
                'name': name,
                'alternatives': [
                    {'sku': c.get('sku'), 'name': c.get('name')}
                    for c in alternatives
                ],
                'reason': 'ambiguous' if alternatives else 'missing',
            })
        resolved.append(entry)

    return resolved, unresolved


def merge_by_item(components):
    """One line per catalogue item, with the coefficients added up.

    Two components can legitimately be the same material: "mixing water" and
    "curing water" both resolve to Water, "needle vibrator" and "vibrator
    hire" to the same plant line. Sending both is what ERP's budget spec calls
    a duplicate — and it refuses the **whole document**, so five perfectly good
    budget lines were rejected because two of them named one item twice.

    Adding the coefficients is not a workaround, it is the right answer: the
    same material at the same rate, wanted in two places, is one quantity to
    buy. The names are kept together so the card still says what the line
    covers rather than silently dropping one of them.

    Components that resolved to nothing are never merged — two unmatched names
    are two different unknowns, and collapsing them would hide one.
    """
    merged = []
    by_sku = {}

    for component in components:
        item = component.get('item') or {}
        sku = item.get('sku')
        if not sku:
            merged.append(component)
            continue

        first = by_sku.get(sku)
        if first is None:
            entry = dict(component)
            entry['covers'] = [component.get('name')]
            by_sku[sku] = entry
            merged.append(entry)
            continue

        first['per_unit'] = _add(first.get('per_unit'), component.get('per_unit'))
        first['covers'].append(component.get('name'))
        # The line is no longer just the first component's name.
        if len(first['covers']) == 2:
            first['name'] = f"{first['covers'][0]} + {first['covers'][1]}"
        else:
            first['name'] = f"{first['covers'][0]} and {len(first['covers']) - 1} more"

    return merged


def _add(left, right):
    from decimal import Decimal, InvalidOperation

    try:
        return str(Decimal(str(left or '0')) + Decimal(str(right or '0')))
    except (InvalidOperation, TypeError):
        return left
