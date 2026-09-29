"""A meta-tool: search what Nexora AI can do, instead of guessing.

Every other tool in this package answers a question about HRM or ERP data.
This one answers a question about *the assistant itself* -- "is there
something for this" -- over the same catalogue
:mod:`agent.discovery.catalogue` builds from the 25 registered tools and the
business glossary. It reaches no service, changes nothing, and is offered to
everyone: :data:`FEATURE` does not exist here because there is nothing to
gate. Searching what you are already permitted to do is not itself doing any
of it.

The reason this exists at all: the router (:mod:`agent.tools.router`) narrows
the catalogue *before* the model sees anything, deterministically, and its
one failure mode is leaving out a real match -- a good tool scored too low
for this message's exact words. Offered nothing else that fits, the honest
move for the model is to try a broader search rather than announce it cannot
help. This tool is that search, put directly in the model's hands.

Matching against the catalogue means the results are *scoped to what this
caller may actually use* -- ``context.capabilities.allowed``, set by
:mod:`agent.loop` before the turn runs. A search this wide over every tool
that exists, permitted or not, would let a model learn the shape of an
ability it cannot use and then describe it to someone who was never going to
be allowed to use it either. See :mod:`agent.discovery.search` for how the
matching itself works.
"""
from ...discovery import catalogue, search
from ...discovery.definitions import DEFINITIONS
from ..registry import Scope, ToolSpec, register_tool
from ..results import empty, invalid, ok


def _find_capability(arguments, context):
    query = (arguments.get('query') or '').strip()
    if not query:
        return invalid('A search query is required.')

    allowed = context.capabilities.allowed if context.capabilities else ()
    entries = catalogue.build(allowed, DEFINITIONS)
    matches = search.find(entries, query, limit=5)

    if not matches:
        return empty(
            f'Nothing found for "{query}".',
            note=(
                'Say plainly that this is not something you can do, rather '
                'than trying a tool that was never offered for it.'
            ),
        )

    tool_names = [entry.name for entry in matches if entry.kind == 'tool']
    lines = [f'- {entry.name}: {entry.summary}' for entry in matches]
    return ok(
        'Found:\n' + '\n'.join(lines),
        note=(
            'Any tool matches above are now available to call by name if '
            'they answer the request; a definition match answers it directly '
            'in your own words, without needing a further call.'
        ),
        # `tool_matches` is what agent.loop reads to add these specs to the
        # next round's offered set -- see its use of this tool's `.data`.
        data={'matches': [entry.name for entry in matches], 'tool_matches': tool_names},
    )


register_tool(ToolSpec(
    name='find_capability',
    description=(
        "Search Nexora's abilities and glossary for something you were not "
        "directly offered a tool for. Use this before telling someone you "
        "cannot do something, or before guessing at what a company term "
        "means -- never invent either."
    ),
    summary='Search for an ability or a business term you were not offered directly',
    parameters={
        'type': 'object',
        'properties': {
            'query': {'type': 'string', 'description': 'What to search for, in a few words.'},
        },
        'required': ['query'],
    },
    handler=_find_capability,
    # Nothing to gate: this reaches no service and changes nothing. See the
    # module docstring on why "no FEATURE constant" is deliberate here.
    requires=(),
    scope=Scope.REFERENCE,
    mutating=False,
    # Excludes it from Capabilities.allowed/denied and the "what you may ask
    # for" list built from that -- see ToolSpec.meta. agent.loop adds it to
    # `offered` directly instead of through the permission pipeline.
    meta=True,
))
