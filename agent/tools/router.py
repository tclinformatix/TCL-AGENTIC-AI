"""Choosing which few tools to put in front of the model.

The catalogue is going to grow. HRM and ERP between them have hundreds of
grantable features, and the number of things people will reasonably want to ask
this assistant is the same order. Handing a model every tool the caller is
allowed to use does not scale in either direction:

* **Cost.** Every tool definition is tokens in the prompt, on every turn,
  whether or not it is relevant. Thirty tools is a few thousand tokens paid on
  every message in every conversation forever. On a self-hosted model that is
  paid in your own CPU.
* **Accuracy.** This is the one that bites first. A small model given four
  well-chosen tools picks the right one nearly always; given thirty it picks
  something plausible-looking, and "plausible-looking" is how you get an
  attendance query answered from the leave tool.

So a deterministic pass narrows the permitted catalogue to the budget's
``max_tools`` before the model sees anything. Lexical scoring — no second model
call, no embedding service, no network. It runs in microseconds and its worst
failure is that a good tool is left out of a turn, which the model handles by
saying it cannot do the thing rather than by doing the wrong thing.

Three properties worth keeping:

**Routing is not authorisation.** It only ever narrows a list that
:mod:`agent.capabilities` has already filtered by permission. A routing bug
makes the assistant less useful; it cannot make it less safe. That separation
is why this can stay a pile of keyword heuristics without anybody losing sleep.

**A tool already used in this conversation keeps a small advantage.** People
ask follow-ups — "and last month?" carries none of the words that selected the
tool the first time. Without this, the second question in every pair routes to
nothing.

**Nothing matched means nothing is offered.** Not a default set -- that was
tried, and it is wrong for a reason worth writing down: a small model calls
whatever it is handed. Offering `leave_balance` as a fallback did not mean "use
this if it is relevant", it meant "do this", and the assistant answered "hello"
with the user's leave balance. The message that matches no tool is usually not
a request for data at all -- a greeting, a thank-you, "what can you do?" -- and
the right reply to those comes from the model with no tools in front of it. A
genuine request the scoring misses costs one turn, and the model still knows
what it could have done, because the prompt lists what this user may ask for
whether or not any tool is offered.
"""
import re

#: Words that carry no selection signal. Kept small on purpose -- this is a
#: relevance heuristic, not an information retrieval system, and an aggressive
#: stop list mostly removes words that were never going to match a trigger.
_STOP = frozenset("""
a an and are as at be been by can could do does did for from get give got had has have
how i if in is it its me my of on or our please should show so tell that the their them
then there these they this to us was we were what when where which who will with would
you your
""".split())

_WORD = re.compile(r"[a-z0-9']+")

#: How many content words a message may have and still count as a follow-up
#: leaning on the previous turn. "and last month?" keeps two; "write in proper
#: format" keeps three and is about something else entirely, as is "can you
#: draft me an email" -- a new subject, whatever the last tool was.
_ELLIPTICAL = 2


#: Words a message can be made *entirely* of and still not be asking for
#: anything: greetings, thanks, acknowledgements, and the handful of questions
#: people put to an assistant about the assistant.
#:
#: Checked as a whole-message test, never word by word -- "no" is in here and
#: "No, I want to apply for casual leave tomorrow" plainly is not small talk.
#:
#: This exists because the continuity bonus below is deliberately generous to
#: short messages, and "hello" is short. Without it, saying hello *after* using
#: a tool would re-offer that tool and, on a small model, re-run it.
_CONVERSATIONAL = frozenset("""
a am are afternoon alright any anyone are assist bye can cheers cool could day
do doing evening fine good goodbye got great hello help hey hi how i is it
later lovely me morning much name nice night no nothing ok okay please right
so sure thank thanks thanx there u up want we welcome what who why yes you your
""".split())

#: Beyond this many words a message is saying something, whatever words it uses.
_SMALL_TALK_WORDS = 6


def is_small_talk(text):
    """Is this message not a request for anything at all?"""
    words = _WORD.findall((text or '').lower())
    if not words or len(words) > _SMALL_TALK_WORDS:
        return False
    return all(word in _CONVERSATIONAL for word in words)


def _terms(text):
    return [w for w in _WORD.findall((text or '').lower()) if w not in _STOP]



def _is_an_answer(text, terms):
    """Does this message read as the answer to a question rather than a new one?

    Two shapes, and between them they cover what people actually type when an
    assistant has just asked them something:

    * **a single unspaced token** -- `250000000`, `2026-10-01`, `RVT-abc-1`,
      `Infrastructure`. A date splits into three terms and a project code into
      three more, so counting terms alone would call a date a sentence; what
      they have in common is that the user typed one thing, not a clause.
    * **an elliptical phrase** -- two content words or fewer, the same bound
      continuity uses. "Purbachal Bridge" is an answer; "now show me the
      attendance report" is a new subject and gets nothing.

    Deliberately not "does it look like a question" or "did the last turn end
    in a question mark": the model's reply is not something this module should
    be parsing, and a question asked without a question mark is common.
    """
    if not (text or '').strip():
        return False
    if len((text or '').strip().split()) == 1:
        return True
    return len(terms) <= _ELLIPTICAL


def score(spec, terms, recent_names=(), text='', has_attachments=False,
          offered_last=()):
    """How well this tool matches what was asked.

    Coarse on single words and sharp on phrases, and the combination is
    deliberate. Single-word scoring was enough when the catalogue held five
    tools that were obviously about different things. It is not enough now that
    a dozen of them are about leave: "leave" scores identically for checking a
    balance, applying, approving and asking who is away, so on a minimal tier --
    four tools in front of the model -- the tie is broken alphabetically, and
    ``apply_for_leave`` wins a question about somebody's balance.

    What actually separates them is the words *around* "leave": **who is on**,
    **apply for**, **approve**, **cancel my**. So a declared phrase scores well
    above any single word, and a tool that matches one is almost always the
    intended one. Single-word scoring stays underneath as the fallback for
    everything a phrase list does not anticipate.

    Still not authorisation (see the module docstring). A phrase that misfires
    costs a turn's usefulness and can cost nothing else.
    """
    total = 0.0

    # A tool that reads documents, on a message that carries one. Scored like a
    # phrase match rather than like a trigger, because the file is the
    # strongest statement of intent in the message -- stronger than any word
    # next to it. Tools that do not read documents get nothing from this, so a
    # file attached to "what is my leave balance" still routes to leave.
    if has_attachments and spec.reads_documents:
        total += 5.0

    # Phrases first, and scored well above single words -- this is what makes a
    # crowded catalogue navigable. Matched against the raw message rather than
    # the stopped terms, because the stop list removes exactly the words that
    # make a phrase discriminating ("who is on leave" is "leave" without them).
    haystack = f' {(text or "").lower()} '
    for phrase in spec.phrases:
        if phrase in haystack:
            total += 5.0

    if not terms:
        return total

    # Whole words, both here and for the summary below. A bare ``in`` against
    # either is a substring test, and two-letter words are inside everything:
    # "hi" scored against `bulk_leave_decision` because its summary contains
    # "this", and "ok" against `approve_leave_request` because of "look". So
    # saying "ok" put the approval tool in front of a model that calls what it
    # is offered.
    name_words = set(spec.name.split('_'))
    summary_words = set(_WORD.findall(spec.summary.lower()))

    for term in terms:
        # An explicit trigger word is the strong signal: these are chosen per
        # tool precisely to be the words people use for it.
        if term in spec.triggers:
            total += 3.0
            continue
        # The tool's own name, which is usually made of the same words.
        if term in name_words:
            total += 2.0
            continue
        # A trigger that contains the term ("attendance" matching "attendances",
        # "leaves" matching "leave") without a stemmer, which would be a
        # dependency and a source of surprises for a gain this size.
        if any(term in trigger or trigger in term for trigger in spec.triggers
               if len(term) > 3 and len(trigger) > 3):
            total += 1.5
            continue
        if term in summary_words:
            total += 0.5

    # Continuity for follow-up questions -- but only for a message that reads
    # like one. This used to be added unconditionally, which meant a tool kept
    # a non-zero score on *every* later message in the conversation, and a
    # non-zero score is a hit. Having once applied for leave, "can you draft me
    # an email to HR?" was still offered `apply_for_leave`, and an offered tool
    # gets called: the reply to "write in proper format" was another leave
    # card.
    #
    # What separates "and last month?" from "draft me an email" is not the
    # topic -- neither matches a trigger -- it is that the first carries almost
    # no content of its own. An elliptical message is leaning on the previous
    # turn; a message with its own subject has changed it.
    if spec.name in recent_names and (total > 0 or len(terms) <= _ELLIPTICAL):
        total += 1.0

    # The answer to a question the assistant just asked.
    #
    # `recent_names` is tools that *ran*, and that is not the same set. A write
    # tool's whole design is to ask before it runs: offered "create a project
    # called X, value about 25 crore", the model asked what "25 crore" was in
    # figures -- correctly -- and the reply "250000000" then matched no
    # trigger, no phrase and no name, so the next turn was offered **nothing**
    # and the model could only ask again. The tool had been offered and never
    # called, so continuity above could not see it.
    #
    # Bounded the same way continuity is, and for the same reason: only an
    # elliptical message is leaning on the previous turn. A bare figure, a
    # date, a name -- these carry no subject of their own and are almost always
    # answers. "now show me the attendance report" carries its own subject and
    # gets nothing from this.
    if offered_last and spec.name in offered_last and _is_an_answer(text, terms):
        total += 1.0

    return total


def select(specs, message, budget, recent_names=(), has_attachments=False,
           offered_last=()):
    """The tools to offer for this message, at most ``budget.max_tools``.

    ``recent_names`` are tools called earlier in this conversation, which keep a
    small advantage so that follow-ups still reach the tool they are about.

    ``offered_last`` are the tools offered on the **previous** assistant turn,
    which matter when that turn asked a question: the answer to it usually
    carries no words the router can score. See :func:`score`.

    ``has_attachments`` says the user sent a **file** with this message, and it
    changes two things below. It is not a relevance hint -- it is a correction
    to an assumption this module was built on. See :func:`is_small_talk`.

    An empty list is a real answer: see the module docstring. This message is
    not about anything the catalogue covers, and the model is told so.
    """
    specs = list(specs)
    if not specs or not budget.supports_tools:
        return []

    # Before the short-circuit below, not after: a greeting must get no tools
    # whether the catalogue holds fifty or three.
    #
    # An attached file is never small talk, whatever words came with it. This
    # module assumes a message is made only of its words, and a file breaks
    # that: "here's the BOQ" is four conversational words carrying a
    # forty-page document, and without this it is routed exactly like "hi" --
    # no tools, and a reply explaining that the assistant cannot read files.
    # It is also the one routing miss that is unrecoverable: a missed question
    # costs a turn and the user asks again, but the file is the message, and
    # re-uploading it is the point at which people give up.
    if not has_attachments and is_small_talk(message):
        return []

    if len(specs) <= budget.max_tools:
        # Nothing to decide. Skipping the scoring here is not just an
        # optimisation: it means a small deployment behaves identically whether
        # or not the router is any good, which makes the router's effects easy
        # to reason about when they do start to matter.
        return specs

    terms = _terms(message)
    scored = [
        (score(spec, terms, recent_names, message, has_attachments,
               offered_last), spec)
        for spec in specs
    ]
    hits = [(value, spec) for value, spec in scored if value > 0]

    if not hits:
        return []

    # Sorted by score, then by name so the order is stable across turns --
    # an unstable tool order in the prompt is a source of inconsistent answers
    # to the same question, and it defeats prompt caching on hosted backends.
    hits.sort(key=lambda pair: (-pair[0], pair[1].name))
    return [spec for _, spec in hits[:budget.max_tools]]
