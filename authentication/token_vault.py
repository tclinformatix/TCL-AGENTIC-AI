"""Where a user's token lives while work is done on their behalf.

The agent will do things that outlast a request -- a long tool chain, a
scheduled follow-up, a retried call. Those run in Celery, and they need the
caller's HRM token, because everything this service does downstream is done as
that person.

What must not happen is the obvious thing: putting the JWT in the task
arguments, which go into the broker and into the result backend, or in a column
next to the conversation. A JWT in Postgres is a bearer credential at rest with
no expiry and no rotation, readable by anyone who can read a backup.

So the token goes into Redis under an opaque handle, for no longer than the
token itself is valid, and the task carries the handle. Worst case for a leaked
handle is that it stops working when the token does; worst case for a leaked
database is nothing.
"""
import logging
import secrets

from django.conf import settings
from django.core.cache import cache

from .client import _seconds_until_expiry

logger = logging.getLogger('nexora_ai.auth')

VAULT_PREFIX = 'nexora_ai_vault:'


def store(token):
    """Put a token in the vault and return its handle.

    Returns ``None`` for a token that is already expired -- there is nothing
    worth storing, and a task that receives ``None`` fails immediately rather
    than at the far end of a chain.
    """
    if not token:
        return None

    ttl = getattr(settings, 'TOKEN_VAULT_TTL', 3600)
    remaining = _seconds_until_expiry(token)
    if remaining is not None:
        # Never outlive the token. A handle that still resolves to a dead token
        # just moves the failure later, into the middle of some task.
        ttl = min(ttl, remaining)
    if ttl <= 0:
        return None

    handle = secrets.token_urlsafe(32)
    cache.set(f'{VAULT_PREFIX}{handle}', token, ttl)
    return handle


def resolve(handle):
    """The token behind a handle, or ``None`` if it has expired or never existed."""
    if not handle:
        return None
    return cache.get(f'{VAULT_PREFIX}{handle}')


def discard(handle):
    """Drop a handle early -- on logout, or when a task chain finishes."""
    if handle:
        cache.delete(f'{VAULT_PREFIX}{handle}')
