"""The dev server must bind every interface, not just loopback.

This is not a style preference. The chat panel in the frontend resolves the AI
service against whatever host the app was opened from, so when the app is
opened at the machine's LAN address the browser asks for the assistant at that
address too. If the server is listening only on 127.0.0.1 the connection is
refused, and the failure looks like "the AI is broken" rather than "the AI is
listening somewhere else". HRM and ERP are both started as
``runserver 0.0.0.0:PORT``; this keeps the default honest here without anyone
having to remember the argument.
"""
from django.test import SimpleTestCase

from manage import DEFAULT_BIND_HOST, DEFAULT_PORT, apply_default_bind


class ApplyDefaultBindTests(SimpleTestCase):
    def test_bare_runserver_gets_host_and_port(self):
        self.assertEqual(
            apply_default_bind(['manage.py', 'runserver']),
            ['manage.py', 'runserver', f'{DEFAULT_BIND_HOST}:{DEFAULT_PORT}'],
        )

    def test_bare_port_is_given_a_host(self):
        """The form that silently binds loopback, and the one people type."""
        self.assertEqual(
            apply_default_bind(['manage.py', 'runserver', '8100']),
            ['manage.py', 'runserver', f'{DEFAULT_BIND_HOST}:8100'],
        )

    def test_a_non_default_port_is_preserved(self):
        self.assertEqual(
            apply_default_bind(['manage.py', 'runserver', '9000']),
            ['manage.py', 'runserver', f'{DEFAULT_BIND_HOST}:9000'],
        )

    def test_an_explicit_host_is_left_alone(self):
        """Asking for loopback on purpose must still get loopback."""
        for addrport in ('127.0.0.1:8100', '0.0.0.0:8100', 'localhost:8100'):
            with self.subTest(addrport=addrport):
                self.assertEqual(
                    apply_default_bind(['manage.py', 'runserver', addrport]),
                    ['manage.py', 'runserver', addrport],
                )

    def test_flags_do_not_count_as_an_address(self):
        self.assertEqual(
            apply_default_bind(['manage.py', 'runserver', '--noreload']),
            ['manage.py', 'runserver', '--noreload', f'{DEFAULT_BIND_HOST}:{DEFAULT_PORT}'],
        )

    def test_an_option_value_is_not_mistaken_for_an_address(self):
        """``--settings x`` puts a bare word where the positional would be."""
        self.assertEqual(
            apply_default_bind(['manage.py', 'runserver', '--settings', 'nexora_ai.settings.dev']),
            [
                'manage.py', 'runserver', '--settings', 'nexora_ai.settings.dev',
                f'{DEFAULT_BIND_HOST}:{DEFAULT_PORT}',
            ],
        )

    def test_other_commands_are_untouched(self):
        """Only runserver takes an addrport; nothing else may be rewritten."""
        for argv in (
            ['manage.py', 'migrate'],
            ['manage.py', 'test', '8100'],
            ['manage.py'],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(apply_default_bind(argv), argv)

    def test_the_input_list_is_not_mutated(self):
        argv = ['manage.py', 'runserver', '8100']
        apply_default_bind(argv)
        self.assertEqual(argv, ['manage.py', 'runserver', '8100'])
