"""One page in, structured rows out.

The only place in this package a language model is involved, and it is kept
deliberately small: build a message, call the provider, parse JSON, hand the
rows to the arithmetic gate. Everything that decides whether the result can be
believed lives in :mod:`.arithmetic`, not here.

Three things this module exists to get right.

**The reply is JSON, and models garnish JSON.** Even told "no markdown fences",
a model sometimes produces them, and sometimes a sentence of preamble. Parsing
has to survive all of it, because a page that read perfectly and then failed on
a stray ```json is a page paid for and thrown away.

**A page is the unit of failure.** One unreadable page must not lose the other
seventeen. Every call is independent, returns what it got, and records what
went wrong on that page alone.

**Non-streaming, from synchronous code.** The rest of this service streams
because a person is watching a sentence appear. Nobody watches JSON arrive, and
a partial parse is worthless, so this waits for the whole reply via
``LLMProvider.complete``.

That method is a coroutine and this module is called from a Celery task, which
is ordinary synchronous code -- so it is driven with ``async_to_sync``, never
``asyncio.run``. The reason is written up in ``CLAUDE.md`` §3: ``asyncio.run``
starts a bare event loop with no asgiref context, so every ``sync_to_async`` ORM
call underneath it runs on an unrelated thread, outside the caller's
transaction. ``async_to_sync`` routes those back to the calling thread.
"""
import json
import logging
import re

from asgiref.sync import async_to_sync
from django.conf import settings

from agent.providers import get_provider
from agent.providers.base import ChatMessage, ProviderError, image_part

from . import prompts

logger = logging.getLogger('nexora_ai.agent')

#: A fenced block, with or without a language tag.
_FENCE = re.compile(r'```(?:json)?\s*(.*?)\s*```', re.DOTALL)


class PageUnreadable(Exception):
    """This page could not be turned into rows. Others may still be fine."""


def _vision_provider():
    """The provider, on the vision model.

    `LLM_VISION_MODEL` defaults to `LLM_MODEL`, so this is the ordinary
    provider unless an operator has pointed extraction somewhere else -- at a
    cheaper model for a bulk re-read, or at a vision-capable one when the chat
    model is not.
    """
    return get_provider(
        model=getattr(settings, 'LLM_VISION_MODEL', None) or settings.LLM_MODEL,
        max_tokens=int(getattr(settings, 'LLM_EXTRACTION_MAX_TOKENS', 8192)),
        # Transcription, not composition. The default chat temperature exists
        # to make prose read naturally; here it is only a chance to render a
        # digit differently on two runs of the same page.
        temperature=0,
    )


def parse_reply(text):
    """The JSON object in a model reply, however it was dressed up.

    Tried in order: the whole reply, a fenced block, the outermost braces. The
    last is the one that saves a page when the model opens with "Here is the
    transcription:" -- which it was told not to do and occasionally does.
    """
    raw = (text or '').strip()
    if not raw:
        raise PageUnreadable('The model returned nothing for this page.')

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
        # A model that returned the rows array on its own rather than the
        # envelope. Recoverable, and the alternative is discarding a page that
        # was read correctly.
        if isinstance(parsed, list):
            return {'rows': parsed}

    raise PageUnreadable('The model did not return readable JSON for this page.')


def normalise_page(parsed, page_number):
    """The parsed reply as ``(rows, section, stated_total, unclear)``.

    Every row is stamped with its page, which is what lets a reviewer find a
    questionable line in the original and what makes a re-read of one page
    possible without re-reading the document.
    """
    if not isinstance(parsed, dict):
        raise PageUnreadable('The model returned the wrong shape for this page.')

    section = parsed.get('bill_section') or None
    stated_total = parsed.get('stated_total') or None

    unclear = parsed.get('unclear')
    if isinstance(unclear, str):
        unclear = [unclear]
    elif not isinstance(unclear, list):
        unclear = []

    raw_rows = parsed.get('rows')
    if not isinstance(raw_rows, list):
        # Not an error. Rule 10: a cover page or a signature page has no rows,
        # and calling that a failure would fail four pages of every document.
        raw_rows = []

    rows = []
    for entry in raw_rows:
        if not isinstance(entry, dict):
            continue
        description = (entry.get('description') or '').strip()
        # A row with no description is not a line item -- it is a stray cell or
        # a subtotal that slipped past rule 5.
        if not description:
            continue
        rows.append({
            'sl_no': entry.get('sl_no'),
            'item_code': entry.get('item_code'),
            'parent_code': entry.get('parent_code'),
            'description': description,
            'unit': entry.get('unit'),
            'quantity': entry.get('quantity'),
            'rate': entry.get('rate'),
            'amount': entry.get('amount'),
            'bill_section': entry.get('bill_section') or section,
            'page': page_number,
        })

    return rows, section, stated_total, [str(note) for note in unclear if note]


def read_image_page(png_bytes, page_number, total_pages, section_so_far=None,
                    provider=None):
    """Transcribe one rasterised page. The paid path."""
    provider = provider or _vision_provider()
    messages = [
        ChatMessage(role='system', content=prompts.EXTRACTION_SYSTEM),
        ChatMessage(role='user', content=[
            {'type': 'text',
             'text': prompts.page_instruction(page_number, total_pages, section_so_far)},
            image_part(png_bytes),
        ]),
    ]
    return _call(provider, messages, page_number)


def read_text_page(text, page_number, total_pages, section_so_far=None,
                   provider=None):
    """Transcribe one page of a PDF that had a readable text layer. Free of
    image tokens, and the route a generated BOQ takes."""
    provider = provider or _vision_provider()
    messages = [
        ChatMessage(role='system', content=prompts.EXTRACTION_SYSTEM),
        ChatMessage(role='user', content=prompts.text_page_instruction(
            page_number, total_pages, text, section_so_far,
        )),
    ]
    return _call(provider, messages, page_number)


def _call(provider, messages, page_number):
    try:
        # `complete` returns a DONE StreamChunk carrying the whole reply, not a
        # string -- the usage counts on it are what tell an operator what a
        # document cost.
        chunk = async_to_sync(provider.complete)(messages)
        reply = chunk.text
    except ProviderError:
        # Kept as-is rather than wrapped: the pipeline needs `retryable` to
        # decide between backing off and giving up on the page, and a rate
        # limit is the common case on a metered key.
        raise
    except Exception as exc:
        logger.warning('Extraction failed on page %s', page_number, exc_info=True)
        raise PageUnreadable(f'Page {page_number} could not be read. ({exc})')

    rows, section, stated_total, unclear = normalise_page(
        parse_reply(reply), page_number,
    )
    return {
        'rows': rows,
        'section': section,
        'stated_total': stated_total,
        'unclear': unclear,
        'usage': chunk.usage.to_dict() if chunk.usage else None,
    }
