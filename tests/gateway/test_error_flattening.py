"""A refusal from HRM or ERP reaches the reader as its reason, not its code.

"That could not be completed (400)" and "Request failed with status 400" were
both shown to users while the far side had said exactly what was wrong, in a
shape -- a serializer's field errors -- that nothing here read.
"""
from django.test import SimpleTestCase

from service_gateway.client import ServiceClient, ServiceError, flatten_errors

from .test_service_client import ServiceClientTestCase, fake_response


class FlattenErrorsTests(SimpleTestCase):

    def test_field_errors_are_labelled_with_the_field(self):
        self.assertEqual(
            flatten_errors({'quantity': ['Must be greater than zero.']}),
            'quantity: Must be greater than zero.',
        )

    def test_non_field_errors_are_not_labelled(self):
        self.assertEqual(
            flatten_errors({'non_field_errors': ['Dates overlap an existing leave.']}),
            'Dates overlap an existing leave.',
        )

    def test_several_fields_are_joined(self):
        text = flatten_errors({'idempotency_key': ['Too long.'],
                               'option_id': ['Required.']})
        self.assertIn('idempotency key: Too long.', text)
        self.assertIn('option id: Required.', text)

    def test_nested_and_list_shapes(self):
        self.assertEqual(
            flatten_errors({'rows': [{'rate': ['Invalid.']}]}), 'rate: Invalid.',
        )
        self.assertEqual(flatten_errors(['One.', 'Two.']), 'One.; Two.')

    def test_an_html_error_page_is_not_a_reason(self):
        self.assertEqual(flatten_errors({'raw': '<html>…</html>'}), '')

    def test_nothing_readable_is_empty(self):
        self.assertEqual(flatten_errors({}), '')
        self.assertEqual(flatten_errors(None), '')


class RefusalMessageTests(ServiceClientTestCase):

    def _refusal(self, payload, status=400):
        with self.assertRaises(ServiceError) as caught:
            self.call(response=fake_response(status, payload))
        return caught.exception

    def test_a_field_error_dict_becomes_the_message(self):
        error = self._refusal({'work_breakdown': ['This field is required.']})
        self.assertEqual(error.message, 'work breakdown: This field is required.')
        self.assertNotIn('status 400', error.message)

    def test_a_plain_error_key_still_wins(self):
        error = self._refusal({'error': 'Already Pending', 'extra': ['x']})
        self.assertEqual(error.message, 'Already Pending')

    def test_an_unreadable_body_falls_back_to_the_status(self):
        error = self._refusal({})
        self.assertEqual(error.message, 'Request failed with status 400')
