"""Create this service's periodic tasks.

django_celery_beat reads its schedule from the database, so a periodic task
exists only if something creates the row. HRM learned this the hard way: two of
its schedules had never been registered in production, so the jobs they drove
had simply never run, silently, for months -- and nothing alerts on a task that
was never scheduled.

So this command is part of the deploy, and everything it does is
``update_or_create``: running it twice changes nothing, and running it after a
schedule has been edited by hand puts it back.
"""
import json

from django.core.management.base import BaseCommand
from django_celery_beat.models import CrontabSchedule, IntervalSchedule, PeriodicTask

SCHEDULES = [
    {
        'name': 'nexora-ai: purge expired conversations',
        'task': 'conversations.tasks.purge_expired_conversations',
        # Nightly, and deliberately in the quiet hours: it deletes in batches
        # and there is no reason for it to compete with the working day.
        'crontab': {'minute': '30', 'hour': '3'},
    },
    {
        'name': 'nexora-ai: trim idle conversations over the per-user cap',
        'task': 'conversations.tasks.purge_idle_conversations_over_cap',
        # Just after the absolute purge, and for the same reason: it deletes in
        # batches and has no business competing with the working day. Running
        # it second also means it never counts threads the other job is about
        # to delete anyway.
        'crontab': {'minute': '45', 'hour': '3'},
    },
    {
        'name': 'nexora-ai: probe sibling services',
        'task': 'service_gateway.tasks.probe_services',
        # Frequent enough to notice an outage, rare enough that the probe is
        # not itself meaningful load on HRM and ERP.
        'interval': {'every': 5, 'period': IntervalSchedule.MINUTES},
    },
]


class Command(BaseCommand):
    help = "Create or update Nexora AI's periodic tasks."

    def handle(self, *args, **options):
        for definition in SCHEDULES:
            schedule_kwargs = {}

            if 'crontab' in definition:
                crontab = definition['crontab']
                schedule, _ = CrontabSchedule.objects.get_or_create(
                    minute=crontab.get('minute', '*'),
                    hour=crontab.get('hour', '*'),
                    day_of_week=crontab.get('day_of_week', '*'),
                    day_of_month=crontab.get('day_of_month', '*'),
                    month_of_year=crontab.get('month_of_year', '*'),
                )
                schedule_kwargs['crontab'] = schedule
                # A PeriodicTask may carry only one kind of schedule; leaving
                # the other set raises a validation error on save.
                schedule_kwargs['interval'] = None
            else:
                interval = definition['interval']
                schedule, _ = IntervalSchedule.objects.get_or_create(
                    every=interval['every'], period=interval['period'],
                )
                schedule_kwargs['interval'] = schedule
                schedule_kwargs['crontab'] = None

            task, created = PeriodicTask.objects.update_or_create(
                name=definition['name'],
                defaults={
                    'task': definition['task'],
                    'args': json.dumps(definition.get('args', [])),
                    'kwargs': json.dumps(definition.get('kwargs', {})),
                    'enabled': True,
                    **schedule_kwargs,
                },
            )
            verb = 'Created' if created else 'Updated'
            self.stdout.write(self.style.SUCCESS(f'{verb}: {task.name}'))

        self.stdout.write(self.style.SUCCESS(f'{len(SCHEDULES)} schedules registered.'))
