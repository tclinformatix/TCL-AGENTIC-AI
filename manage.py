#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import sys

from nexora_ai.settings_module import setup_settings_module

# `runserver` binds 127.0.0.1 unless told otherwise, which makes the service
# reachable only from the machine it runs on -- so the chat panel works when the
# app is opened at localhost and quietly fails when the same app is opened at
# the host's LAN address, because 127.0.0.1 then means the *viewer's* machine.
# HRM and ERP sidestep this by always being started as `runserver 0.0.0.0:PORT`.
# Rather than depend on everyone remembering that argument, bind every
# interface by default here too. An explicit host still wins, so
# `runserver 127.0.0.1:8100` restricts it again.
DEFAULT_BIND_HOST = '0.0.0.0'
DEFAULT_PORT = '8100'

# Options that consume the next argument, which would otherwise look like the
# addrport positional and suppress the default.
VALUE_OPTIONS = frozenset({'--settings', '--pythonpath', '--verbosity', '-v'})


def apply_default_bind(argv):
    """Turn `runserver` and `runserver 8100` into `runserver 0.0.0.0:8100`."""
    if len(argv) < 2 or argv[1] != 'runserver':
        return argv

    argv = list(argv)
    skip_next = False

    for index, arg in enumerate(argv[2:], start=2):
        if skip_next:
            skip_next = False
            continue
        if arg.startswith('-'):
            skip_next = arg in VALUE_OPTIONS
            continue
        # The only positional runserver takes is addrport. A bare port is the
        # usual way to write it and is exactly the case that binds loopback by
        # accident; anything carrying a host is left alone.
        if arg.isdigit():
            argv[index] = f'{DEFAULT_BIND_HOST}:{arg}'
        return argv

    return [*argv, f'{DEFAULT_BIND_HOST}:{DEFAULT_PORT}']


def main():
    """Run administrative tasks."""
    setup_settings_module()
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(apply_default_bind(sys.argv))


if __name__ == '__main__':
    main()
