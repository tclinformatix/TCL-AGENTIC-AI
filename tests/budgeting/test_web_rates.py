"""Rates from the open web, and the four things that keep them honest.

This is the only place in budgeting where a model is shown a price, and the
only place this service fetches a URL. Both are worth a test apiece:

* **off by default** -- an empty allowlist means no request is ever made, so a
  deployment that never configures this never acquires an outbound fetcher;
* **the operator owns the URL** -- the model never sees one, and a source that
  is not https with a hostname is dropped rather than half-honoured;
* **the quote is checked in Python** -- a price whose quoted sentence is not on
  the fetched page, character for character, is discarded. A model cannot talk
  its way past a substring check;
* **nothing raises** -- a dead host, a redirect, a PDF, a rate limit all come
  back as "no rate", which becomes a question for the user.
"""
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from agent.rates import web

SOURCE = 'Steel Index|https://rates.example.com/search?q={query}'

PAGE = """
<html><head><style>.x{color:red}</style></head><body>
<h1>Deformed bar prices</h1>
<table><tr><td>500W deformed bar, 16mm</td><td>BDT 124,840 per MT</td></tr></table>
</body></html>
"""


def reply(text):
    return mock.Mock(text=text, usage=None)


class SourceParsingTests(SimpleTestCase):

    def test_no_configuration_means_the_feature_is_off(self):
        with override_settings(NEXORA_AI_RATE_SOURCES=[]):
            self.assertFalse(web.enabled())
            self.assertEqual(web.sources(), [])

    def test_a_configured_source_carries_its_label_and_host(self):
        with override_settings(NEXORA_AI_RATE_SOURCES=[SOURCE]):
            source = web.sources()[0]
            self.assertEqual(source.label, 'Steel Index')
            self.assertEqual(source.host, 'rates.example.com')

    def test_only_the_material_is_substituted_into_the_operators_url(self):
        with override_settings(NEXORA_AI_RATE_SOURCES=[SOURCE]):
            url = web.sources()[0].url_for('500W deformed bar 16mm')
        self.assertEqual(
            url, 'https://rates.example.com/search?q=500W+deformed+bar+16mm')

    def test_a_source_that_is_not_https_is_dropped_not_half_honoured(self):
        """A misconfiguration that silently became "fetch anything" is the one
        that matters here."""
        with override_settings(NEXORA_AI_RATE_SOURCES=[
            'Plain|http://rates.example.com/?q={query}',
            'No query|https://rates.example.com/',
            'Not a url|{query}',
        ]):
            self.assertEqual(web.sources(), [])


class PageTextTests(SimpleTestCase):

    def test_scripts_and_markup_are_gone_and_the_prices_are_not(self):
        text = web.text_of(PAGE)
        self.assertNotIn('<td>', text)
        self.assertNotIn('color:red', text)
        self.assertIn('BDT 124,840 per MT', text)


class ReadPriceTests(SimpleTestCase):
    """The model is handed one page and asked to copy from it."""

    def _read(self, answer, page=None):
        with mock.patch.object(web, '_complete', return_value=reply(answer)):
            with mock.patch.object(web, 'get_provider', return_value=object()):
                return web.read_price('500W deformed bar', 'MT',
                                      page if page is not None else web.text_of(PAGE))

    def test_a_quoted_price_that_is_on_the_page_is_kept(self):
        found = self._read(
            '{"rate": "124840", "currency": "BDT", "unit": "MT", '
            '"quote": "500W deformed bar, 16mm BDT 124,840 per MT", '
            '"found": true}')
        self.assertEqual(found['rate'], '124840')
        self.assertEqual(found['currency'], 'BDT')

    def test_a_price_whose_quote_is_not_on_the_page_is_discarded(self):
        """The whole safeguard. A paraphrase, a hallucinated row, or a figure
        recalled from training all fail the same check."""
        found = self._read(
            '{"rate": "98000", "currency": "BDT", "unit": "MT", '
            '"quote": "Deformed bar is around 98,000 taka a tonne", '
            '"found": true}')
        self.assertIsNone(found)

    def test_a_price_with_no_quote_at_all_is_discarded(self):
        self.assertIsNone(self._read('{"rate": "124840", "found": true}'))

    def test_found_false_is_a_good_answer_not_an_error(self):
        self.assertIsNone(self._read('{"found": false}'))

    def test_grouping_is_stripped_from_the_rate(self):
        found = self._read(
            '{"rate": "1,24,840", "currency": "BDT", "unit": "MT", '
            '"quote": "500W deformed bar, 16mm BDT 124,840 per MT", '
            '"found": true}')
        self.assertEqual(found['rate'], '124840')

    def test_a_rate_that_is_not_a_number_is_discarded(self):
        found = self._read(
            '{"rate": "about 125k", "unit": "MT", '
            '"quote": "500W deformed bar, 16mm BDT 124,840 per MT", '
            '"found": true}')
        self.assertIsNone(found)

    def test_prose_around_the_json_is_survivable(self):
        found = self._read(
            'Here is the price:\n```json\n'
            '{"rate": "124840", "currency": "BDT", "unit": "MT", '
            '"quote": "500W deformed bar, 16mm BDT 124,840 per MT", '
            '"found": true}\n```')
        self.assertEqual(found['rate'], '124840')


class LookupTests(SimpleTestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_nothing_is_fetched_when_nothing_is_configured(self):
        with override_settings(NEXORA_AI_RATE_SOURCES=[]):
            with mock.patch.object(web, 'fetch') as fetch:
                self.assertIsNone(web.lookup('cement'))
        fetch.assert_not_called()

    def test_a_found_rate_carries_its_source_url_and_date(self):
        with override_settings(NEXORA_AI_RATE_SOURCES=[SOURCE]):
            with mock.patch.object(web, 'fetch', return_value='page text'):
                with mock.patch.object(web, 'read_price',
                                       return_value={'rate': '124840',
                                                     'currency': 'BDT',
                                                     'unit': 'MT',
                                                     'quote': 'q'}):
                    found = web.lookup('500W deformed bar', 'MT')

        self.assertEqual(found['source'], 'web')
        self.assertEqual(found['source_label'], 'Steel Index')
        self.assertIn('rates.example.com', found['source_url'])
        self.assertTrue(found['fetched_on'])

    def test_the_same_material_is_not_fetched_twice(self):
        """Forty components must not make forty requests to one site every
        time a budget is rebuilt."""
        with override_settings(NEXORA_AI_RATE_SOURCES=[SOURCE]):
            with mock.patch.object(web, 'fetch', return_value='page') as fetch:
                with mock.patch.object(web, 'read_price',
                                       return_value={'rate': '1', 'quote': 'q'}):
                    web.lookup('cement')
                    web.lookup('cement')
        self.assertEqual(fetch.call_count, 1)

    def test_a_miss_is_remembered_too(self):
        """A material nobody sells must not be looked up again all afternoon."""
        with override_settings(NEXORA_AI_RATE_SOURCES=[SOURCE]):
            with mock.patch.object(web, 'fetch', return_value='page') as fetch:
                with mock.patch.object(web, 'read_price', return_value=None):
                    self.assertIsNone(web.lookup('unobtainium'))
                    self.assertIsNone(web.lookup('unobtainium'))
        self.assertEqual(fetch.call_count, 1)

    def test_a_dead_host_is_no_rate_rather_than_an_error(self):
        """It never blocks a reply. A missing rate becomes a question."""
        with override_settings(NEXORA_AI_RATE_SOURCES=[SOURCE]):
            with mock.patch.object(web, 'requests') as http:
                http.get.side_effect = OSError('no route to host')
                self.assertIsNone(web.lookup('cement'))
