"""Sort every stored turn into why it went the way it did.

This is the diagnosis behind the request-understanding work, not a guess at
it: every assistant turn already carries its own record of what happened
(``Message.grounding``, written by :class:`agent.grounding.TurnLedger`), and
this command reads that record back and buckets each turn instead of asking
anyone to remember which conversations went wrong.

One turn, one bucket, decided in this order (a turn that could plausibly be
several things is filed under the first, more actionable one):

``no_ledger``
    The assistant message has no grounding at all -- it failed, was
    cancelled, or predates this column. Not a misread; counted so it does
    not silently vanish from the total.
``violation``
    :class:`~agent.grounding.ClaimGate` suppressed a sentence this turn. The
    worst bucket: the model said something the ledger did not support.
``denied``
    A tool ran and HRM or ERP refused it on permissions.
``unavailable``
    A tool ran and the far side could not be reached.
``invalid_args``
    A tool ran with arguments the far side rejected.
``wrong_tool``
    Tools were offered -- the router found something plausible -- but the
    model called none of them. Either the offer was wrong for what was
    asked, or the model failed to use a tool it should have.
``routing_miss``
    Nothing was offered, the message was not small talk, and at least one
    *registered* tool scores above zero against it lexically -- so a
    capability probably exists and the router's cutoff or a missing
    trigger word is what lost it. See :func:`agent.tools.router.score`.
``unsupported``
    Nothing was offered, the message was not small talk, and no registered
    tool scores above zero against it either -- there is likely nothing in
    the catalogue for this yet, which is a coverage gap rather than a
    routing bug.
``ok``
    Evidence came back (or was carried from an earlier turn) and nothing
    above applies.
``small_talk``
    Nothing was offered because the message was not a request for anything.
    Filed apart from ``ok`` because it is not what the loop was asked to do.

The split between ``routing_miss`` and ``unsupported`` is a heuristic, not a
certainty -- it is scored against every *registered* tool, not the ones this
particular caller may use, and it knows nothing yet about the datasets and
definitions Phase 2 adds. Treat the two together as "the assistant offered
nothing" and the split as a hint about where to look first.
"""
import csv
import re
import sys
from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from agent.tools import load_catalog
from agent.tools.registry import all_specs
from agent.tools.router import is_small_talk, score
from conversations.models import Message

_WORD = re.compile(r"[a-z0-9']+")

FIELDNAMES = [
    'message_id', 'conversation_id', 'created_at', 'provider', 'model',
    'bucket', 'tools_offered', 'tools_called', 'violation_count', 'user_text',
]


def _user_text_by_turn(conversation_id):
    """Map each assistant message id to the user text it is replying to.

    A turn can include tool messages between the user's line and the
    assistant's reply, so the anchor is "the last USER message seen so far
    while scanning the conversation in order" -- not the immediately
    preceding row.
    """
    mapping = {}
    last_user_text = ''
    rows = (
        Message.objects
        .filter(conversation_id=conversation_id)
        .order_by('created_at')
        .values('id', 'role', 'content')
    )
    for row in rows:
        if row['role'] == Message.Role.USER:
            last_user_text = row['content']
        elif row['role'] == Message.Role.ASSISTANT:
            mapping[row['id']] = last_user_text
    return mapping


def _any_tool_matches(text):
    """Does any registered tool score above zero against this message?

    Scored against the full catalogue, not one caller's permitted subset --
    this is asking "does Nexora AI have anything like this at all", which is
    a coverage question, not a permission one.
    """
    terms = _WORD.findall((text or '').lower())
    return any(score(spec, terms, text=text) > 0 for spec in all_specs())


def _bucket(record, user_text):
    if record is None:
        return 'no_ledger'
    if record.get('violations'):
        return 'violation'

    calls = record.get('calls') or []
    statuses = [call.get('status') for call in calls]
    if 'denied' in statuses:
        return 'denied'
    if 'unavailable' in statuses:
        return 'unavailable'
    if 'invalid' in statuses:
        return 'invalid_args'

    offered = record.get('tools_offered') or []
    if offered and not calls:
        return 'wrong_tool'

    if not offered and not calls:
        if is_small_talk(user_text):
            return 'small_talk'
        return 'routing_miss' if _any_tool_matches(user_text) else 'unsupported'

    if any(s in ('ok', 'empty') for s in statuses):
        return 'ok'
    return 'ok'


class Command(BaseCommand):
    help = (
        'Bucket every stored assistant turn by why it went the way it did, '
        'and write the result as a CSV -- the baseline for the '
        'request-understanding work.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--since-days', type=int, default=30,
            help='Only turns from this many days back (default: 30).',
        )
        parser.add_argument(
            '--output', default=None,
            help='CSV path to write. Defaults to stdout.',
        )
        parser.add_argument(
            '--conversation', default=None,
            help='Restrict to one conversation id.',
        )

    def handle(self, *args, **options):
        load_catalog()

        queryset = Message.objects.filter(role=Message.Role.ASSISTANT)
        if options['conversation']:
            queryset = queryset.filter(conversation_id=options['conversation'])
        since = timezone.now() - timedelta(days=options['since_days'])
        queryset = queryset.filter(created_at__gte=since).order_by('created_at')

        rows = list(queryset.values(
            'id', 'conversation_id', 'created_at', 'provider', 'model', 'grounding',
        ))

        text_cache = {}
        counts = Counter()
        out_rows = []
        for row in rows:
            conv_id = row['conversation_id']
            if conv_id not in text_cache:
                text_cache[conv_id] = _user_text_by_turn(conv_id)
            user_text = text_cache[conv_id].get(row['id'], '')

            record = row['grounding']
            bucket = _bucket(record, user_text)
            counts[bucket] += 1

            record = record or {}
            out_rows.append({
                'message_id': row['id'],
                'conversation_id': conv_id,
                'created_at': row['created_at'].isoformat(),
                'provider': row['provider'],
                'model': row['model'],
                'bucket': bucket,
                'tools_offered': ';'.join(record.get('tools_offered') or []),
                'tools_called': ';'.join(
                    call.get('tool', '') for call in (record.get('calls') or [])
                ),
                'violation_count': len(record.get('violations') or []),
                'user_text': (user_text or '').replace('\n', ' ')[:200],
            })

        handle = open(options['output'], 'w', newline='') if options['output'] else sys.stdout
        try:
            writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
            writer.writeheader()
            writer.writerows(out_rows)
        finally:
            if options['output']:
                handle.close()

        total = len(out_rows) or 1
        self.stderr.write(f'{len(out_rows)} turns since {since.date()}:')
        for bucket, count in counts.most_common():
            self.stderr.write(f'  {bucket:<14} {count:>5}  ({count * 100 // total}%)')
