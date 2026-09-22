"""How often one person may ask the assistant to generate.

DRF throttles the endpoints it owns through ``ScopedRateThrottle``, and for a
while that looked like enough. It was not: the view the browser actually uses
is :class:`~conversations.views.ConversationStreamView`, a plain async Django
``View`` -- it has to be, because SSE under ASGI cannot go through DRF's
request/response cycle -- and a plain view has no throttle classes. So the
ceiling was applied to the scripted path nobody uses and not to the streaming
path everybody does.

That gap costs real money now. Generation is the one operation here that
occupies a model for seconds at a time, and against a hosted API it is also the
one that is metered and billed. A single browser tab in a retry loop can spend
a daily quota before anybody notices, and the person who notices first is the
next colleague to open the panel and be told the assistant is unavailable.

So the rate lives in one place -- ``DEFAULT_THROTTLE_RATES['nexora_ai_chat']``,
the number the DRF views were already using -- and both kinds of view read it
from here. The arithmetic mirrors DRF's ``SimpleRateThrottle`` deliberately:
one window, one cache key per person, and a ``Retry-After`` that says when
rather than that they should come back sometime.
"""
import time

from django.conf import settings
from django.core.cache import cache

#: Unlimited. Returned rather than raising so a missing or malformed rate
#: cannot take the assistant down -- a throttle that fails closed would be a
#: worse outage than the one it prevents.
NO_LIMIT = (None, None)


def parse_rate(rate):
    """``'30/min'`` -> ``(30, 60)``. ``(None, None)`` when unset."""
    if not rate:
        return NO_LIMIT
    try:
        count, _, period = str(rate).partition('/')
        seconds = {'s': 1, 'sec': 1, 'm': 60, 'min': 60,
                   'h': 3600, 'hour': 3600, 'd': 86400, 'day': 86400}
        return int(count), seconds[period.strip().lower() or 'min']
    except (ValueError, KeyError):
        return NO_LIMIT


def rate_for(scope):
    rates = getattr(settings, 'REST_FRAMEWORK', {}).get('DEFAULT_THROTTLE_RATES', {})
    return parse_rate(rates.get(scope))


def check(user_id, scope='nexora_ai_chat'):
    """``(allowed, retry_after)`` for one more request by this person.

    ``retry_after`` is seconds until the oldest request in the window falls out
    of it -- the moment there is genuinely room again, not a fixed guess.

    The window is only advanced when the request is allowed. Refusing someone
    must not also count against them: a client that retries on 429 would
    otherwise hold its own window permanently full and lock itself out for as
    long as it kept trying, which is precisely when it most needs to get back in.
    """
    limit, window = rate_for(scope)
    if not limit:
        return True, None

    key = f'throttle:{scope}:{user_id}'
    now = time.time()
    history = [stamp for stamp in (cache.get(key) or []) if stamp > now - window]

    if len(history) >= limit:
        return False, max(1, int(round(history[0] + window - now)))

    history.append(now)
    # Held for one window's length: anything older has already been filtered
    # out above, so keeping it would only occupy memory.
    cache.set(key, history, timeout=window)
    return True, None
