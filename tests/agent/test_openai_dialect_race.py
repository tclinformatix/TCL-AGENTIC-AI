"""Two requests refused for the same parameter, straight after a restart."""
import json

from django.test import SimpleTestCase

from agent.providers.openai_compatible import _DIALECT, OpenAICompatibleProvider

REFUSAL = json.dumps({'error': {
    'param': 'max_tokens', 'code': 'unsupported_parameter',
    'message': "Use 'max_completion_tokens' instead.",
}})


class ConcurrentLearningTests(SimpleTestCase):

    def setUp(self):
        self.provider = OpenAICompatibleProvider(
            model='race-model', base_url='https://llm.test/v1', api_key='k')
        _DIALECT.pop((self.provider.base_url, self.provider.model), None)
        self.addCleanup(_DIALECT.pop, (self.provider.base_url, self.provider.model), None)

    def test_the_slower_of_two_refused_requests_also_retries(self):
        # Both were built before anything was learned.
        first = frozenset(self.provider._dialect())
        second = frozenset(self.provider._dialect())

        self.assertTrue(self.provider._learn(400, REFUSAL, first))
        # The lesson is already in the shared set -- but not in this request.
        self.assertTrue(self.provider._learn(400, REFUSAL, second))

    def test_a_request_already_carrying_the_fix_does_not_loop(self):
        self.provider._learn(400, REFUSAL, frozenset())
        applied = frozenset(self.provider._dialect())
        self.assertFalse(self.provider._learn(400, REFUSAL, applied))
