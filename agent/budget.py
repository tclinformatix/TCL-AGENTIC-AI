"""How much this model can be trusted with, and how much prompt it gets.

The assistant runs on a 3-billion-parameter model on someone's own hardware
today and may run on a frontier hosted model tomorrow. Those are not the same
system with a different latency: a 3B model has a small context, follows
multi-step instructions unreliably, and — this is the part that produced the
incident this design exists to prevent — will happily narrate an action it
never took rather than admit it cannot take it.

Designing for the good case and hoping is how that happens. Designing only for
the small model wastes the large one. So every knob that should move with model
capability moves together, from one table, and the rest of the codebase reads
the budget rather than guessing.

**Tiers**, in the order of what they change:

``MINIMAL``
    A small local model (≤ ~4B). Few tools in front of it at once, one tool
    round per turn, one question at a time. Everything that can be computed in
    Python is computed in Python and handed over pre-chewed, because the
    cheapest token is the one not generated.

``STANDARD``
    A capable local model (~7B-30B, tool-trained). More tools, a couple of
    rounds so it can look something up and then refine, richer tool
    descriptions.

``ADVANCED``
    A frontier hosted model. The full catalogue, the full step budget,
    multi-step analysis.

Three things about this that are easy to get wrong:

**The tier is a ceiling, not a promise.** Raising it does not make a model
honest. Every tier keeps the same deterministic grounding checks in
:mod:`agent.grounding`; the checks cost no tokens, so there is never a reason
to relax them for a better model, and the day someone points this at an
untested backend they are still covered.

**Writing is not on this table, and that is the most important thing about it.**
It used to be: one ``allow_mutating`` flag, false on ``MINIMAL``, which meant a
3B model could not offer to apply for leave. That tied the wrong two things
together. A confirmed write is executed by
:mod:`agent.tools.confirmed` from a click, with no model anywhere in the path,
so model size has nothing to say about whether it is safe -- it only says how
well the *question* will be worded, and a badly worded question is declined, not
obeyed. What the table now scales is ``max_interaction_fields``: how much a card
may ask at once. ``allow_direct_writes`` -- a write with no confirmation at all
-- stays false at every tier including the best one.

**Unknown models get ``MINIMAL``.** A model nobody has classified is a model
nobody has tested, and the failure mode of guessing high is an assistant that
invents; the failure mode of guessing low is an assistant that is briefly less
clever. Those are not comparable, so the default is not a judgement call.
"""
import logging
import re

from django.conf import settings

logger = logging.getLogger('nexora_ai.agent')


class Tier:
    MINIMAL = 'minimal'
    STANDARD = 'standard'
    ADVANCED = 'advanced'

    ORDER = (MINIMAL, STANDARD, ADVANCED)

    @classmethod
    def at_least(cls, tier, floor):
        return cls.ORDER.index(tier) >= cls.ORDER.index(floor)


class Budget:
    """Everything that scales with the model, in one object.

    Read by the loop, the router, the prompt builder and the result compactor.
    None of them keeps its own idea of what the model can cope with, which is
    how those four would otherwise drift apart.
    """

    __slots__ = (
        'tier', 'max_tools', 'max_steps', 'tool_result_chars',
        'verbose_tool_descriptions', 'parallel_tool_calls',
        'allow_direct_writes', 'allow_proposals', 'max_interaction_fields',
        'max_bulk_items',
    )

    def __init__(self, tier, *, max_tools, max_steps, tool_result_chars,
                 verbose_tool_descriptions, parallel_tool_calls,
                 allow_direct_writes=False, allow_proposals=True,
                 max_interaction_fields=1, max_bulk_items=5):
        self.tier = tier
        #: How many tool definitions may be put in front of the model at once.
        #: The single most effective lever on a small model's accuracy: given
        #: thirty tools it picks nearly at random, given four it picks well.
        self.max_tools = max_tools
        #: Tool rounds per turn. One means look-up-then-answer; more allows
        #: refining a query after seeing a result.
        self.max_steps = max_steps
        #: Characters of compacted tool output allowed back into the prompt.
        self.tool_result_chars = tool_result_chars
        #: Whether tool descriptions carry their usage notes and examples.
        #: Those help a capable model and drown a small one.
        self.verbose_tool_descriptions = verbose_tool_descriptions
        #: Whether more than one tool call in a single round is honoured.
        self.parallel_tool_calls = parallel_tool_calls
        #: Whether a write may run straight off the model's call, with no
        #: confirmation. ``False`` at every tier, and the field exists so that
        #: staying false is a decision the table records rather than an absence
        #: nobody notices. A ceiling on top of the per-tool ``mutating`` flag
        #: and the user's own permission.
        self.allow_direct_writes = allow_direct_writes
        #: Whether a write tool that asks first may be offered at all. ``True``
        #: everywhere, and that is the point: what a small model is trusted with
        #: here is the *wording of a question*, not the write. The write happens
        #: on a click, down a path with no model in it. Tying leave applications
        #: to model size would have been tying them to the wrong thing.
        self.allow_proposals = allow_proposals
        #: How many fields a single card may ask for. The lever that makes a
        #: bigger model feel better without changing a single tool: at 1 the
        #: assistant asks one question at a time, at 8 it fills a form from one
        #: sentence and asks once. Same handlers, same safety, shorter
        #: conversation.
        self.max_interaction_fields = max_interaction_fields
        #: Largest bulk selection a card may offer. A cap on the blast radius of
        #: one click, not on the model.
        self.max_bulk_items = max_bulk_items

    @property
    def allow_mutating(self):
        """Whether any write tool at all may be offered.

        Kept as a property because the question "may this deployment write"
        outlived the single flag it used to be: a write now happens either
        directly or after a confirmation, and code that only wants to know
        whether writing is possible at all should not have to name both.
        """
        return self.allow_proposals or self.allow_direct_writes

    @property
    def supports_tools(self):
        return self.max_tools > 0

    def describe(self):
        return {
            'tier': self.tier,
            'max_tools': self.max_tools,
            'max_steps': self.max_steps,
            'tool_result_chars': self.tool_result_chars,
            'parallel_tool_calls': self.parallel_tool_calls,
            'allow_direct_writes': self.allow_direct_writes,
            'allow_proposals': self.allow_proposals,
            'max_interaction_fields': self.max_interaction_fields,
            'max_bulk_items': self.max_bulk_items,
        }


BUDGETS = {
    Tier.MINIMAL: Budget(
        Tier.MINIMAL,
        max_tools=4,
        max_steps=1,
        tool_result_chars=1200,
        verbose_tool_descriptions=False,
        parallel_tool_calls=False,
        allow_direct_writes=False,
        # A 3B model may offer to apply for leave. It may not apply for leave.
        # The distinction is enforced in agent/tools/executor.py, not here, and
        # it is what lets this row say True without weakening anything.
        allow_proposals=True,
        # One question at a time. A small model asked to fill four fields from
        # one sentence fills two and invents two.
        max_interaction_fields=1,
        max_bulk_items=5,
    ),
    Tier.STANDARD: Budget(
        Tier.STANDARD,
        max_tools=8,
        max_steps=3,
        tool_result_chars=3000,
        verbose_tool_descriptions=True,
        parallel_tool_calls=True,
        allow_direct_writes=False,
        allow_proposals=True,
        max_interaction_fields=3,
        max_bulk_items=20,
    ),
    Tier.ADVANCED: Budget(
        Tier.ADVANCED,
        # Every tool the person is permitted, in practice. The lexical router
        # narrows by matching words, and a frontier model reading the whole
        # catalogue chooses better than word-matching does: "give all the
        # location name" matched one attendance tool and nothing that could
        # answer it. Narrowing stays for the smaller tiers, which need it.
        max_tools=48,
        # Eight rounds: find the project, find the BOQ, find the line, look up
        # the catalogue, then the write's preview -- a budget request is five
        # reads deep before anything is proposed, and six left no slack for a
        # corrected call after a refusal.
        max_steps=8,
        # A whole BOQ or a company's locations, listed. At 8,000 a sixty-line
        # BOQ was cut mid-list and the model was left to say "and more".
        tool_result_chars=24000,
        verbose_tool_descriptions=True,
        parallel_tool_calls=True,
        # Still false. A frontier model is better at knowing *what* to do, which
        # is not the same as being entitled to do it without asking -- and the
        # person whose leave it is has not got better at reading minds. The
        # confirmation is for them, not for the model.
        allow_direct_writes=False,
        allow_proposals=True,
        max_interaction_fields=8,
        max_bulk_items=50,
    ),
}


#: Models known to handle tool calling well enough for the tier named.
#:
#: Matched on the model string as configured, lowercased, by substring — model
#: names carry tags (``qwen2.5:14b-instruct-q4_K_M``) and versions
#: (``gpt-4o-2024-11-20``) that would make exact matching a maintenance chore
#: with a silent failure mode.
#:
#: Parameter-count matching below catches the families not listed here, so this
#: table only needs the exceptions and the hosted models.
MODEL_TIERS = (
    # Frontier hosted models.
    (Tier.ADVANCED, (
        'claude-opus', 'claude-sonnet', 'claude-fable', 'claude-3-5-sonnet',
        'claude-3-7-sonnet', 'gpt-4o', 'gpt-4.1', 'gpt-5', 'gpt-6', 'o3', 'o4-mini',
        'gemini-1.5-pro', 'gemini-2', 'deepseek-v3', 'deepseek-r1',
    )),
    # Small hosted models and strong mid-size local ones.
    (Tier.STANDARD, (
        'claude-haiku', 'claude-3-5-haiku', 'gpt-4o-mini', 'gpt-4-turbo',
        'mistral-large', 'mistral-nemo', 'command-r-plus',
        'qwen2.5', 'qwen3', 'llama3.1', 'llama3.3', 'llama-3.1', 'llama-3.3',
        'firefunction', 'hermes3', 'command-r',
    )),
)

#: Parameter counts, in billions, at which a local model is trusted with more.
#: Read off the tag: ``llama3.2:3b`` -> 3, ``qwen2.5:14b-instruct`` -> 14.
STANDARD_MIN_PARAMS = 7
ADVANCED_MIN_PARAMS = 70

_PARAM_RE = re.compile(r'[:\-_](\d+(?:\.\d+)?)\s*b\b', re.IGNORECASE)


def _params_billions(model):
    match = _PARAM_RE.search(model or '')
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def tier_for(provider_name, model):
    """Which tier this backend is trusted at.

    ``LLM_TIER`` in the environment overrides everything, because the table
    cannot know about a model released after this file was written, and
    "upgrade the assistant" should be an ``.env`` change — the same promise the
    provider layer already makes.
    """
    override = (getattr(settings, 'LLM_TIER', '') or '').strip().lower()
    if override in Tier.ORDER:
        return override
    if override:
        logger.warning("LLM_TIER=%r is not one of %s; ignoring it",
                       override, ', '.join(Tier.ORDER))

    # The echo provider has no model at all. It exists so the UI and the tests
    # work without a model server, and handing it tools would mean the test
    # suite exercised a path no real backend takes.
    if provider_name == 'echo':
        return Tier.MINIMAL

    name = (model or '').lower()

    # A parameter count in the tag is the direct signal and it decides.
    # ``llama3.1`` is in the standard list, but ``llama3.1:70b`` and
    # ``llama3.1:8b`` are not the same machine, and a family name cannot tell
    # them apart. Size can.
    params = _params_billions(name)
    if params is not None:
        if params >= ADVANCED_MIN_PARAMS:
            return Tier.ADVANCED
        if params >= STANDARD_MIN_PARAMS:
            return Tier.STANDARD
        return Tier.MINIMAL

    # No size in the name: a hosted model. Longest needle wins, not first tier
    # listed -- 'gpt-4o-mini' contains 'gpt-4o', and first-match ordering
    # promoted a small model to the tier of the large one it is named after,
    # which is the single worst direction for this function to be wrong in. The
    # same trap waits in every '-mini' and '-lite' a vendor ships next.
    best = None
    for tier, needles in MODEL_TIERS:
        for needle in needles:
            if needle in name and (best is None or len(needle) > len(best[1])):
                best = (tier, needle)
    if best:
        return best[0]

    # Unrecognised. See the module docstring: guessing low costs cleverness,
    # guessing high costs truthfulness.
    logger.info("Model %r is not in the tier table; treating it as %s",
                model, Tier.MINIMAL)
    return Tier.MINIMAL


def budget_for(provider):
    """The budget for a provider instance."""
    tier = tier_for(getattr(provider, 'name', ''), getattr(provider, 'model', ''))
    return BUDGETS[tier]
