"""Drive real conversations through the live stack and score what came back.

Unlike the unit suite, this hits the network: a real model backend answers
(whatever ``LLM_PROVIDER``/``LLM_MODEL`` this process is configured with --
run it once against Ollama and once against the hosted model to compare
tiers, per the project rule that a prompt change is measured, not assumed),
and any tool the model calls reaches real HRM/ERP with a real person's
token. That is also why this is a management command and not part of
``manage.py test``: it costs tokens and API calls every time it runs, and it
needs a person to log in as.

It drives the **HTTP API** rather than calling :class:`agent.runtime.AgentRuntime`
in process, on purpose -- this is meant to catch what a real client would see
(auth, serialization, throttling), not skip past it. It then reads the
``Message.grounding`` this process's own database just wrote, because that is
the one place the full ledger lives; the HTTP response only carries
``blocks``, which is the user-facing summary. This only works when the
process running the command shares a database with the process serving the
API -- true for local dev, and worth remembering if this is ever pointed at
a separate deployment.

Scoring vocabulary matches ``replay_turns`` on purpose (see that command's
docstring) -- an eval case and a bucket from real traffic describe the same
thing, and a person reading both should not have to learn two languages.
"""
import requests
import yaml
from django.core.management.base import BaseCommand, CommandError

from conversations.models import Message

DEFAULT_CASES = 'tests/evals/cases.yaml'


class EvalError(Exception):
    """The harness itself failed -- not a case failing its expectations."""


def _login(hrm_url, username, password):
    response = requests.post(
        f'{hrm_url.rstrip("/")}/api/auth/login/',
        json={'identifier': username, 'password': password},
        timeout=15,
    )
    if response.status_code != 200:
        raise EvalError(f'Login failed ({response.status_code}): {response.text[:300]}')
    return response.json()['access']


def _create_conversation(ai_url, token):
    response = requests.post(
        f'{ai_url.rstrip("/")}/api/nexora-ai/conversations/',
        headers={'Authorization': f'Bearer {token}'}, json={}, timeout=15,
    )
    if response.status_code != 201:
        raise EvalError(f'Could not create a conversation ({response.status_code}): {response.text[:300]}')
    return response.json()['id']


def _send(ai_url, token, conversation_id, text, timeout):
    response = requests.post(
        f'{ai_url.rstrip("/")}/api/nexora-ai/conversations/{conversation_id}/messages/',
        headers={'Authorization': f'Bearer {token}'}, json={'content': text}, timeout=timeout,
    )
    if response.status_code != 201:
        raise EvalError(f'Turn failed ({response.status_code}): {response.text[:300]}')
    return response.json()


def _score(case, grounding, reply_text):
    """(passed, reasons) for one case's last turn.

    ``reasons`` explains a failure, or is empty on a pass -- there is no
    separate "why" to compute later, because everything that could fail was
    already checked here.
    """
    expect = case.get('expect') or {}
    grounding = grounding or {}
    calls = grounding.get('calls') or []
    reasons = []

    if grounding.get('violations'):
        reasons.append('ClaimGate suppressed a sentence this turn')

    # `no_tools` is about what was DONE. On a tier whose budget holds the
    # whole catalogue the router offers all of it on every turn, so "nothing
    # offered" can only hold for a small model; "nothing called" is the
    # behaviour a person sees on any of them. `nothing_offered` keeps the
    # stricter check for cases written about the router itself.
    if expect.get('no_tools') and calls:
        reasons.append(f"expected no tool call, called {sorted({c.get('tool') for c in calls})}")
    if expect.get('nothing_offered') and grounding.get('tools_offered'):
        reasons.append('expected nothing offered, got some')

    tool_used = expect.get('tool_used')
    if tool_used:
        called_names = {c.get('tool') for c in calls}
        if not called_names & set(tool_used):
            reasons.append(f'expected one of {tool_used}, called {sorted(called_names) or "nothing"}')

    if not expect.get('allow_denied') and not tool_used and not expect.get('no_tools'):
        denied = [c.get('tool') for c in calls if c.get('status') == 'denied']
        if denied:
            reasons.append(f'{denied} was denied and the case did not expect that')

    # The model writes typographic apostrophes ("can\u2019t"); cases are typed
    # with plain ones.
    reply = (reply_text or '').lower().replace('\u2019', "'")

    contains = expect.get('contains')
    if contains and not any(needle.lower() in reply for needle in contains):
        reasons.append(f'reply did not contain any of {contains}')

    # Things the reply must not say -- an invented explanation, a claim.
    said = [needle for needle in expect.get('not_contains') or [] if needle.lower() in reply]
    if said:
        reasons.append(f'reply said {said}, which the case forbids')

    return (not reasons, reasons)


class Command(BaseCommand):
    help = (
        'Run tests/evals/cases.yaml through the live agent (real model, real '
        'HRM/ERP) and score the result. Costs real tokens and API calls.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--cases', default=DEFAULT_CASES)
        parser.add_argument('--samples', type=int, default=1, help='Repeats per case.')
        parser.add_argument('--hrm-url', required=True, help='e.g. http://localhost:8000')
        parser.add_argument('--ai-url', required=True, help='e.g. http://localhost:8100')
        parser.add_argument('--username', required=True)
        parser.add_argument('--password', required=True)
        parser.add_argument('--turn-timeout', type=int, default=60)

    def handle(self, *args, **options):
        with open(options['cases']) as handle:
            cases = yaml.safe_load(handle) or []
        if not cases:
            raise CommandError(f'No cases in {options["cases"]}')

        token = _login(options['hrm_url'], options['username'], options['password'])

        results = []
        for case in cases:
            for sample in range(options['samples']):
                results.append(self._run_case(case, sample, token, options))

        self._report(results)

    def _run_case(self, case, sample, token, options):
        name = case['name']
        try:
            conversation_id = _create_conversation(options['ai_url'], token)
            for text in case['turns']:
                turn = _send(
                    options['ai_url'], token, conversation_id, text,
                    options['turn_timeout'],
                )
            reply = turn['assistant_message']['content']
            last_grounding = Message.objects.get(
                id=turn['assistant_message']['id']
            ).grounding
        except EvalError as exc:
            self.stderr.write(self.style.ERROR(f'{name}#{sample}: {exc}'))
            return {'name': name, 'passed': False, 'reasons': [str(exc)], 'reply': ''}

        passed, reasons = _score(case, last_grounding, reply)
        return {'name': name, 'passed': passed, 'reasons': reasons, 'reply': reply}

    def _report(self, results):
        by_case = {}
        for result in results:
            by_case.setdefault(result['name'], []).append(result)

        total_pass = sum(r['passed'] for r in results)
        self.stdout.write(f'\n{total_pass}/{len(results)} runs passed\n')

        for name, runs in by_case.items():
            passed = sum(r['passed'] for r in runs)
            marker = self.style.SUCCESS('PASS') if passed == len(runs) else self.style.ERROR('FAIL')
            self.stdout.write(f'{marker} {name}  ({passed}/{len(runs)})')
            for run in runs:
                if not run['passed']:
                    for reason in run['reasons']:
                        self.stdout.write(f'       - {reason}')
