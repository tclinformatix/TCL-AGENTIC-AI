"""Where a running extraction says how far it has got.

Redis, not the database row, for the line a browser polls. The row already
carries `pages_done` and is the durable record; this is the sentence a person
reads while they wait, and it changes several times per page. Writing it to
Postgres would mean an UPDATE per page purely to move a string.

It is deliberately *only* the narration. Nothing reads state back out of here
to decide anything -- if Redis is empty the extraction is still correct and the
review screen still works, it just says "reading..." instead of "page 7 of 18".
A progress channel that can break the thing it reports on is worse than none.
"""
import json
import logging

from django.core.cache import cache

logger = logging.getLogger('nexora_ai.agent')

#: Long enough to outlive a slow document, short enough that abandoned runs do
#: not accumulate. The durable record is the row; this is a courtesy.
TTL = 60 * 60


def _key(extraction_id):
    return f'boq:progress:{extraction_id}'


def publish(extraction_id, done, total, note='', status='reading'):
    """Record where this extraction has got to. Never raises."""
    try:
        cache.set(_key(extraction_id), json.dumps({
            'done': done,
            'total': total,
            'percent': int(done * 100 / total) if total else 0,
            'note': note,
            'status': status,
        }), TTL)
    except Exception:
        logger.warning('Could not publish ingestion progress', exc_info=True)


def read(extraction_id):
    """The last thing published, or ``None``."""
    try:
        raw = cache.get(_key(extraction_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def clear(extraction_id):
    try:
        cache.delete(_key(extraction_id))
    except Exception:
        pass
