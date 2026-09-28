"""The budget arithmetic, and what it says when a budget does not fit.

Every figure here is computed in Python. `agent.interactions.Fact` states why:
numbers the user is about to act on must not have been through a language
model, and a budget total is the most consequential number this feature
produces -- somebody commits to it in a tender.

The figures below are the real Purbachal RCC pile line (4.07.05: 1,235.87 Cum
at 17,430.89) and the components the model actually returned for it.
"""
from decimal import Decimal

from unittest import mock

from django.test import SimpleTestCase

from agent.tools.results import Status

from agent.budgeting import fit

BOQ_QUANTITY = '1235.87'
BOQ_RATE = '17430.89'

# What the model returned for this line, with rates attached.
COMPONENTS = [
    {'name': 'Cement OPC 42.5N', 'kind': 'raw_material', 'unit': 'kg',
     'per_unit': '400', 'rate': '11.50', 'rate_source_label': 'last purchase'},
    {'name': 'Coarse sand FM 2.5', 'kind': 'raw_material', 'unit': 'Cum',
     'per_unit': '0.45', 'rate': '2600', 'rate_source_label': 'last purchase'},
    {'name': '20mm stone chips', 'kind': 'raw_material', 'unit': 'Cum',
     'per_unit': '0.85', 'rate': '4200', 'rate_source_label': 'last purchase'},
    {'name': 'Concrete placing labour', 'kind': 'service', 'unit': 'man-day',
     'per_unit': '1.2', 'rate': '800', 'rate_source_label': 'an approved budget'},
]


class PricingTests(SimpleTestCase):

    def test_per_unit_coefficients_extend_to_the_boq_quantity(self):
        """400 kg of cement per Cum, over 1,235.87 Cum."""
        priced = fit.price_components(COMPONENTS, BOQ_QUANTITY)
        cement = priced[0]
        self.assertEqual(Decimal(cement['quantity']), Decimal('494348.00'))
        self.assertEqual(Decimal(cement['cost']), Decimal('5685002.00'))

    def test_arithmetic_is_decimal_not_float(self):
        """0.1 + 0.2 in binary floating point fails an equality a person would
        expect to pass, and this comparison decides whether a budget is
        reported as fitting."""
        priced = fit.price_components(
            [{'name': 'x', 'per_unit': '0.1', 'rate': '0.2'}], '3',
        )
        self.assertEqual(Decimal(priced[0]['cost']), Decimal('0.06'))

    def test_a_component_with_no_rate_costs_nothing_rather_than_zero(self):
        priced = fit.price_components(
            [{'name': 'Wastage', 'per_unit': '0.03', 'rate': None}], BOQ_QUANTITY,
        )
        self.assertIsNone(priced[0]['cost'])
        # Three places, because that is what ERP stores. The unrounded product
        # here is 37.0761; see `QuantitiesFitWhatERPStoresTests` for why the
        # extra digit is not merely untidy but a commit failure.
        self.assertEqual(Decimal(priced[0]['quantity']), Decimal('37.076'))

    def test_inputs_are_not_mutated(self):
        original = [dict(COMPONENTS[0])]
        fit.price_components(original, BOQ_QUANTITY)
        self.assertNotIn('cost', original[0])


class SummaryTests(SimpleTestCase):

    def _summary(self, components=None):
        priced = fit.price_components(components or COMPONENTS, BOQ_QUANTITY)
        return priced, fit.summarise(priced, BOQ_QUANTITY, BOQ_RATE)

    def test_allowed_is_the_boq_lines_own_value(self):
        """Per line -- not the project value, not the whole BOQ."""
        _priced, summary = self._summary()
        self.assertEqual(
            Decimal(summary['allowed']),
            (Decimal(BOQ_QUANTITY) * Decimal(BOQ_RATE)).quantize(Decimal('0.01')),
        )

    def test_a_budget_inside_the_boq_rate_fits(self):
        _priced, summary = self._summary()
        self.assertTrue(summary['fits'])
        self.assertTrue(summary['complete'])
        self.assertGreater(Decimal(summary['gap']), 0)

    def test_an_incomplete_budget_never_reports_as_fitting(self):
        """This is the guard against tendering below cost. A budget missing a
        rate is cheap *because* it is missing something."""
        components = COMPONENTS + [
            {'name': 'Wastage', 'kind': 'overhead', 'unit': 'Cum',
             'per_unit': '0.03', 'rate': None},
        ]
        _priced, summary = self._summary(components)
        self.assertFalse(summary['fits'])
        self.assertFalse(summary['complete'])
        self.assertEqual(summary['unpriced'], ['Wastage'])

    def test_over_budget_is_reported_as_a_positive_overrun(self):
        expensive = [dict(COMPONENTS[0], rate='100')]
        _priced, summary = self._summary(expensive)
        self.assertFalse(summary['fits'])
        self.assertGreater(Decimal(summary['over_by']), 0)
        self.assertLess(Decimal(summary['gap']), 0)

    def test_costs_are_split_by_kind(self):
        _priced, summary = self._summary()
        self.assertIn('raw_material', summary['by_kind'])
        self.assertIn('service', summary['by_kind'])
        total = sum(Decimal(v) for v in summary['by_kind'].values())
        self.assertEqual(total, Decimal(summary['planned']))


class ExplainTests(SimpleTestCase):
    """"It does not fit" is useless. Which components and by how much is not."""

    def test_a_budget_that_fits_needs_no_explanation(self):
        priced = fit.price_components(COMPONENTS, BOQ_QUANTITY)
        summary = fit.summarise(priced, BOQ_QUANTITY, BOQ_RATE)
        self.assertEqual(fit.explain(priced, summary, BOQ_QUANTITY, BOQ_RATE), [])

    def test_an_overrun_names_the_components_responsible(self):
        expensive = [
            dict(COMPONENTS[0], rate='100'),
            dict(COMPONENTS[3], rate='800'),
        ]
        priced = fit.price_components(expensive, BOQ_QUANTITY)
        summary = fit.summarise(priced, BOQ_QUANTITY, BOQ_RATE)
        lines = fit.explain(priced, summary, BOQ_QUANTITY, BOQ_RATE)

        joined = ' '.join(lines)
        self.assertIn('over by', joined)
        self.assertIn('Cement OPC 42.5N', joined)

    def test_the_overrun_is_stated_per_unit_against_the_boq_rate(self):
        """A per-unit figure is what an estimator compares; a total is what
        they have already seen on the card."""
        expensive = [dict(COMPONENTS[0], rate='100')]
        priced = fit.price_components(expensive, BOQ_QUANTITY)
        summary = fit.summarise(priced, BOQ_QUANTITY, BOQ_RATE)
        joined = ' '.join(fit.explain(priced, summary, BOQ_QUANTITY, BOQ_RATE))
        self.assertIn('per unit', joined)
        self.assertIn('17,430.89', joined)

    def test_where_each_rate_came_from_is_carried_into_the_explanation(self):
        """A rate that can be pointed at in a review meeting, beside the
        number it produced."""
        expensive = [dict(COMPONENTS[0], rate='100',
                          rate_source_label='last purchase, 2026-08-01')]
        priced = fit.price_components(expensive, BOQ_QUANTITY)
        summary = fit.summarise(priced, BOQ_QUANTITY, BOQ_RATE)
        joined = ' '.join(fit.explain(priced, summary, BOQ_QUANTITY, BOQ_RATE))
        self.assertIn('last purchase, 2026-08-01', joined)

    def test_missing_rates_are_reported_before_any_overrun(self):
        components = [dict(COMPONENTS[0], rate=None)]
        priced = fit.price_components(components, BOQ_QUANTITY)
        summary = fit.summarise(priced, BOQ_QUANTITY, BOQ_RATE)
        lines = fit.explain(priced, summary, BOQ_QUANTITY, BOQ_RATE)
        self.assertTrue(lines[0].startswith('No rate is known'))


class BudgetHeaderIsCreatedOnTheWayTests(SimpleTestCase):
    """A BOQ line with no budget yet is not a dead end.

    The **bulk** import path creates a `BOQBudgetingHeader` per row; ERP's
    single-create endpoint does not. So an item added one at a time — through
    this assistant or through ERP's own form — had nowhere to put budget
    lines, and budgeting stopped with "open the BOQ item once", which was both
    a dead end and not true.

    The header is an empty container with a title and a version 1. Creating it
    is part of budgeting, not a separate decision, and by this point the user
    has already agreed to the budget on the card.
    """

    def _run(self, arguments, header_answer=None, post_error=None):
        from agent.tools.catalog.erp import budget_build

        calls = []

        def fake_post(endpoint, context, payload, **kwargs):
            calls.append((endpoint, payload))
            if 'boq-budgeting-header' in endpoint:
                if post_error is not None:
                    raise post_error
                return header_answer
            return {'data': {'id': 'job-1'}}

        with mock.patch('agent.tools.catalog._erp_http.post', fake_post):
            result = budget_build.build_budget(arguments, mock.Mock())
        return result, calls

    def _args(self, **extra):
        base = {
            'company_id': 'erp-uuid-1',
            'boq_line_id': 'line-9',
            'budget_header_id': '',
            'budget_title': 'RCC works in pile cap',
            'rows': [{'boq_item_sku': 'CEM-1', 'planned_quantity': '10',
                      'planned_rate': '500', 'unit_code': 'kg',
                      'boq_item_type': 'raw_material', 'consumption': '0'}],
        }
        base.update(extra)
        return base

    def test_the_header_is_created_then_the_lines_are_sent_to_it(self):
        result, calls = self._run(self._args(), header_answer={'id': 'bh-7'})

        self.assertEqual(len(calls), 2)
        self.assertIn('boq-budgeting-header', calls[0][0])
        self.assertEqual(calls[0][1]['boq_header_line'], 'line-9')
        # Named after the BOQ item, so the budget list is readable rather than
        # forty rows called "Budget".
        self.assertEqual(calls[0][1]['title'], 'RCC works in pile cap')
        self.assertEqual(calls[1][1]['params']['budget_header_id'], 'bh-7')
        self.assertEqual(result.status, Status.OK)

    def test_created_by_is_never_sent(self):
        """ERP sets it from the caller's token. Same rule as every other
        derived field."""
        _result, calls = self._run(self._args(), header_answer={'id': 'bh-7'})
        self.assertNotIn('created_by', calls[0][1])

    def test_an_existing_header_is_used_and_no_second_one_is_made(self):
        _result, calls = self._run(self._args(budget_header_id='bh-existing'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]['params']['budget_header_id'],
                         'bh-existing')

    def test_a_header_that_could_not_be_made_adds_no_lines(self):
        result, calls = self._run(self._args(), header_answer={})
        self.assertEqual(result.status, Status.UNAVAILABLE)
        # And nothing was posted to the line endpoint.
        self.assertEqual(len(calls), 1)

    def test_no_boq_line_is_invalid_rather_than_a_headerless_write(self):
        result, calls = self._run(self._args(boq_line_id=''))
        self.assertEqual(result.status, Status.INVALID)
        self.assertEqual(calls, [])


class TheImportIsWhereTheUserIsSentTests(SimpleTestCase):
    """"Sent to ERP for checking" has to end on a screen.

    `build_budget` is the one write in this service that is not over when it
    returns: ERP holds the rows at VALIDATED with nothing saved, waiting for
    somebody to confirm them. The reply said so and stopped there, which left
    the user holding a sentence about a place they had no way to reach — and
    the rows sitting unconfirmed until they expired.

    So the first reference is the **job**, marked `record` so the runtime
    follows it (`agent.runtime._navigation`), and it carries `?bulk_job=` so
    the page opens its bulk history modal expanded on that import rather than
    on a list of counts.
    """

    def _run(self, job_answer):
        from agent.tools.catalog.erp import budget_build

        def fake_post(endpoint, context, payload, **kwargs):
            return job_answer

        arguments = {
            'company_id': 'erp-uuid-1',
            'boq_line_id': 'line-9',
            'budget_header_id': 'bh-7',
            'rows': [{'boq_item_sku': 'CEM-1', 'planned_quantity': '10',
                      'planned_rate': '500', 'unit_code': 'kg',
                      'boq_item_type': 'raw_material', 'consumption': '0'}],
        }
        with mock.patch('agent.tools.catalog._erp_http.post', fake_post):
            return budget_build.build_budget(arguments, mock.Mock())

    def test_the_first_reference_opens_the_job(self):
        result = self._run({'data': {'id': 'job-77'}})

        first = result.references[0]
        self.assertEqual(
            first['href'],
            '/project-management/budget-management/budget-items/'
            'bh-7?company_id=erp-uuid-1&bulk_job=job-77',
        )
        # `record` is what the runtime follows. Without it the link is in the
        # transcript and the user is still where they were.
        self.assertTrue(first['record'])

    def test_the_budget_list_stays_as_the_second_way_back(self):
        result = self._run({'data': {'id': 'job-77'}})
        self.assertEqual(result.references[1]['href'],
                         '/project-management/budget-management')

    def test_ERP_answering_without_a_job_id_navigates_nowhere(self):
        """Better no redirect than one to an empty budget.

        The page would render fine and show nothing, and "nothing there" reads
        as "it did not work" — which is exactly the wrong conclusion, since the
        rows may well have been accepted.
        """
        result = self._run({'data': {}})
        self.assertEqual(len(result.references), 1)
        self.assertNotIn('record', result.references[0])

    def test_the_model_is_told_not_to_describe_a_result(self):
        """Nothing has been saved. A model that says "budget created" here is
        wrong, and `ClaimGate` cannot know that from a tool that returned OK."""
        result = self._run({'data': {'id': 'job-77'}})
        self.assertIn('nothing has been saved', result.note.lower())


class QuantitiesFitWhatERPStoresTests(SimpleTestCase):
    """A quantity ERP will not accept must never reach a card.

    `planned_quantity` is a `DecimalField(decimal_places=3)`, and a coefficient
    times a BOQ quantity routinely has more than three: `0.84 × 120.5` is
    `101.22000`. ERP's serialiser refuses that — **at commit, not at
    validation**. So the job reported every row valid, the user pressed import,
    and every row failed afterwards, which is the worst possible place to find
    out.
    """

    def _one(self, per_unit, boq_quantity, rate='100'):
        priced = fit.price_components(
            [{'per_unit': per_unit, 'rate': rate, 'item': {'sku': 'X'}}],
            boq_quantity,
        )
        return priced[0]

    def test_a_long_product_is_cut_to_three_places(self):
        self.assertEqual(self._one('0.84', '120.5')['quantity'], '101.220')

    def test_half_way_rounds_up(self):
        self.assertEqual(self._one('0.0025', '1')['quantity'], '0.003')

    def test_a_short_quantity_is_left_alone_in_value(self):
        self.assertEqual(Decimal(self._one('2', '3')['quantity']), Decimal('6'))

    def test_the_cost_is_taken_from_the_rounded_quantity(self):
        """Otherwise the card's total is not the total of the rows saved.

        `Fact` says numbers the user acts on come from Python; it follows that
        they have to be the *same* numbers the write carries.
        """
        entry = self._one('0.84', '120.5', rate='10')
        self.assertEqual(entry['quantity'], '101.220')
        self.assertEqual(Decimal(entry['cost']),
                         Decimal('101.220') * Decimal('10'))
