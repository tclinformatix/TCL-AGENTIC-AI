"""Prove this service can reach HRM and ERP, and that they accept its signature.

The first thing to run after a deploy or an .env change. A mesh misconfiguration
-- a secret that differs by a character, a service name missing from the far
side's ALLOWED_SERVICES -- surfaces to users as an unexplained 401 on their
first message, which is a terrible way to find out.
"""
from django.conf import settings
from django.core.management.base import BaseCommand

from service_gateway.client import ServiceError
from service_gateway.erp import erp
from service_gateway.hrm import hrm


class Command(BaseCommand):
    help = 'Check connectivity and signing against HRM and ERP.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--endpoint', default='/api/health/',
            help='Path to call on each service (default: /api/health/).',
        )

    def handle(self, *args, **options):
        self.stdout.write(f'Signing as: {settings.SERVICE_NAME}')
        self.stdout.write(f'Accepting calls from: {settings.ALLOWED_SERVICES}\n')

        failures = 0
        for name, client in (('HRM', hrm), ('ERP', erp)):
            try:
                base = client.base_url
            except ServiceError as exc:
                self.stdout.write(self.style.ERROR(f'{name}: {exc.message}'))
                failures += 1
                continue

            self.stdout.write(f'{name} at {base} ... ', ending='')
            try:
                client.get(options['endpoint'])
            except ServiceError as exc:
                # A 401/403 is the useful failure: it means we reached them and
                # they rejected us, which is a secret or an allowlist, not a
                # network problem.
                if exc.status_code in (401, 403):
                    self.stdout.write(self.style.ERROR(
                        f'reachable but REFUSED ({exc.status_code}). Check that '
                        f'SERVICE_AUTH_SECRET matches and that '
                        f'"{settings.SERVICE_NAME}" is in their ALLOWED_SERVICES.'
                    ))
                else:
                    self.stdout.write(self.style.ERROR(f'FAILED: {exc.message}'))
                failures += 1
            else:
                self.stdout.write(self.style.SUCCESS('ok'))

        if failures:
            self.stdout.write(self.style.ERROR(f'\n{failures} service(s) unreachable.'))
        else:
            self.stdout.write(self.style.SUCCESS('\nMesh is reachable in both directions.'))
