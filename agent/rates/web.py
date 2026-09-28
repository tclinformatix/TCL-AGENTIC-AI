"""A rate from the open web, when the company has never bought the thing.

Position four in :mod:`agent.budgeting.rates`' ordering, between "an approved
budget" and "ask the user", and it is **off until an operator configures it**.
``NEXORA_AI_RATE_SOURCES`` is empty by default and an empty allowlist means no
fetch is ever made. That is not caution for its own sake:

* An assistant that will fetch any URL a model produces is an SSRF surface
  pointed at the inside of a mesh network. The model never chooses a URL here
  -- it never sees one. The operator names the hosts, the template is theirs,
  and the only thing substituted into it is the material name.
* Everything above this works without it. A half-built crawler that returns a
  confident wrong number is worse than a blank that prompts a question, and a
  wrong rate in a tender is the specific harm this whole feature is arranged
  to avoid.

Three guarantees hold whatever an operator configures:

**The quote is verified in Python.** The model is handed one page's text and
asked to copy a price out of it with the sentence it came from. If that
sentence is not in the fetched text, character for character, the price is
discarded. A model cannot talk its way past a substring check.

**Every web rate is labelled and dated, and reaches the card as a warning
rather than a fact.** ``Fact`` is reserved for numbers this service computed or
read from the company's own records; where a figure came from a stranger's
website, the user must be able to see that at a glance.

**It never blocks a reply.** Short timeout, no retries, failures swallowed. A
missing rate becomes a question for the user, which is a good outcome.
"""
import json
import logging
import re
from datetime import date
from urllib.parse import quote_plus, urlsplit

import requests
from django.conf import settings
from django.core.cache import cache

from agent.providers import ProviderError, get_provider

from . import prompts

logger = logging.getLogger('nexora_ai.agent')

#: One fetch, and it is on the path of a reply somebody is waiting for.
TIMEOUT = 6
#: Bytes read off a page before giving up. A rate page is small; anything this
#: large is a download, not a listing.
MAX_BYTES = 512 * 1024
#: Characters of page text shown to the model. Enough for a price table,
#: bounded so one hostile page cannot become an expensive prompt.
MAX_TEXT = 6000

_TAG = re.compile(r'<(script|style)[^>]*>.*?</\1>', re.S | re.I)
_MARKUP = re.compile(r'<[^>]+>')
_SPACE = re.compile(r'[ \t\r\f\v]+')
_BLANK = re.compile(r'\n{3,}')
_FENCE = re.compile(r'```(?:json)?\s*(.+?)\s*```', re.S)
_NUMBER = re.compile(r'^-?\d+(\.\d+)?$')


class Source:
    """One configured place to look, and the only thing that may be fetched."""

    __slots__ = ('label', 'template', 'host')

    def __init__(self, label, template):
        self.label = label
        self.template = template
        self.host = urlsplit(template).hostname or ''

    def url_for(self, material):
        return self.template.replace('{query}', quote_plus(material))


def sources():
    """The configured allowlist, parsed. Empty means the feature is off.

    Each entry is ``Label|https://host/path?q={query}``. Anything that is not
    an https URL with a hostname is dropped with a warning rather than
    half-honoured: a source that silently became "fetch anything" is the one
    misconfiguration that matters here.
    """
    configured = getattr(settings, 'NEXORA_AI_RATE_SOURCES', None) or []
    parsed = []
    for entry in configured:
        label, _, template = str(entry).partition('|')
        label, template = label.strip(), template.strip()
        if not template:
            # Just a URL, no label. The host is a reasonable name for it.
            label, template = '', label
        split = urlsplit(template)
        if split.scheme != 'https' or not split.hostname or '{query}' not in template:
            logger.warning('Ignoring rate source %r: not an https URL with {query}',
                           entry)
            continue
        parsed.append(Source(label or split.hostname, template))
    return parsed


def enabled():
    return bool(sources())


def text_of(html):
    """Readable text from a page, with the markup and scripts gone."""
    without = _TAG.sub(' ', html or '')
    stripped = _MARKUP.sub(' ', without)
    stripped = (stripped.replace('&nbsp;', ' ').replace('&amp;', '&')
                .replace('&lt;', '<').replace('&gt;', '>').replace('&#39;', "'")
                .replace('&quot;', '"'))
    lines = [_SPACE.sub(' ', line).strip() for line in stripped.splitlines()]
    return _BLANK.sub('\n\n', '\n'.join(line for line in lines if line))


def fetch(url):
    """One page's text, or ``None``. Never raises."""
    try:
        response = requests.get(
            url, timeout=TIMEOUT,
            headers={'User-Agent': 'Nexora-AI/1.0 (+rate lookup)',
                     'Accept': 'text/html,application/xhtml+xml'},
            # A configured source that redirects off its own host is no longer
            # the source the operator allowlisted.
            allow_redirects=False,
            stream=True,
        )
        if response.status_code != 200:
            return None
        kind = (response.headers.get('Content-Type') or '').lower()
        if 'html' not in kind and 'text' not in kind:
            return None
        body = response.raw.read(MAX_BYTES, decode_content=True) or b''
    except Exception:
        logger.info('Rate lookup failed for %s', url, exc_info=True)
        return None
    finally:
        try:
            response.close()
        except Exception:
            pass

    return text_of(body.decode(response.encoding or 'utf-8', errors='replace'))


def read_price(material, unit, page_text):
    """``{rate, currency, unit, quote}`` the model copied off the page, or ``None``.

    The quote is checked against the page here. That check is the reason this
    function may show a model a price at all.
    """
    try:
        chunk = _complete(get_provider(), material, unit, page_text)
    except ProviderError:
        # A rate limit or an outage. A missing rate becomes a question for the
        # user, which is a good outcome; failing the budget would not be.
        return None
    except Exception:
        logger.info('Could not read a rate for %r', material, exc_info=True)
        return None

    parsed = _parse(chunk)
    if not parsed:
        return None

    quote = str(parsed.get('quote') or '').strip()
    rate = str(parsed.get('rate') or '').strip().replace(',', '')
    if not quote or not _NUMBER.match(rate):
        return None
    # The whole safeguard, in one line: the sentence it quoted has to be on the
    # page. Whitespace is normalised on both sides because a table row survives
    # the markup strip with different spacing than the model copied.
    if _SPACE.sub(' ', quote) not in _SPACE.sub(' ', page_text):
        logger.info('Discarded a rate for %r: its quote is not on the page',
                    material)
        return None

    return {
        'rate': rate,
        'currency': str(parsed.get('currency') or '').strip()[:8],
        'unit': str(parsed.get('unit') or '').strip()[:32],
        'quote': quote[:300],
    }


def _complete(provider, material, unit, page_text):
    from asgiref.sync import async_to_sync

    from agent.providers.base import ChatMessage

    return async_to_sync(provider.complete)([
        ChatMessage(role='system', content=prompts.READ_SYSTEM),
        ChatMessage(role='user',
                    content=prompts.read_instruction(material, unit,
                                                     page_text[:MAX_TEXT])),
    ])


def _parse(chunk):
    raw = (getattr(chunk, 'text', None) or '').strip()
    if not raw:
        return None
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
        if isinstance(parsed, dict) and parsed.get('found') is not False:
            return parsed
    return None


def cache_key(material, source):
    cleaned = re.sub(r'[^a-z0-9]+', '-', str(material).lower())[:80]
    return f'nexora_ai:web_rate:{source.host}:{cleaned}'


def lookup(material, unit=None):
    """A web rate for one material, or ``None``. Never raises, never retries.

    Cached per (material, host) so a budget of forty components does not make
    forty requests to the same site on every rebuild -- and so a page that has
    already been read costs nothing the second time.
    """
    configured = sources()
    if not configured or not material:
        return None

    ttl = getattr(settings, 'NEXORA_AI_RATE_CACHE_TTL', 86400)

    for source in configured:
        key = cache_key(material, source)
        cached = cache.get(key)
        if cached is not None:
            # A recorded miss is cached as False, so a material nobody sells is
            # not looked up again on every rebuild.
            return cached or None

        url = source.url_for(material)
        page = fetch(url)
        found = read_price(material, unit, page) if page else None
        if not found:
            cache.set(key, False, ttl)
            continue

        found.update({
            'source': 'web',
            'source_label': source.label,
            'source_url': url,
            'fetched_on': date.today().isoformat(),
        })
        cache.set(key, found, ttl)
        return found

    return None
