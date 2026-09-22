"""What happens when a ceiling says no.

Two ceilings sit in front of the assistant and they are wildly different
lengths. This service's own per-person throttle clears in seconds. The model
provider's quota can be a day -- a hosted free tier is 50 requests, which one
afternoon of testing spends.

Collapsing both into "try again later" leaves somebody either giving up on a
wait they could have sat through, or refreshing for hours at something that
will not clear today. So both answer with a number, and these tests are about
that number being right and reaching the browser.
"""
import json
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from agent.providers.base import (ChatMessage, ProviderError, humanise_wait,
                                  parse_duration, retry_after_seconds)
from agent.providers.openai_compatible import OpenAICompatibleProvider
from conversations import throttling


class DurationParsingTests(SimpleTestCase):
    """OpenAI's `28m48s` shapes, which are not a standard anything."""

    def test_the_shapes_the_headers_use(self):
        self.assertEqual(parse_duration('0s'), 0)
        self.assertEqual(parse_duration('45s'), 45)
        self.assertEqual(parse_duration('28m48s'), 28 * 60 + 48)
        self.assertAlmostEqual(parse_duration('23h44m4.412s'),
                               23 * 3600 + 44 * 60 + 4.412)

    def test_milliseconds_are_not_minutes(self):
        """The one that matters. Read the wrong way round, `120ms` becomes two
        minutes and somebody is told to come back after lunch for a limit that
        cleared before they finished reading."""
        self.assertAlmostEqual(parse_duration('120ms'), 0.12)

    def test_nonsense_is_unknown_rather_than_zero(self):
        for text in (None, '', 'soon', 'later today'):
            with self.subTest(text=text):
                self.assertIsNone(parse_duration(text))


class RetryAfterTests(SimpleTestCase):

    def test_the_standard_header_wins(self):
        self.assertEqual(
            retry_after_seconds({'Retry-After': '30'}, ''), 30,
        )

    def test_openais_countdown_header_is_used_when_there_is_no_standard_one(self):
        self.assertEqual(
            retry_after_seconds({'x-ratelimit-reset-requests': '2m30s'}, ''), 150,
        )

    def test_the_refusal_text_is_the_last_resort(self):
        """The only source left when a proxy has eaten the headers."""
        body = json.dumps({'error': {
            'message': 'Rate limit reached ... Please try again in 28m48s. Visit ...',
        }})
        self.assertEqual(retry_after_seconds({}, body), 28 * 60 + 48)

    def test_nothing_said_is_unknown_not_immediately(self):
        """Guessing short is how a client hammers a backend that has just
        asked it to stop."""
        self.assertIsNone(retry_after_seconds({}, 'no idea'))

    def test_headers_are_matched_regardless_of_case(self):
        self.assertEqual(retry_after_seconds({'retry-after': '5'}, ''), 5)


class HumaniseTests(SimpleTestCase):

    def test_it_rounds_up_never_down(self):
        """Told "28 minutes" for a 28m48s wait, somebody comes back early, is
        refused again, and now distrusts the number too."""
        self.assertEqual(humanise_wait(28 * 60 + 48), 'in about 29 minutes')

    def test_the_short_end_is_not_given_false_precision(self):
        self.assertEqual(humanise_wait(2), 'in a few seconds')

    def test_a_days_wait_is_said_in_hours(self):
        self.assertEqual(humanise_wait(23 * 3600 + 44 * 60), 'in about 24 hours')

    def test_unknown_stays_empty_so_the_sentence_can_omit_it(self):
        self.assertEqual(humanise_wait(None), '')


class ProviderRateLimitTests(SimpleTestCase):
    """What the provider raises, and what it quietly absorbs."""

    def setUp(self):
        from agent.providers import openai_compatible

        openai_compatible._DIALECT.clear()
        self.addCleanup(openai_compatible._DIALECT.clear)

    def _run(self, responses):
        """``responses`` is a list of ``(status, headers, body)``."""
        import asyncio

        sent = []
        queue = list(responses)

        class FakeResponse:
            def __init__(self, status, headers, body):
                self.status_code = status
                self.headers = headers
                self._body = body

            async def aiter_lines(self):
                yield 'data: [DONE]'

            async def aread(self):
                return (self._body or '').encode()

        class FakeStream:
            def __init__(self, spec):
                self.spec = spec

            async def __aenter__(self):
                return FakeResponse(*self.spec)

            async def __aexit__(self, *exc):
                return False

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def stream(self, method, url, json=None, **kwargs):
                sent.append(json or {})
                return FakeStream(queue.pop(0) if queue else (200, {}, ''))

        provider = OpenAICompatibleProvider(
            model='gpt-5.6-luna', base_url='https://api.openai.com/v1',
        )

        async def run():
            async for _ in provider.stream_chat(
                [ChatMessage(role='user', content='hi')],
            ):
                pass

        with mock.patch(
            'agent.providers.openai_compatible.httpx.AsyncClient',
            return_value=FakeClient(),
        ), mock.patch('agent.providers.openai_compatible.asyncio.sleep'):
            asyncio.run(run())
        return sent

    def test_a_short_wait_is_sat_out_rather_than_shown_to_anybody(self):
        """A per-minute cap that refills in two seconds is not news. The user
        would spend longer reading the apology than the wait."""
        sent = self._run([
            (429, {'Retry-After': '2'}, '{}'),
            (200, {}, ''),
        ])
        self.assertEqual(len(sent), 2)

    def test_a_long_wait_is_raised_with_the_time_in_the_sentence(self):
        body = json.dumps({'error': {
            'message': 'Rate limit reached ... Please try again in 28m48s.'}})
        with self.assertRaises(ProviderError) as caught:
            self._run([(429, {}, body)] * 4)

        error = caught.exception
        self.assertEqual(error.status_code, 429)
        self.assertTrue(error.retryable)
        self.assertEqual(error.retry_after, 28 * 60 + 48)
        self.assertIn('29 minutes', error.message)

    def test_an_unknown_wait_still_says_something_usable(self):
        with self.assertRaises(ProviderError) as caught:
            self._run([(429, {}, '{}')] * 4)
        self.assertIn('usage limit', caught.exception.message)

    def test_it_does_not_sit_out_short_waits_forever(self):
        """Bounded, because the caller is a person watching a cursor."""
        with self.assertRaises(ProviderError):
            self._run([(429, {'Retry-After': '1'}, '{}')] * 8)


@override_settings(REST_FRAMEWORK={'DEFAULT_THROTTLE_RATES': {'nexora_ai_chat': '3/min'}})
class OwnThrottleTests(TestCase):
    """This service's own ceiling, on the view the browser actually uses.

    `ConversationStreamView` is a plain async Django view -- it has to be, for
    SSE under ASGI -- so DRF's throttle classes never ran on it. The rate was
    applied to the scripted path nobody calls and not to the streaming path
    everybody does.
    """

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_it_allows_up_to_the_rate_then_refuses(self):
        for attempt in range(3):
            allowed, wait = throttling.check('user-1')
            self.assertTrue(allowed, f'refused on attempt {attempt + 1}')
            self.assertIsNone(wait)

        allowed, wait = throttling.check('user-1')
        self.assertFalse(allowed)
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, 60)

    def test_one_persons_usage_does_not_refuse_another(self):
        for _ in range(3):
            throttling.check('user-1')
        self.assertTrue(throttling.check('user-2')[0])

    def test_being_refused_does_not_extend_the_ban(self):
        """A client that retries on 429 would otherwise hold its own window
        permanently full and lock itself out for as long as it kept trying --
        which is exactly when it most needs to get back in."""
        for _ in range(3):
            throttling.check('user-1')
        first = throttling.check('user-1')[1]
        for _ in range(5):
            throttling.check('user-1')
        self.assertLessEqual(throttling.check('user-1')[1], first)

    @override_settings(REST_FRAMEWORK={'DEFAULT_THROTTLE_RATES': {}})
    def test_no_configured_rate_means_no_ceiling(self):
        """Failing closed here would be a worse outage than the one the
        throttle prevents."""
        for _ in range(50):
            self.assertTrue(throttling.check('user-1')[0])

    @override_settings(REST_FRAMEWORK={'DEFAULT_THROTTLE_RATES': {'nexora_ai_chat': 'nonsense'}})
    def test_a_malformed_rate_means_no_ceiling(self):
        self.assertTrue(throttling.check('user-1')[0])
