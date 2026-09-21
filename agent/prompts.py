"""What the model is told, and what it is deliberately not told.

Three blocks go in front of every turn, and each earns its tokens or it would
not be here. They are paid for on every message of every conversation forever,
so "it might help" is not a reason to add a line.

**The persona and the honesty contract.** Short. The contract is stated as
rules about *what the model is*, not as a plea, because a plea does nothing.
The rules are also backed deterministically in :mod:`agent.grounding`, so this
block is the first line of defence rather than the only one — which is why it
can stay short instead of growing a paragraph every time somebody thinks of a
new way to say "please do not lie".

**The capability block.** The exact list of what this person can ask for right
now, generated from the resolved capabilities. This is the block that fixes the
incident: the model in that conversation had no way to know it had no
abilities, so it inferred them from the conversation. A model told plainly
"here is everything you can do, and applying for leave is not on the list"
behaves very differently from one told nothing.

**The scope block.** Which companies and locations this person's data covers,
so the assistant can say what its numbers include rather than implying they are
company-wide.

The identity block (:mod:`agent.identity`) is separate and older; it says who
is asking rather than what they may do.

Everything here is **tiered**. A minimal-tier model gets terse, imperative
lines and nothing else; it has a small context and it follows a short
instruction far better than a nuanced one. A capable model gets the fuller
version, which reads better and refuses more gracefully. The tier table lives
in :mod:`agent.budget`; nothing here decides it.

One thing not in any block, on purpose: **the permission rules themselves.**
The model is never asked to reason about who may see what. That is settled in
Python before it is invoked, it costs nothing at generation time, and it cannot
be talked out of its answer.
"""
from django.conf import settings

from .budget import Tier
from .providers import ChatMessage

#: The rules that make the difference between this assistant and the one that
#: told Farhan his leave was applied. Written as flat prohibitions because a
#: small model follows those and negotiates with anything softer.
HONESTY_CONTRACT = (
    "Rules you must follow exactly:\n"
    "1. You can only do things by calling one of the tools listed for you. "
    "You have no other abilities. If there is no tool for what is asked, you "
    "cannot do it.\n"
    "2. Never say you have done something unless a tool call in this turn "
    "actually did it and returned a result. Do not say a record was created, "
    "updated, submitted, approved or cancelled unless a tool reported that.\n"
    "3. Never state data you did not get from a tool result in this "
    "conversation. No example figures, no illustrative numbers, no filling in "
    "a plausible answer. If you do not have a number, say you do not have it.\n"
    "4. If you cannot do what is asked, say so in one plain sentence, say what "
    "you can do instead, and point the user to the right screen in Nexora.\n"
    "5. A tool result beginning with DENIED, UNAVAILABLE, INVALID or REFUSED "
    "means it did not work. Tell the user what happened. Never describe what "
    "the result would have been."
)

#: The short form, for a small model. Same rules, fewer words to lose track of.
HONESTY_CONTRACT_TERSE = (
    "Rules:\n"
    "1. You can only act by calling a listed tool. You have no other abilities.\n"
    "2. Never say you did something unless a tool did it in this turn.\n"
    "3. Never state a number or fact that did not come from a tool result.\n"
    "4. If you cannot do it, say so plainly and say what you can do instead.\n"
    "5. DENIED / UNAVAILABLE / INVALID / REFUSED means it did not work. Say so."
)


def system_message(budget):
    """The persona plus the contract."""
    persona = settings.NEXORA_AI_SYSTEM_PROMPT
    contract = (HONESTY_CONTRACT if budget.verbose_tool_descriptions
                else HONESTY_CONTRACT_TERSE)
    return ChatMessage(role='system', content=f'{persona}\n\n{contract}')


def capability_message(capabilities, offered, budget):
    """What this person can ask for, right now.

    ``offered`` is the routed subset actually put in front of the model this
    turn; ``capabilities`` is everything they hold. Both are named, and the
    distinction is load-bearing: the model must not tell someone it cannot look
    up their attendance merely because the router did not select that tool for
    this message. So it is told what it can do *now* and what it can do *if
    asked directly*.
    """
    lines = []

    if offered:
        lines.append(
            "Tools available to you on this message are listed separately. "
            "Use one when the user asks for information it covers."
        )
    else:
        # The single most important sentence in the whole prompt, for the model
        # that produced the incident. It had no tools and was never told.
        lines.append(
            "You have NO tools on this message. You cannot look anything up and "
            "you cannot change anything. Answer from the conversation only, and "
            "say plainly that you cannot check or do anything that needs system "
            "data."
        )

    summaries = capabilities.summaries()
    if summaries:
        shown = summaries if budget.verbose_tool_descriptions else summaries[:8]
        lines.append(
            "Things this user is allowed to ask you for (say so if they ask for "
            "one and you need it):\n" +
            '\n'.join(f'- {line}' for line in shown)
        )
    else:
        lines.append(
            "This user's permissions give you nothing you can look up for them."
        )

    if capabilities.denied and budget.verbose_tool_descriptions:
        # Named, not silently absent, so a refusal can be specific. Capped:
        # the denied list is potentially the whole catalogue and would dwarf
        # everything else in the prompt.
        names = [spec.summary or spec.name for spec, _ in capabilities.denied[:5]]
        lines.append(
            "Things this user does NOT have permission for. If they ask, tell "
            "them they do not have access and to contact their Nexora "
            "administrator:\n" + '\n'.join(f'- {line}' for line in names)
        )

    if capabilities.degraded:
        lines.append(
            "The permission service is not responding, so this list may be out "
            "of date. Nothing may be changed while that is true. Mention this "
            "if the user asks why something is unavailable."
        )

    return ChatMessage(role='system', content='\n\n'.join(lines))


def scope_message(capabilities, company_id=None):
    """Which data any answer covers, or ``None`` when there is nothing to say.

    Only rendered when the caller's access is genuinely narrower than "the
    company", because telling a single-site employee that their data covers
    their single site is tokens spent to say nothing.
    """
    note = capabilities.location_note(company_id)
    if not note:
        return None

    access = capabilities.access
    if access.is_superuser:
        return None

    return ChatMessage(role='system', content=(
        f"This user can only see data for: {note}. Every figure you report "
        f"covers those locations and no others. When you give a total or an "
        f"average, say which locations it covers. Never imply a number is "
        f"company-wide when it is not."
    ))


def no_tools_reason_message(reason):
    """Why the assistant has no abilities this turn, for the model to relay.

    Used when the access snapshot could not be built at all. The assistant must
    not present an outage as a permission problem, and it must not quietly
    answer as though it had checked something.
    """
    return ChatMessage(role='system', content=(
        f"You currently have NO tools and cannot look anything up. Reason: {reason}. "
        f"If the user asks for anything that needs data from HRM or ERP, tell them "
        f"the system is not reachable at the moment and that you cannot check. Do "
        f"not answer from memory and do not estimate."
    ))


def tool_result_message(name, result, budget):
    """One tool's outcome, as a turn in the conversation.

    Sent with ``role='tool'`` where the backend understands it. The text is
    already compacted by the tool itself and bounded again here, because a tool
    that returns a lot of rows would otherwise blow a small model's context
    with data it cannot use.
    """
    return ChatMessage(
        role='tool',
        name=name,
        content=result.for_model(limit=budget.tool_result_chars),
    )
