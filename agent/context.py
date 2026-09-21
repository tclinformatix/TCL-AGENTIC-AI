"""Assembling the prompt.

Two rules govern everything here, and both are about cost rather than quality:

* **History is capped** at ``LLM_MAX_CONTEXT_MESSAGES``, and everything older
  is represented by the conversation's rolling summary instead. An uncapped
  prompt grows with every turn, so the hundredth message in a thread would cost
  many times the first; on a self-hosted model that cost is paid in your own
  CPU, on every turn, forever. Dropping the old turns outright would be cheap
  too, but then the assistant forgets what it was asked twenty messages ago,
  which is exactly when a user notices. The summary buys both.
* **Attachment text is capped** at ``MAX_EXTRACTED_TEXT_CHARS``. A 200-page PDF
  must not become a 200-page prompt.

Both caps keep the *most recent* content, because that is what the current
question is about.

The one thing here that is *not* about cost is the identity block, and it pays
for itself: a few dozen tokens saying who is asking removes a round of "which
employee do you mean?" from a large share of conversations.
"""
from django.conf import settings

from .identity import identity_message
from .providers import ChatMessage


def system_message():
    return ChatMessage(role='system', content=settings.NEXORA_AI_SYSTEM_PROMPT)


def summary_message(conversation):
    """The compacted earlier history, if there is any.

    A system message, not an assistant one: it is a note *about* the
    conversation rather than a thing anyone said, and presenting it as the
    assistant's own words invites the model to quote it back.
    """
    summary = (conversation.summary or '').strip()
    if not summary:
        return None
    return ChatMessage(
        role='system',
        content=(
            "Summary of the earlier part of this conversation, for context. "
            "Do not quote it back to the user:\n\n" + summary
        ),
    )


def build_messages(history, attachments=None, conversation=None,
                   user=None, profile=None, system=None):
    """Turn stored rows into the message list a provider takes.

    ``history`` is oldest-first and already trimmed by the caller, which is the
    one that can trim it in the database rather than in Python.

    ``user`` and ``profile`` produce the block describing who is asking (see
    :mod:`agent.identity`). It sits directly after the system prompt and before
    the summary, so the persona is established, then the person, then what has
    been said -- and so that a long conversation cannot push the model's sense
    of who it is talking to out of the window.

    ``system`` overrides the plain persona block. The agent loop passes the
    tier-aware one from :mod:`agent.prompts`, which carries the honesty
    contract as well; the bare :func:`system_message` remains the default so
    the compaction task and the title task, which have no agent to run, do not
    each have to know about budgets.
    """
    messages = [system or system_message()]

    if user is not None:
        caller = identity_message(user, profile)
        if caller:
            messages.append(caller)

    if conversation is not None:
        compacted = summary_message(conversation)
        if compacted:
            messages.append(compacted)

    for row in history:
        # A failed turn is not context. Replaying "the assistant errored" as if
        # the assistant had said it teaches the model to produce error text.
        if row.role == 'assistant' and row.status in ('failed', 'pending'):
            continue
        if not row.content and not row.tool_calls:
            continue
        messages.append(ChatMessage(
            role=row.role,
            content=row.content,
            tool_calls=row.tool_calls or None,
            tool_call_id=row.tool_call_id or None,
        ))

    document_text = attachment_context(attachments or [])
    if document_text:
        # As a system message rather than appended to the user's own text: the
        # file's contents are data the model should consult, not words the user
        # typed, and blurring that is how a document's contents get treated as
        # an instruction.
        messages.append(ChatMessage(role='system', content=document_text))

    return messages


def attachment_context(attachments):
    """The text pulled out of attached files, bounded and labelled."""
    limit = getattr(settings, 'MAX_EXTRACTED_TEXT_CHARS', 20000)
    parts = []
    used = 0

    for attachment in attachments:
        text = (attachment.extracted_text or '').strip()
        if not text:
            continue
        remaining = limit - used
        if remaining <= 0:
            break
        excerpt = text[:remaining]
        used += len(excerpt)
        truncated = ' (truncated)' if len(excerpt) < len(text) else ''
        parts.append(f'--- {attachment.original_name}{truncated} ---\n{excerpt}')

    if not parts:
        return ''

    return (
        "The user attached the following file(s). Use their contents to answer, "
        "and say so if the answer is not in them.\n\n" + '\n\n'.join(parts)
    )


def history_limit():
    return getattr(settings, 'LLM_MAX_CONTEXT_MESSAGES', 20)
