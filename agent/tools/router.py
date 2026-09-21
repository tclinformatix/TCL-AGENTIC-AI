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

**A tie is broken toward fewer tools, not more.** When nothing scores, the
model gets a small default set rather than the whole catalogue: on a minimal
tier an unfocused question is better answered with "here is what I can look up"
than with a lucky guess among twenty options.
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


def _terms(text):
    return [w for w in _WORD.findall((text or '').lower()) if w not in _STOP]


def score(spec, terms, recent_names=(), text=''):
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

    haystack_name = spec.name.replace('_', ' ')

    for term in terms:
        # An explicit trigger word is the strong signal: these are chosen per
        # tool precisely to be the words people use for it.
        if term in spec.triggers:
            total += 3.0
            continue
        # The tool's own name, which is usually made of the same words.
        if term in haystack_name:
            total += 2.0
            continue
        # A trigger that contains the term ("attendance" matching "attendances",
        # "leaves" matching "leave") without a stemmer, which would be a
        # dependency and a source of surprises for a gain this size.
        if any(term in trigger or trigger in term for trigger in spec.triggers
               if len(term) > 3 and len(trigger) > 3):
            total += 1.5
            continue
        if term in spec.summary.lower():
            total += 0.5

    # Continuity for follow-up questions. Small enough that it never outranks a
    # clear signal for a different tool, large enough to break a zero-score tie.
    if spec.name in recent_names:
        total += 1.0

    return total


def select(specs, message, budget, recent_names=(), default_names=()):
    """The tools to offer for this message, at most ``budget.max_tools``.

    ``recent_names`` are tools called earlier in this conversation;
    ``default_names`` are the fallbacks for a message that matches nothing.
    """
    specs = list(specs)
    if not specs or not budget.supports_tools:
        return []

    if len(specs) <= budget.max_tools:
        # Nothing to decide. Skipping the scoring here is not just an
        # optimisation: it means a small deployment behaves identically whether
        # or not the router is any good, which makes the router's effects easy
        # to reason about when they do start to matter.
        return specs

    terms = _terms(message)
    scored = [(score(spec, terms, recent_names, message), spec) for spec in specs]
    hits = [(value, spec) for value, spec in scored if value > 0]

    if not hits:
        defaults = [spec for spec in specs if spec.name in default_names]
        return defaults[:budget.max_tools]

    # Sorted by score, then by name so the order is stable across turns --
    # an unstable tool order in the prompt is a source of inconsistent answers
    # to the same question, and it defeats prompt caching on hosted backends.
    hits.sort(key=lambda pair: (-pair[0], pair[1].name))
    return [spec for _, spec in hits[:budget.max_tools]]
