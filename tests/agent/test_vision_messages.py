"""Carrying a page image to the model, and refusing to pretend when we cannot.

Reading a scanned BOQ means sending pictures of pages, and OpenAI takes those
as a **list of content parts** rather than a string. `ChatMessage.content` was
typed `str`, so the whole feature rests on that list surviving the trip to the
wire untouched.

The failure worth testing for is not a crash. It is the quiet one: a list
flattened to text somewhere in the middle of the stack produces a well-formed
request, a fluent answer, and an answer about nothing -- the model was asked to
transcribe a page it was never shown. There is no error anywhere to find that
by, which is why it is pinned here.
"""
from django.test import SimpleTestCase

from agent.providers.base import (ChatMessage, ProviderError, flatten_to_text,
                                  has_image, image_part, normalise_messages,
                                  text_of)

PNG = b'\x89PNG\r\n\x1a\n-not-really-a-png'


class ImagePartTests(SimpleTestCase):

    def test_builds_a_data_uri_openai_understands(self):
        part = image_part(PNG)
        self.assertEqual(part['type'], 'image_url')
        self.assertTrue(part['image_url']['url'].startswith('data:image/png;base64,'))

    def test_detail_is_high_by_default(self):
        """A BOQ page is a dense table of small digits. Downsampled, 4,728.82
        and 4,723.82 are the same picture -- and a wrong rate that looks right
        costs more than the tokens saved."""
        self.assertEqual(image_part(PNG)['image_url']['detail'], 'high')


class ContentSurvivesNormalisationTests(SimpleTestCase):

    def test_a_string_is_unchanged(self):
        wire = normalise_messages([ChatMessage(role='user', content='hello')])
        self.assertEqual(wire[0]['content'], 'hello')

    def test_a_list_of_parts_reaches_the_wire_intact(self):
        parts = [{'type': 'text', 'text': 'Transcribe this page.'}, image_part(PNG)]
        wire = normalise_messages([ChatMessage(role='user', content=parts)])
        self.assertEqual(wire[0]['content'], parts)
        self.assertEqual(wire[0]['content'][1]['type'], 'image_url')

    def test_dict_messages_still_work(self):
        """Call sites build messages both ways; tests and tools find dicts
        easier."""
        wire = normalise_messages([{'role': 'user', 'content': 'hi'}])
        self.assertEqual(wire[0]['content'], 'hi')


class TextOnlyBackendsTests(SimpleTestCase):
    """Ollama and echo cannot take parts. They must say so, not guess."""

    def test_text_parts_flatten_without_loss(self):
        wire = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'first'},
            {'type': 'text', 'text': 'second'},
        ]}]
        self.assertEqual(flatten_to_text(wire)[0]['content'], 'first\nsecond')

    def test_an_image_raises_rather_than_being_dropped(self):
        """The whole point. Silently posting the prompt without the image gets
        a confident answer about a document the model never saw -- which reads
        as a bad model rather than as a misconfiguration."""
        wire = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'Transcribe this page.'}, image_part(PNG),
        ]}]
        with self.assertRaises(ProviderError) as caught:
            flatten_to_text(wire)
        self.assertFalse(caught.exception.retryable)
        self.assertIn('vision', str(caught.exception).lower())

    def test_ordinary_string_messages_pass_straight_through(self):
        wire = [{'role': 'user', 'content': 'hello'}]
        self.assertEqual(flatten_to_text(wire), wire)

    def test_flattening_does_not_mutate_the_caller_s_messages(self):
        original = [{'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]}]
        flatten_to_text(original)
        self.assertIsInstance(original[0]['content'], list)


class HasImageTests(SimpleTestCase):

    def test_detects_a_non_text_part(self):
        self.assertTrue(has_image([{'type': 'text', 'text': 'x'}, image_part(PNG)]))

    def test_plain_text_and_strings_are_not_images(self):
        self.assertFalse(has_image('hello'))
        self.assertFalse(has_image([{'type': 'text', 'text': 'x'}]))


class TextOfTests(SimpleTestCase):

    def test_returns_a_string_unchanged(self):
        self.assertEqual(text_of('hello'), 'hello')

    def test_keeps_text_and_drops_everything_else(self):
        content = [{'type': 'text', 'text': 'Transcribe.'}, image_part(PNG)]
        self.assertEqual(text_of(content), 'Transcribe.')

    def test_none_is_empty_not_the_word_none(self):
        self.assertEqual(text_of(None), '')
