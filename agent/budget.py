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
    round per turn, no tool may write. Everything that can be computed in
    Python is computed in Python and handed over pre-chewed, because the
    cheapest token is the one not generated.

``STANDARD``
    A capable local model (~7B-30B, tool-trained). More tools, a couple of
    rounds so it can look something up and then refine, richer tool
    descriptions.

``ADVANCED``
    A frontier hosted model. The full catalogue, the full step budget,
    multi-step analysis.

Two things about this that are easy to get wrong:

**The tier is a ceiling, not a promise.** Raising it does not make a model
honest. Every tier keeps the same deterministic grounding checks in
:mod:`agent.grounding`; the checks cost no tokens, so there is never a reason
to relax them for a better model, and the day someone points this at an
untested backend they are still covered.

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
        'verbose_tool_descriptions', 'parallel_tool_calls', 'allow_mutating',
    )

    def __init__(self, tier, *, max_tools, max_steps, tool_result_chars,
                 verbose_tool_descriptions, parallel_tool_calls, allow_mutating):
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
        #: Whether a tool that writes may be executed at all. A ceiling on top
        #: of the per-tool ``mutating`` flag and the user's own permission --
        #: all three must agree before anything is written.
        self.allow_mutating = allow_mutating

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
            'allow_mutating': self.allow_mutating,
        }


BUDGETS = {
    Tier.MINIMAL: Budget(
        Tier.MINIMAL,
        max_tools=4,
        max_steps=1,
        tool_result_chars=1200,
        verbose_tool_descriptions=False,
        parallel_tool_calls=False,
        allow_mutating=False,
    ),
    Tier.STANDARD: Budget(
        Tier.STANDARD,
        max_tools=8,
        max_steps=3,
        tool_result_chars=3000,
        verbose_tool_descriptions=True,
        parallel_tool_calls=True,
        allow_mutating=True,
    ),
    Tier.ADVANCED: Budget(
        Tier.ADVANCED,
        max_tools=20,
        max_steps=6,
        tool_result_chars=8000,
        verbose_tool_descriptions=True,
        parallel_tool_calls=True,
        allow_mutating=True,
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
        'claude-3-7-sonnet', 'gpt-4o', 'gpt-4.1', 'gpt-5', 'o3', 'o4-mini',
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
