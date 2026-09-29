"""Every kind of thing the assistant can be asked about, as one list.

The router (:mod:`agent.tools.router`) only ever knew about tools. Once a
question can also be "what does overtime mean" (a definition) or, from
Phase 3 on, "how did overtime change by department" (a dataset the AI
never had a tool for), a miss has to be told apart from "there is truly
nothing here" -- and that needs one list containing every kind of thing,
not three separate lookups a caller has to remember to check.

:class:`Entry` is that common shape. A tool adapts straight from its
existing :class:`~agent.tools.registry.ToolSpec` -- nothing about the 25
registered tools changes, see :func:`tool_entries`. A definition adapts
from :mod:`agent.discovery.definitions`. **Datasets are not populated
yet** -- :func:`dataset_entries` returns nothing today and says why in its
own docstring; the seam exists so :mod:`agent.discovery.search` and
whatever calls :func:`build` do not need to change again when Phase 3
lands HRM's ``ai_access/`` datasets.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Entry:
    """One capability, dataset, or definition, in the shape search wants."""

    kind: str  # 'tool' | 'dataset' | 'definition'
    name: str
    summary: str
    #: Extra words that should find this entry, beyond its name and summary
    #: -- a tool's triggers, a definition's synonyms.
    synonyms: tuple = field(default_factory=tuple)
    #: For a tool: whether running it changes something. Always ``False``
    #: for a dataset or a definition -- neither can be mutating by
    #: construction, so this is never asked to lie about one.
    mutating: bool = False
    #: The underlying object (a ToolSpec, a Definition, ...), for whoever
    #: matched this entry and now needs to act on it. Opaque to search --
    #: nothing in this package reads into it.
    ref: object = None


def tool_entries(specs):
    """One :class:`Entry` per :class:`~agent.tools.registry.ToolSpec`.

    Adapts, does not duplicate: ``triggers`` and ``phrases`` together become
    ``synonyms`` here, and the spec itself rides along as ``ref`` so a match
    can be turned back into the exact object :mod:`agent.tools.router`
    already knows how to offer.
    """
    return [
        Entry(
            kind='tool', name=spec.name, summary=spec.summary or spec.description,
            synonyms=tuple(spec.triggers) + tuple(spec.phrases),
            mutating=spec.mutating, ref=spec,
        )
        for spec in specs
    ]


def definition_entries(definitions):
    """One :class:`Entry` per glossary term.

    ``definitions`` is a mapping of key -> ``Definition`` (see
    :mod:`agent.discovery.definitions` for the shape); passed in rather than
    imported directly so a caller can hand over a filtered or a test
    glossary without this function caring which.
    """
    return [
        Entry(
            kind='definition', name=key, summary=definition.explanation,
            synonyms=(definition.term, *definition.synonyms), ref=definition,
        )
        for key, definition in definitions.items()
    ]


def dataset_entries():
    """Governed datasets the assistant may query. Empty until Phase 3.

    HRM's ``ai_access/`` app -- the thing that would populate this -- does
    not exist yet (see ``docs/claude-tasks/ai-request-understanding/plan.md``,
    Phase 3). Returning an empty list rather than raising means a caller that
    already wired this in does not need a second change the day the datasets
    arrive; it only starts getting entries back.
    """
    return []


def build(specs, definitions):
    """The whole catalogue: every tool, every definition, every dataset."""
    return [*tool_entries(specs), *definition_entries(definitions), *dataset_entries()]
