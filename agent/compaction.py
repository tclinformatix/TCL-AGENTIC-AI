"""Folding an old conversation down to a summary.

The problem this solves: a long-running chat session is valuable -- people come
back to the same thread for days -- but every turn replays the whole history to
the model, so a thread that is useful for a long time becomes expensive for
exactly as long as it is useful. Truncating the history fixes the cost and
breaks the product; the assistant forgets what it was told this morning.

So the old turns are summarised, once, in the background, and the summary
travels with the conversation from then on. Three properties follow, and all
three matter for the storage question:

* **The database is untouched by it.** Nothing is deleted or rewritten;
  ``summary`` and ``summary_through`` are added alongside. Scrolling back shows
  the real messages, in the words they were written in.
* **The prompt stops growing.** Recent turns plus one paragraph, regardless of
  whether the thread is ten turns old or a thousand.
* **It never happens on the request path.** Summarising means another call to
  the model; doing it while someone waits would add seconds to a reply, so it
  runs in Celery after the turn is already delivered.

Compaction is also idempotent and restartable: it recomputes from
``summary_through`` forward, so a task that dies halfway simply runs again.
"""
import logging

from django.conf import settings

logger = logging.getLogger('nexora_ai.agent')


def compact_threshold():
    return getattr(settings, 'CONVERSATION_COMPACT_AFTER_MESSAGES', 30)


def keep_recent():
    """Turns left uncompacted, so the model always has verbatim recent context."""
    return getattr(settings, 'CONVERSATION_KEEP_RECENT_MESSAGES', 12)


def should_compact(conversation):
    return conversation.uncompacted_count >= compact_threshold()


def maybe_compact(conversation):
    """Queue compaction if this conversation has outgrown its window.

    Called after a turn completes. Failure to enqueue is logged and swallowed:
    the reply has already been delivered, and a broker hiccup must not turn a
    successful answer into an error the user sees.
    """
    try:
        if not should_compact(conversation):
            return False
        from conversations.tasks import compact_conversation
        compact_conversation.delay(str(conversation.id))
        return True
    except Exception:
        logger.warning(
            "Could not queue compaction for conversation %s", conversation.id,
            exc_info=True,
        )
        return False


SUMMARY_PROMPT = (
    "Summarise the conversation below so that an assistant rejoining it later "
    "knows what has been discussed and decided.\n\n"
    "Keep: what the user is trying to do, facts they gave about themselves or "
    "their work, decisions reached, and anything still outstanding.\n"
    "Drop: pleasantries, restatements, and anything already superseded.\n"
    "Write plain prose in under {limit} characters. Do not address the user."
)


def build_summary_request(conversation, messages):
    """The message list that asks the model for a summary.

    A separate, minimal prompt rather than the service's own system prompt: the
    assistant persona would produce a reply *to* the conversation instead of a
    description *of* it.
    """
    from .providers import ChatMessage

    limit = getattr(settings, 'CONVERSATION_SUMMARY_MAX_CHARS', 1500)

    transcript = []
    if conversation.summary:
        # Fold the previous summary in, so compaction is cumulative rather than
        # producing a summary that only covers the most recent batch.
        transcript.append(f"[Earlier summary]\n{conversation.summary}")

    for message in messages:
        if not message.content:
            continue
        speaker = 'User' if message.role == 'user' else 'Assistant'
        transcript.append(f"{speaker}: {message.content}")

    return [
        ChatMessage(role='system', content=SUMMARY_PROMPT.format(limit=limit)),
        ChatMessage(role='user', content='\n\n'.join(transcript)),
    ]
