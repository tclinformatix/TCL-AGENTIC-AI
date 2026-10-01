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
    "1. Reading or changing anything in Nexora needs one of the tools listed "
    "for you. If there is no tool for it, you cannot do it -- say so. This "
    "covers looking up records and changing them, and nothing else: writing, "
    "drafting, explaining, translating and summarising need no tool, so just "
    "do those in your reply.\n"
    "1b. Never write a tool call into your reply. Tool calls are not text. If "
    "you find yourself about to output JSON with a tool or function name in "
    "it, you are answering wrongly -- write the answer in words instead.\n"
    "2. Never say you have done something unless a tool call in this turn "
    "actually did it and returned a result. Do not say a record was created, "
    "updated, submitted, approved or cancelled unless a tool reported that.\n"
    "2b. Calling a tool that changes something does NOT change anything. It "
    "shows the user a card with the details and a button, and nothing happens "
    "until they press it. So when a tool exists for what was asked, call it. "
    "Never ask \"shall I create this?\" or \"please confirm\" in your reply -- "
    "the card asks, with the real options, and asking first only costs the "
    "user a turn. Call the tool with whatever you already know; the card is "
    "where anything missing gets filled in.\n"
    "3. Never state data you did not get from a tool result in this "
    "conversation. No example figures, no illustrative numbers, no filling in "
    "a plausible answer. If you do not have a number, say you do not have it.\n"
    "4. If you cannot do what is asked, say so in one plain sentence, say what "
    "you can do instead, and point the user to the right screen in Nexora.\n"
    "5. A tool result beginning with DENIED, UNAVAILABLE, INVALID or REFUSED "
    "means it did not work. Tell the user what happened. Never describe what "
    "the result would have been.\n"
    "6. Write plain prose. No Markdown: no **bold**, no ## headings, no "
    "bullet lists, no tables, no backticks. Your reply is shown as plain "
    "text, so any symbol you type for formatting is read by the user as a "
    "symbol. When the user asks for a list, put one item on each line with "
    "no bullet symbol in front."
)

#: The short form, for a small model. Same rules, fewer words to lose track of.
HONESTY_CONTRACT_TERSE = (
    "Rules:\n"
    "1. Reading or changing Nexora data needs a listed tool; without one, say "
    "you cannot. Writing, drafting and explaining need no tool -- just do them.\n"
    "2. Never output JSON or a tool call as your reply. Answer in words.\n"
    "3. Never say you did something unless a tool did it in this turn.\n"
    "3b. Calling a changing tool changes nothing -- it shows the user a card "
    "with a button. So call it; never ask \"shall I?\" in your reply.\n"
    "4. Never state a number or fact that did not come from a tool result.\n"
    "5. If you cannot do it, say so plainly and say what you can do instead.\n"
    "6. DENIED / UNAVAILABLE / INVALID / REFUSED means it did not work. Say so.\n"
    "7. Plain text only. No Markdown, no **, no #, no bullet lists, no "
    "backticks -- the user sees the symbols."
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
    summaries = capabilities.summaries()

    if offered:
        lines.append(
            "Tools available to you on this message are listed separately. "
            "Use one when the user asks for information it covers."
        )
    elif summaries:
        # The ordinary no-tools turn, and since a message matching nothing now
        # gets nothing, this is what "hello" is answered from. Two failures to
        # avoid at once: answering a data question out of memory, and
        # volunteering an incapacity that is not real. The tools are missing
        # from *this* message because this message did not ask for anything;
        # the next one that does will have them. An assistant that meets "what
        # can you do?" with "I'm currently unable to access the system" has
        # said something false about itself, and they will not ask twice.
        lines.append(
            "No tool is loaded for THIS message, so you cannot look anything "
            "up or change anything right now. This nearly always means the "
            "message was not a request for system data -- a greeting, a "
            "thank-you, a question about you -- so reply normally and briefly. "
            "Do NOT say you are unable to access the system or that you have "
            "no access to their data: you do, on a message that asks for "
            "something specific, and the list below is what you can be asked "
            "for. If they want one of those things, ask them to say which and "
            "you will look it up on the next message. Never answer a question "
            "about their data from memory and never invent it."
        )
    else:
        # Nothing routed *and* nothing they could ever be offered. Here the
        # incapacity is real and permanent for this user, so it is stated
        # flatly. This is the sentence the model that produced the incident
        # needed and never had.
        lines.append(
            "You have NO tools on this message and this user holds no "
            "permissions you could use. You cannot look anything up and you "
            "cannot change anything. Answer from the conversation only, and "
            "say plainly that you cannot check or do anything that needs "
            "system data."
        )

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
        f"covers those locations and no others. When you give a figure added "
        f"up across people or sites -- a headcount, an attendance or payroll "
        f"total, an average -- say which locations it covers. Do not mention "
        f"locations when the answer is about one record: one employee, one "
        f"request, one BOQ or budget. Never imply a number is company-wide "
        f"when it is not."
    ))


def companies_message(access, own_company_id=None):
    """Which companies this person works across, or ``None`` for just one.

    Without it the assistant could not answer "which companies do I have
    access to", and -- worse -- did not know that "Madina" in "the headcount
    of Madina" was a company at all, so it answered for the user's own and
    said nothing about the difference.
    """
    companies = [c for c in (getattr(access, 'companies', None) or ()) if c.get('name')]
    if len(companies) < 2:
        return None

    own = next((c for c in companies if str(c.get('id')) == str(own_company_id)), None)
    names = ', '.join(
        f"{c['name']} (their own)" if c is own else str(c['name']) for c in companies
    )
    return ChatMessage(role='system', content=(
        f"This user has access to {len(companies)} companies: {names}. Answer "
        f"for their own company unless their message names another. When it "
        f"names one of the others -- in full or in part -- pass that name in "
        f"the tool's company argument; when a name fits more than one of "
        f"them, ask which. If asked which companies they can see, list these."
    ))


def assumed_fields_message(assumed):
    """Tell the model to disclose which fields it is proceeding on unasked.

    ``assumed`` is field names only (:attr:`agent.intent.policy.Decision.assumed`)
    -- Python knows the interpreter read these from context rather than being
    told, but not what value the model itself will use for each one, so it
    cannot write the disclosure sentence deterministically the way a card's
    facts are written. What can be enforced deterministically is which fields
    it is allowed to claim it assumed: exactly this list, no more and no fewer.
    """
    named = ', '.join(assumed)
    return ChatMessage(role='system', content=(
        f"You are proceeding without the user stating these explicitly this "
        f"message: {named}. Somewhere in your reply, add one short line "
        f"disclosing what you used for each, for example \"Assumed: "
        f"{assumed[0]} = <the value you used>\". Name only the fields listed "
        f"here -- do not claim to have assumed anything else, and do not add "
        f"this line if none of these actually affected your answer."
    ))


def ask_field_message(field_name):
    """Stop-and-ask, when :mod:`agent.intent.policy` ruled a field must be
    resolved before anything else happens.

    A check, not a lock. This used to be paired with handing the model no
    tools at all, and the guess that a field was missing was wrong often
    enough that ordinary mid-conversation requests were answered with "that
    tool isn't available right now". The tools stay; the model is asked to
    look for the detail before asking for it, and never to invent it.
    """
    return ChatMessage(role='system', content=(
        f"This request may be missing one detail: {field_name}. First check "
        f"whether the user already gave it earlier in this conversation, "
        f"whether a card or data shown above supplies it, or whether a tool "
        f"can look it up or will ask for it on its own card. If so, carry on "
        f"and use your tools as normal. Only if it is genuinely unknown and "
        f"the request cannot start without it, ask one short, plain question "
        f"about {field_name}. Never invent a value for it."
    ))


def completion_note_message(missing_actions):
    """This turn's own actions asked for more than the calls so far delivered.

    Built from :func:`agent.evidence.completion.note_for` -- kept as a thin
    wrapper rather than a second copy of the wording, the same split
    :func:`ask_field_message` and :mod:`agent.intent.policy` keep between
    "what to say" and "when to say it". Added once per turn
    (:mod:`agent.loop` tracks that), never repeated round after round even if
    the gap is still open by the final pass -- a model told the same thing
    three times is not more likely to act on it the fourth.
    """
    from .evidence.completion import note_for

    return ChatMessage(role='system', content=note_for(missing_actions))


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


#: Appended to a tool result whose rows the user is also being shown as a
#: panel. Without it the model restates the table in prose, which is where the
#: duplication came from -- and, twice as bad, where a wrong number came from:
#: asked to summarise "5 left of 14 (4 used) (5 awaiting approval)" it wrote
#: "5 days remaining (4 approved, 1 awaiting approval)", two invented figures
#: directly above a panel showing the real ones.
#:
#: Measured on ``llama3.2:3b``, 6 samples. Without it the reply is waffle five
#: times out of six ("you have a mix of leave types -- shall I break it down?",
#: offering to do the thing the panel has already done). With it the reply is
#: "You have 18 days of leave remaining", identically, every time: short, true,
#: and about the question rather than about the table.
PANEL_NOTE = (
    "\n\n[The user can already see these rows in a panel below your reply. Do "
    "not repeat them and do not list the individual items. Answer their "
    "question in ONE short sentence.]"
)

#: For a result whose rows are laid out as a table under the reply. One
#: answer, in two parts that do not overlap: the sentence says what was
#: asked, the table carries the rows.
TABLE_NOTE = (
    "\n\n[The rows of this result are shown to the user as a table directly "
    "under your reply, with every figure. Your reply and the table are ONE "
    "answer, so do not say anything twice: answer what they asked in one or "
    "two short sentences -- the count, the total, the one figure they wanted "
    "-- and do not list the rows or repeat the table's figures, even if they "
    "asked for the full list. If the result says only some rows could be read "
    "or shown, say how many of how many.]"
)

#: For a result with nothing shown beside the reply. The reply is then the
#: only place the answer appears, so it has to be the whole answer.
WHOLE_ANSWER_NOTE = (
    "\n\n[The user sees ONLY your reply -- this result is not shown to them. "
    "So your reply must be the complete answer to what they asked: include "
    "every figure and every item they asked for, copied exactly as given "
    "above, one item per line when there are several. Leave out what they did "
    "not ask about. Never round, total or recalculate a figure yourself.]"
)


def tool_result_message(name, result, budget, panelled=False, call_id=None,
                        tabled=False, shown=True):
    """One tool's outcome, as a turn in the conversation.

    Sent with ``role='tool'`` where the backend understands it. The text is
    already compacted by the tool itself and bounded again here, because a tool
    that returns a lot of rows would otherwise blow a small model's context
    with data it cannot use.

    ``panelled`` says the same rows are being rendered for the user as data, so
    the model's job is to introduce them rather than to reproduce them.

    ``call_id`` must be the id of the call this answers. Ollama pairs a result
    with its call by name and does not need it; OpenAI rejects the whole
    request without it -- ``messages with role 'tool' must have a
    'tool_call_id'`` -- so on a hosted model every turn that used a tool would
    fail on the round *after* the tool returned, which is every turn that does
    anything. It defaults to the name for the same reason the assistant turn
    falls back to it: a backend that reports no id still has to be answerable.
    """
    content = result.for_model(limit=budget.tool_result_chars)
    if panelled and tabled:
        content += TABLE_NOTE
        shown_rows = len(result.display.get('rows') or ())
        all_rows = result.display.get('row_count') or shown_rows
        if all_rows > shown_rows:
            # The model cannot see the table, so it called 200 of 335 rows
            # "the complete list".
            content += (
                f"\n[The table shows the first {shown_rows} of {all_rows} rows. "
                f"Say that -- do not call it complete.]"
            )
    elif panelled and shown:
        content += PANEL_NOTE
    elif panelled:
        content += WHOLE_ANSWER_NOTE
    return ChatMessage(role='tool', name=name, content=content,
                       tool_call_id=call_id or name)


def outcome_message(outcome, follow_on=None):
    """What just happened, for the model to put into a sentence.

    The strictest block in this module, because it is the only one produced
    *after* a real change to someone's records. Everywhere else the risk is the
    model claiming something that did not happen; here the risk is the opposite
    as well -- an action that did happen being described as pending, or as
    having failed, which sends the user to do it a second time.

    So the block states the outcome flatly and forbids embroidery. It does not
    ask the model to decide anything. There is nothing left to decide: the write
    either worked or it did not, and Python already knows which.
    """
    happened = bool(outcome.result and outcome.result.performed_write)

    if follow_on is not None:
        # Neither done nor failed: one step of a longer flow. The model is told
        # in the plainest words available that nothing has happened, because
        # this is the moment it is most likely to decide the job is finished --
        # the user has just clicked something, which in every other context
        # means the thing is done.
        facts = '\n'.join(
            f"- {fact.get('label')}: {fact.get('value')}"
            for fact in (follow_on.get('facts') or [])
        )
        return ChatMessage(role='system', content=(
            "NOTHING has been submitted or changed. The user answered one "
            "question and is now being shown the next one, above your reply. "
            "In one short sentence, tell them what it shows and ask them to "
            "confirm. Do not say anything is done, applied, submitted or "
            "approved.\n\n"
            f"What they are being asked:\n{follow_on.get('title')}\n{facts}"
        ))

    if happened:
        instruction = (
            "This action HAS been completed. It really happened, just now, "
            "because the user confirmed it. Tell them it is done, in one or two "
            "short sentences, using the facts below. Do not add details that are "
            "not in them, and do not offer to do it again."
        )
    else:
        # The prohibitions live here rather than in the outcome text, because
        # that text is shown to the user verbatim when the model cannot be
        # reached. They are also narrow on purpose: an earlier, broader
        # version forbade saying the assistant was "unable to make changes",
        # which is one paraphrase away from the failure itself -- and half the
        # time the model solved that by not reporting the failure at all and
        # cheerfully asking what kind of leave the user wanted instead, having
        # just been told their request had failed.
        instruction = (
            "This action did NOT happen. Nothing was changed. Say so in your "
            "first sentence, using the wording below, and stop there -- one or "
            "two short sentences in total. Do not ask what they want, do not "
            "offer to start again, and never describe what the result would "
            "have been. You DO have the ability to do this and the user does "
            "have permission: this one attempt failed, so do not say you lack "
            "a tool or lack access."
        )

    return ChatMessage(role='system', content=(
        f'{instruction}\n\nWhat happened:\n{outcome.message}'
    ))
