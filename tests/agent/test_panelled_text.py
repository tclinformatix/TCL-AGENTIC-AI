"""What the findings panel is allowed to say to a person.

A ``ToolResult`` is read by two audiences. The model reads it through
``for_model``; the user reads it in the panel under the reply, verbatim. For a
long time they were the same string, so handlers wrote to the model -- which is
the natural way to write them -- and the user was shown the stage directions.

It reached production looking like this, under a leave clash:

    This leave request cannot be submitted: This leave request overlaps with an
    existing leave request with id: 2855 Nothing has been created. **Tell the
    user exactly this reason.**

The reason was correct. The sentence after it was the assistant being
instructed, published to the person it was about. There is no way to catch that
by reading a diff -- the handler is correct, the prompt is correct, the panel is
correct -- so it is caught here instead, across the whole catalogue at once.
"""
import ast
import pathlib
import re

from django.test import SimpleTestCase

from agent.tools.results import Status, ok

#: The catalogue as source, because this is a property of what handlers are
#: allowed to write, not of what any one of them happens to return today.
CATALOG = pathlib.Path(__file__).resolve().parents[2] / 'agent' / 'tools' / 'catalog'

#: Phrases that address the model. Deliberately about grammatical person rather
#: than about topic: "the user" in the third person is the tell, because a
#: sentence shown to somebody does not refer to them that way.
STAGE_DIRECTIONS = re.compile(
    r'\b('
    r'Tell (?:the user|them)|Do NOT|Do not say|Never say|'
    r'Ask (?:the user|them|which|for)|Say plainly|Offer to show|'
    r'Mention this only|You do not know|The user has been shown|'
    r'call this again|Report it'
    r')\b'
)

#: Only these reach the panel. `agent.loop` panels a result when
#: ``status in Status.EVIDENCE and text``.
PANELLED = ('ok', 'empty')


#: Constructors whose text the user never sees. `agent.loop` panels a result
#: only when ``status in Status.EVIDENCE``, so an instruction is safe here.
MODEL_ONLY = ('proposed', 'invalid', 'unavailable', 'denied', 'refused')


def _strings(node):
    """Every string constant reachable from this node."""
    return {
        id(part): part.value for part in ast.walk(node)
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    }


def _exempt(tree):
    """Strings the model alone reads: ``note=`` values, the model-only
    constructors, and docstrings."""
    allowed = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == 'note':
                    allowed.update(_strings(keyword.value))
            if getattr(node.func, 'id', None) in MODEL_ONLY and node.args:
                allowed.update(_strings(node.args[0]))
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None and isinstance(node.body[0], ast.Expr):
                allowed.update(_strings(node.body[0]))
    return allowed


def _panelling(tree):
    """Functions that build a result the user will read.

    The unit of analysis is the function rather than the call argument, which
    is the lesson from the one an argument-shaped check missed:
    `bulk_leave_decision` appended "Tell the user exactly which ones failed and
    why." to a local variable and passed the variable. Any stage direction
    inside a function that calls ``ok()`` or ``empty()`` is therefore suspect,
    wherever in the function it sits.

    The converse keeps the rule honest rather than merely loud. A helper that
    only ever feeds ``unavailable()`` -- `resolve_date`, `_eligible_policies` --
    is not scanned, because nothing it returns is panelled; nor are the
    ``description`` strings on a ToolSpec, which only the model is shown. A
    guard that flagged those would be turned off within a month.
    """
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = {
            getattr(call.func, 'id', None) for call in ast.walk(node)
            if isinstance(call, ast.Call)
        }
        if calls & set(PANELLED):
            yield node


def _offences():
    for path in sorted(CATALOG.glob('*.py')):
        tree = ast.parse(path.read_text(), filename=str(path))
        allowed = _exempt(tree)
        for function in _panelling(tree):
            for node in ast.walk(function):
                if not isinstance(node, ast.Constant):
                    continue
                if not isinstance(node.value, str) or id(node) in allowed:
                    continue
                found = STAGE_DIRECTIONS.findall(node.value)
                if found:
                    yield (f'{path.name}:{node.lineno} in {function.name}() '
                           f'-> {sorted(set(found))}')


class PanelledTextTests(SimpleTestCase):

    def test_no_user_facing_string_instructs_the_model(self):
        offences = list(_offences())
        self.assertEqual(
            offences, [],
            'These can reach the findings panel, or `_outcome_message` when '
            'the model is unreachable, verbatim. Move the instruction into '
            '`note=`, which only the model reads:\n  '
            + '\n  '.join(offences),
        )

    def test_the_check_would_notice(self):
        """A test that cannot fail is not a guard. This pins the detector to a
        sentence shaped like the one that shipped."""
        self.assertTrue(
            STAGE_DIRECTIONS.search(
                'Nothing has been created. Tell the user exactly this reason.'
            )
        )


class NoteStaysOutOfSightTests(SimpleTestCase):
    """The mechanism the fix rests on."""

    def setUp(self):
        self.result = ok('You have 12 days left.',
                         note='Tell the user exactly this reason.')

    def test_the_model_is_given_the_instruction(self):
        self.assertIn('Tell the user', self.result.for_model())

    def test_the_user_is_not(self):
        self.assertNotIn('Tell the user', self.result.for_user)
        self.assertEqual(self.result.for_user, 'You have 12 days left.')

    def test_a_result_with_no_note_reads_the_same_to_both(self):
        plain = ok('You have 12 days left.')
        self.assertEqual(plain.for_user, 'You have 12 days left.')
        self.assertIn('You have 12 days left.', plain.for_model())

    def test_only_evidence_is_panelled_at_all(self):
        """The blast radius of this rule, asserted rather than assumed."""
        self.assertEqual(set(Status.EVIDENCE), {Status.OK, Status.EMPTY})
