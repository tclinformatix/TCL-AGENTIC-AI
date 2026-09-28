"""Asking the model what a unit of work consumes.

Thin, like `agent.ingestion.extractor` and for the same reasons: the model is
asked one narrow question, the reply is parsed defensively, and everything that
decides whether the answer is usable happens elsewhere in Python.

What is enforced here rather than trusted to the prompt: **any price the model
emits is dropped**. The prompt says not to give one four different ways, and a
model asked to budget something will still occasionally attach a rate. Removing
the field is the difference between a rule and a request.
"""
import json
import logging
import re
from decimal import Decimal, InvalidOperation

from asgiref.sync import async_to_sync
from django.conf import settings

from agent.providers import get_provider
from agent.providers.base import ChatMessage

from . import prompts

logger = logging.getLogger('nexora_ai.agent')

_FENCE = re.compile(r'```(?:json)?\s*(.*?)\s*```', re.DOTALL)

KINDS = ('raw_material', 'service', 'overhead')

#: Anything a model might call a price. Dropped from every component before it
#: leaves this module -- see the module docstring.
PRICE_KEYS = ('rate', 'price', 'cost', 'unit_rate', 'unit_price', 'amount',
              'total', 'total_cost', 'estimated_cost')


class CannotDecompose(Exception):
    """The line could not be broken down. Carries something to tell the user."""


def _provider():
    return get_provider(
        max_tokens=int(getattr(settings, 'LLM_EXTRACTION_MAX_TOKENS', 8192)),
        temperature=0,
    )


def _parse(text):
    raw = (text or '').strip()
    if not raw:
        raise CannotDecompose('The model returned nothing.')

    candidates = [raw]
    fenced = _FENCE.search(raw)
    if fenced:
        candidates.append(fenced.group(1))
    start, end = raw.find('{'), raw.rfind('}')
    if start != -1 and end > start:
        candidates.append(raw[start:end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    raise CannotDecompose('The model did not return readable JSON.')


def _number(value):
    if value is None or value == '':
        return None
    try:
        amount = Decimal(str(value).replace(',', '').strip())
    except (InvalidOperation, TypeError):
        return None
    # A coefficient of zero or less is not a component, it is a mistake.
    return amount if amount > 0 else None


def normalise(parsed):
    """``(components, needs)`` — cleaned, with every price stripped out."""
    raw = parsed.get('components')
    if not isinstance(raw, list):
        raw = []

    components = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = (entry.get('name') or '').strip()
        per_unit = _number(entry.get('per_unit'))
        if not name or per_unit is None:
            continue

        kind = (entry.get('kind') or '').strip().lower().replace(' ', '_')
        if kind not in KINDS:
            # Not dropped and not guessed at cleverly: raw_material is what
            # most components are, and ERP requires one of the three.
            kind = 'raw_material'

        dropped = [key for key in PRICE_KEYS if entry.get(key) not in (None, '')]
        if dropped:
            logger.info('Dropped invented price field(s) %s from %r',
                        ', '.join(dropped), name)

        components.append({
            'name': name,
            'kind': kind,
            'unit': (entry.get('unit') or '').strip() or None,
            'per_unit': str(per_unit),
            'basis': (entry.get('basis') or '').strip(),
        })

    needs = parsed.get('needs')
    if isinstance(needs, str):
        needs = [needs]
    elif not isinstance(needs, list):
        needs = []

    return components, [str(need) for need in needs if need]


def decompose(description, unit, quantity, item_name='', provider=None):
    """``(components, needs)`` for one BOQ line."""
    provider = provider or _provider()
    messages = [
        ChatMessage(role='system', content=prompts.DECOMPOSE_SYSTEM),
        ChatMessage(role='user', content=prompts.decompose_instruction(
            description, unit, quantity, item_name,
        )),
    ]

    try:
        chunk = async_to_sync(provider.complete)(messages)
    except Exception as exc:
        raise CannotDecompose(f'The breakdown could not be worked out. ({exc})')

    components, needs = normalise(_parse(chunk.text))
    if not components:
        raise CannotDecompose(
            'This item could not be broken down from its description. '
            + (' '.join(needs) if needs else '')
        )
    return components, needs
