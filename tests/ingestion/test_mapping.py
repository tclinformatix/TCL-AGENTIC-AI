"""Turning what the document said into what ERP's bulk spec accepts.

Every case here is one the real Purbachal BOQ actually contains. The awkward
ones are on page 3, and they are awkward in ways that matter:

* a Lot line with an amount and no quantity or rate, which ERP cannot store as
  it stands because both are required;
* a line whose every numeric cell is a dash, which must not become zero;
* descriptions that are a paragraph, against an `item_name` column of 200.
"""
from django.test import SimpleTestCase

from agent.ingestion import arithmetic
from agent.ingestion.mapping import (ERP_KEYS, clean_unit, item_name_from,
                                     map_rows, to_erp_rows)


class UnitTests(SimpleTestCase):

    def test_obvious_spelling_differences_are_normalised(self):
        """So a whole BOQ does not fail on a full stop."""
        self.assertEqual(clean_unit('Cum.'), 'Cum')
        self.assertEqual(clean_unit('cu.m'), 'Cum')
        self.assertEqual(clean_unit('Nos'), 'Each')
        self.assertEqual(clean_unit('Per site'), 'Lot')

    def test_an_unknown_unit_is_passed_through_not_guessed(self):
        """ERP owns the unit list and reports an unknown one per row. A
        plausible substitution here would be silent and wrong."""
        self.assertEqual(clean_unit('Rmt-special'), 'Rmt-special')

    def test_blank_stays_blank(self):
        self.assertIsNone(clean_unit(''))
        self.assertIsNone(clean_unit(None))


class ItemNameTests(SimpleTestCase):

    def test_takes_the_first_clause_of_a_real_description(self):
        name = item_name_from(
            'RCC-30SCBP: Reinforced cement concrete work for cast-in-situ pile '
            'with minimum cement content and maximum water cement ratio as '
            'specified by the laboratory'
        )
        self.assertTrue(name.startswith('RCC-30SCBP: Reinforced cement concrete'))
        self.assertLessEqual(len(name), 91)

    def test_a_short_leading_tag_keeps_what_follows(self):
        """'BCIS_HRM' alone names nothing."""
        name = item_name_from('BCIS_HRM: Boring by HYDRAULIC ROTARY METHOD using crawler')
        self.assertIn('Boring', name)

    def test_a_short_description_is_used_whole(self):
        self.assertEqual(item_name_from('Pile Integrity Test (PTI)'),
                         'Pile Integrity Test (PTI)')

    def test_the_name_is_never_written_only_cut(self):
        """The one field a model could have invented, and deliberately is
        not -- it is the field people read first."""
        description = 'Supplying, fitting and fixing mechanical couplers of various diameter'
        self.assertTrue(description.startswith(item_name_from(description).rstrip('…')))


class MapRowsTests(SimpleTestCase):

    def _mapped(self, rows):
        return map_rows(arithmetic.check_rows(rows))

    def test_item_code_becomes_the_client_boq_reference(self):
        """There is no schedule-of-rates master in the ERP; this free-text
        field is exactly where 4.07.01.03.02 belongs."""
        rows, _ = self._mapped([{
            'item_code': '4.07.01.03.02', 'description': '800mm diameter boring',
            'unit': 'm', 'quantity': '873.34', 'rate': '4728.82',
            'amount': '4129867.66',
        }])
        self.assertEqual(rows[0]['reference_to_client_BOQ'], '4.07.01.03.02')

    def test_estimated_cost_is_left_for_erp_to_derive(self):
        """Ours came from rounded inputs and would fail ERP's 0.005 check on
        lines that are perfectly fine."""
        rows, _ = self._mapped([{
            'item_code': 'x', 'description': 'd', 'unit': 'm',
            'quantity': '1210.69', 'rate': '7604.17', 'amount': '9206315.39',
        }])
        self.assertEqual(rows[0]['estimated_cost'], '')

    def test_a_lump_sum_line_is_made_importable_and_marked(self):
        """Page 3: 'Mob for Pile Integrity Test (PTI)', Lot, 38,651.35, with no
        quantity and no rate. ERP requires both, so quantity 1 at the full
        amount is the only faithful reading -- and it is flagged, not done
        quietly."""
        rows, warnings = self._mapped([{
            'item_code': '4.07.26.01', 'description': 'Mob for Pile Integrity Test (PTI)',
            'unit': 'Lot', 'quantity': None, 'rate': None, 'amount': '38651.35',
        }])
        row = rows[0]
        self.assertEqual(row['quantity'], '1')
        self.assertEqual(row['rate'], '38651.35')
        self.assertTrue(row['assumed_lump_sum'])
        self.assertTrue(any('quantity 1' in w for w in warnings))

    def test_a_dashed_line_does_not_become_zero(self):
        """Page 3, 'Construction of Steel Cofferdam': every numeric cell is a
        dash. A rate of zero would put a free cofferdam in a budget."""
        rows, _ = self._mapped([{
            'item_code': '4.05.09.02', 'description': 'Construction of Steel Cofferdam',
            'unit': 'Sqm', 'quantity': '-', 'rate': '-', 'amount': '-',
        }])
        self.assertEqual(rows[0]['quantity'], '')
        self.assertEqual(rows[0]['rate'], '')
        self.assertFalse(rows[0]['assumed_lump_sum'])

    def test_a_row_that_failed_the_check_is_kept_and_carries_its_flag(self):
        """Dropping it would be the assistant deciding which lines of somebody's
        BOQ do not exist."""
        rows, _ = self._mapped([{
            'item_code': 'x', 'description': 'Misread line', 'unit': 'm',
            'quantity': '10', 'rate': '10', 'amount': '999',
        }])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['flag'], arithmetic.AMOUNT_MISMATCH)
        self.assertIn('999', rows[0]['flag_note'])

    def test_missing_units_are_warned_about_not_invented(self):
        _rows, warnings = self._mapped([{
            'item_code': 'x', 'description': 'No unit here', 'unit': None,
            'quantity': '1', 'rate': '1', 'amount': '1',
        }])
        self.assertTrue(any('no unit' in w.lower() for w in warnings))


class ToErpRowsTests(SimpleTestCase):

    def test_review_metadata_is_stripped_before_sending(self):
        """`flag` in an audit log of what was imported would be a claim about
        the import that is not true of it."""
        mapped, _ = map_rows(arithmetic.check_rows([{
            'item_code': '4.07.05', 'description': 'RCC pile', 'unit': 'Cum',
            'quantity': '1235.87', 'rate': '17430.89', 'amount': '21542251.65',
        }]))
        sent = to_erp_rows(mapped, 'BOQH-2609-0001')

        self.assertEqual(sent[0]['boq_header_code'], 'BOQH-2609-0001')
        self.assertNotIn('flag', sent[0])
        self.assertNotIn('page', sent[0])
        self.assertTrue(set(sent[0]).issubset(set(ERP_KEYS)))
