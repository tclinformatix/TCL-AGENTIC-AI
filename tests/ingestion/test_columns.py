"""Reading a BOQ out of a spreadsheet, without a model.

A BOQ in Excel needs no transcription: the cells are already separate and
exact. Sending it to a model would cost money to make an exact answer
approximate, so the only problem left is which column is which -- and that is
header matching.

The header rows here are the ones real BOQ sheets use, including the two that
break a naive matcher: a table that does not start at row 0, and a *Unit Rate*
column that a substring match hands to the UoM field.
"""
from django.test import SimpleTestCase

from agent.ingestion.columns import find_header_row, rows_from_table

# A real sheet opens with a project name and a bill title before the table.
REAL_SHEET = [
    ['Project Name: Construction of PC Girder Bridge (LB-02)', '', '', '', '', '', ''],
    ['', '', '', '', '', '', ''],
    ['Bill-01 : Foundation Works', '', '', '', '', '', ''],
    ['SI No.', 'Item Code', 'Description of Item', 'Unit', 'Quantity', 'Rate', 'Amount in (Tk.)'],
    ['2', '4.07.01.03.02', '800mm diameter', 'm', '873.34', '4728.82', '4129867.66'],
    ['', '', '', '', '', '', ''],
    ['3', '4.07.05', 'RCC pile concrete', 'Cum', '1235.87', '17430.89', '21542251.65'],
    ['', '', 'Total (Foundation)=', '', '', '', '69354375.28'],
]


class HeaderDetectionTests(SimpleTestCase):

    def test_finds_a_header_that_is_not_the_first_row(self):
        index, columns = find_header_row(REAL_SHEET)
        self.assertEqual(index, 3)
        self.assertEqual(columns['description'], 2)
        self.assertEqual(columns['quantity'], 4)
        self.assertEqual(columns['rate'], 5)
        self.assertEqual(columns['amount'], 6)

    def test_unit_rate_is_a_rate_not_a_unit(self):
        """A substring match gives 'Unit Rate' to the UoM column and puts a
        rate where a unit symbol belongs -- which ERP then rejects on every
        row of the file."""
        _index, columns = find_header_row([
            ['Description', 'Unit', 'Qty', 'Unit Rate', 'Amount'],
            ['Excavation', 'Cum', '10', '100', '1000'],
        ])
        self.assertEqual(columns['unit'], 1)
        self.assertEqual(columns['rate'], 3)

    def test_a_table_with_no_description_column_is_not_a_boq(self):
        index, _columns = find_header_row([
            ['Date', 'Reference', 'Debit', 'Credit'],
            ['2026-01-01', 'JV-1', '100', '0'],
        ])
        self.assertIsNone(index)


class RowsFromTableTests(SimpleTestCase):

    def test_reads_the_items_and_drops_everything_else(self):
        """Blank spacers and the subtotal row are not items."""
        rows, warning = rows_from_table(REAL_SHEET, 'Bill-01')
        self.assertEqual(warning, '')
        self.assertEqual(len(rows), 3)  # 2 items + the "Total" text row
        codes = [row['item_code'] for row in rows]
        self.assertIn('4.07.01.03.02', codes)
        self.assertIn('4.07.05', codes)

    def test_figures_are_carried_as_written(self):
        """Not parsed here. The arithmetic gate needs the *printed* decimal
        places to derive its tolerance, and parsing early throws them away."""
        rows, _ = rows_from_table(REAL_SHEET, 'Bill-01')
        first = next(r for r in rows if r['item_code'] == '4.07.01.03.02')
        self.assertEqual(first['quantity'], '873.34')
        self.assertEqual(first['rate'], '4728.82')

    def test_an_unreadable_table_says_so_rather_than_returning_nothing(self):
        rows, warning = rows_from_table(
            [['a', 'b'], ['1', '2']], 'Sheet1',
        )
        self.assertEqual(rows, [])
        self.assertIn('Could not tell which column', warning)

    def test_a_missing_rate_column_is_warned_about(self):
        """An unpriced BOQ is normal; silently blanking the rates is not."""
        _rows, warning = rows_from_table([
            ['Item Code', 'Description', 'Unit', 'Quantity'],
            ['4.07.05', 'RCC pile', 'Cum', '1235.87'],
        ], 'Unpriced')
        self.assertIn('rate', warning)
