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


def carried_findings(history, turns=None, limit=None):
    """What earlier tool calls in this conversation found, for follow-ups.

    A turn's tool results are thrown away when the turn ends: only the
    assistant's prose is stored as a message, so the next turn sees the
    sentence "you have 5 days of Medical Leave left" and not the row it came
    from. Ask "and how many of those are awaiting approval?" and the model has
    nothing to answer from -- so it guesses a tool, often the wrong one, and a
    question about your own balance gets answered by the approvals queue.

    So the findings are replayed. They are real HRM data, fetched by a real
    tool call, for this same person, in this same conversation -- the opposite
    of the invented answer :mod:`agent.grounding` exists to stop.

    Two bounds, and both matter. Only the last ``turns`` assistant messages
    contribute, so data goes stale and the model has to look again rather than
    answering 2026 questions from a figure fetched half an hour ago. And the
    whole block is capped at ``limit`` characters, newest first, because this
    rides in every prompt from here on.

    Returns ``None`` when there is nothing to carry, so the caller can tell
    whether the model was given anything -- which is what
    :attr:`agent.grounding.TurnLedger.carried` needs to know.
    """
    turns = turns or getattr(settings, 'NEXORA_AI_CARRIED_FINDING_TURNS', 3)
    limit = limit or getattr(settings, 'NEXORA_AI_CARRIED_FINDING_CHARS', 1500)

    recent = [
        row for row in history
        if row.role == 'assistant' and isinstance(getattr(row, 'blocks', None), dict)
    ][-turns:]

    parts, used = [], 0
    # Newest first: if the cap bites, it should drop the oldest finding rather
    # than truncating the one the current question is most likely about.
    for row in reversed(recent):
        for finding in (row.blocks.get('findings') or []):
            text = (finding.get('text') or '').strip()
            if not text:
                continue
            piece = f"[{finding.get('tool') or 'tool'}] {text}"
            if used + len(piece) > limit:
                break
            parts.append(piece)
            used += len(piece)

    if not parts:
        return None

    return ChatMessage(
        role='system',
        content=(
            "Data already retrieved from Nexora earlier in this conversation, "
            "newest first. This is real data from real tool calls -- you may "
            "answer follow-up questions from it, and you should, rather than "
            "calling a tool again for something already listed here. If the "
            "user asks for something that is not here, call a tool for it.\n\n"
            + "\n\n".join(reversed(parts))
        ),
    )


def build_messages(history, attachments=None, conversation=None,
                   user=None, profile=None, system=None, findings=None):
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

    # Late, but *before* the question rather than after it. Near the end is
    # where a small model attends, so this should not sit up with the persona
    # -- but a system turn placed after the final user turn leaves the chat
    # template with a dangling role, and llama3.2 answers it by emitting the
    # word "assistant" as the first line of its reply.
    if findings is not None:
        cut = len(messages)
        while cut > 0 and messages[cut - 1].role == 'user':
            cut -= 1
        messages.insert(cut, findings)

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
