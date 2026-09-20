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
"""
from django.conf import settings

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


def build_messages(history, attachments=None, conversation=None):
    """Turn stored rows into the message list a provider takes.

    ``history`` is oldest-first and already trimmed by the caller, which is the
    one that can trim it in the database rather than in Python.
    """
    messages = [system_message()]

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
