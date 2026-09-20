"""Test runner that keeps the suite off the live Nexora mesh.

Every client in this service -- the token validator, the HRM and ERP gateways,
the LLM providers -- derives its address from settings, and in a developer's
checkout those settings point at real servers. HRM learned what that costs: its
suite was quietly calling the real ERP dev server over HTTP, so a test's result
depended on whether ERP happened to be up and what its database held.

This runner replaces the shared HTTP session with one that refuses immediately,
raising the same ``ConnectionError`` an unreachable service produces -- which
every client here already handles. A test that needs a real answer patches its
client, and a patch applied inside a test sits on top of this one.

The gateway's circuit breakers are cleared between the suite's setup and
teardown for the same reason HRM holds its breaker shut: breaker state is
process-global, so one refused call would otherwise open the circuit and
short-circuit a *later* test's patched client, making outcomes depend on the
order the suite ran in.
"""
from types import SimpleNamespace
from unittest import mock

import requests
from django.test.runner import DiscoverRunner


def _refuse(*args, **kwargs):
    raise requests.exceptions.ConnectionError(
        "The Nexora mesh is not reachable from the Nexora AI test suite. Patch "
        "the client in the test that needs a response."
    )


class _RefusingSession:
    """Stands in for ``requests.Session``; every verb refuses."""

    get = post = put = patch = delete = request = staticmethod(_refuse)

    def close(self):
        pass


class OfflineMeshRunner(DiscoverRunner):

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        offline_requests = SimpleNamespace(
            get=_refuse, post=_refuse, put=_refuse, patch=_refuse, delete=_refuse,
            request=_refuse, Session=_RefusingSession, exceptions=requests.exceptions,
        )
        self._patchers = [
            mock.patch('authentication.http_session.get_session', _RefusingSession),
            mock.patch('service_gateway.client.requests', offline_requests),
        ]
        for patcher in self._patchers:
            patcher.start()

        from service_gateway.circuit import CircuitBreaker
        CircuitBreaker.reset_all()

    def teardown_test_environment(self, **kwargs):
        for patcher in reversed(getattr(self, '_patchers', [])):
            patcher.stop()
        from service_gateway.circuit import CircuitBreaker
        CircuitBreaker.reset_all()
        super().teardown_test_environment(**kwargs)
