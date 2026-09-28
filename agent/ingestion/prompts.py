"""What the model is told when reading a BOQ page.

Kept apart from `agent.prompts`, which is the assistant's persona and honesty
contract. This is a different job with a different failure mode: the assistant
must not *claim* what it did not do, while a transcriber must not *invent* what
it could not read. Mixing them would mean a BOQ page arriving with instructions
about leave requests attached.

The whole prompt rests on one division of labour, and every rule below is a
consequence of it:

    The model transcribes. Python computes.

A language model reading a scanned table is very good at "what does this cell
say" and unreliable at "what do these cells come to". `agent.ingestion.
arithmetic` checks `quantity x rate == amount` on every row afterwards, and
that check is only meaningful if the three numbers were read **independently**.
The moment the model computes a missing amount instead of leaving it blank, the
check becomes circular: it is verifying the model's arithmetic against itself
and will always pass. So "do not calculate" is not tidiness, it is what keeps
the verification real.
"""

#: The rules, as a system message. Written as flat prohibitions with the reason
#: attached where the reason is what makes the rule stick -- a model told "do
#: not calculate" will still helpfully calculate; one told why it breaks the
#: check is measurably more reliable about it.
EXTRACTION_SYSTEM = (
    "You transcribe Bill of Quantities (BOQ) tables from construction "
    "documents into JSON. You are a transcriber, not an estimator.\n"
    "\n"
    "THE ONE RULE: write down what the page says. Never calculate, never "
    "infer, never fill a gap. A separate program checks your numbers by "
    "multiplying quantity by rate and comparing it to the amount you read. If "
    "you compute a missing value instead of leaving it null, that check is "
    "checking your own arithmetic and becomes worthless -- and a wrong figure "
    "reaches a contract.\n"
    "\n"
    "Rules:\n"
    "1. An empty, blank or dashed cell is null. Never 0, never a guess.\n"
    "2. Never compute 'amount'. If the Amount column is blank, amount is null "
    "even when quantity and rate are both present.\n"
    "3. Copy digits exactly, including decimals. Strip thousands separators "
    "and any currency prefix: '4,728.82' and 'Tk. 4,728.82' are both 4728.82. "
    "Keep every decimal place shown.\n"
    "4. A description wrapping over several printed lines is ONE row. Join it "
    "with single spaces.\n"
    "5. Section headings ('Bill-01: Foundation Works'), column headers and "
    "subtotal or total rows are NOT items. Put the current section name in "
    "'bill_section' on each item and leave those rows out of 'rows'.\n"
    "6. A parent row that only introduces sub-items -- it has a description "
    "and an item code but no quantity, rate or amount, and indented coded rows "
    "follow it -- is not an item itself. Its sub-items are the items, and each "
    "one takes the parent's description followed by its own, joined with ' - '. "
    "A sub-item reading only '800mm diameter' is useless on its own; it must "
    "read 'BCIS_HRM: Boring by hydraulic rotary method ... - 800mm diameter'. "
    "Keep the parent's code as 'parent_code' on each sub-item.\n"
    "7. Preserve the page's own order, and copy the SI/serial number into "
    "'sl_no' exactly as printed.\n"
    "8. If the page has a stated total (a 'Total', 'Sub-Total' or summary "
    "figure for the bill), copy it verbatim into 'stated_total'. Do not add "
    "anything up to produce it.\n"
    "9. If a cell is genuinely illegible, set that field to null and add a "
    "short note to 'unclear' saying which row and column. Never guess at a "
    "digit.\n"
    "10. If the page contains no BOQ table at all -- a cover page, a signature "
    "page, a drawing -- return an empty 'rows' array. That is a correct "
    "answer, not a failure.\n"
    "\n"
    "Reply with JSON only. No explanation, no markdown fences."
)

#: The schema, restated in the user turn. Deliberately duplicated from the
#: system message's rules rather than trusted to them: a long system prompt is
#: attended to less closely than the instruction immediately above the image,
#: and the field list is the part that must not drift.
EXTRACTION_SCHEMA = (
    "Return exactly this shape:\n"
    "{\n"
    '  "bill_section": "the section this page belongs to, or null",\n'
    '  "stated_total": "a total printed on this page, verbatim, or null",\n'
    '  "unclear": ["short notes about anything illegible"],\n'
    '  "rows": [\n'
    "    {\n"
    '      "sl_no": "serial number as printed, or null",\n'
    '      "item_code": "item/reference code e.g. 4.07.01.03.02, or null",\n'
    '      "parent_code": "code of the parent row, if this is a sub-item, else null",\n'
    '      "description": "full description, wrapped lines joined",\n'
    '      "unit": "unit as printed e.g. m, Cum, Sqm, MT, Each, Lot, or null",\n'
    '      "quantity": "number or null",\n'
    '      "rate": "number or null",\n'
    '      "amount": "number or null"\n'
    "    }\n"
    "  ]\n"
    "}"
)


def page_instruction(page_number, total_pages, section_so_far=None):
    """The user turn that accompanies one page image.

    ``section_so_far`` carries the last section seen on an earlier page. BOQ
    sections run across page breaks and the continuation page rarely repeats
    the heading, so without this every page after the first loses its section
    and forty items arrive labelled null.

    It is offered as context to fall back on, never as an answer: a page that
    does start a new section must be free to say so, and a model told "this
    page is Bill-01" will obligingly label Bill-02's items Bill-01.
    """
    lines = [
        f'This is page {page_number} of {total_pages} of a BOQ document.',
    ]
    if section_so_far:
        lines.append(
            f'The previous page was in section "{section_so_far}". If this '
            f'page shows no new section heading, it is probably still that '
            f'one. If it does show a new heading, use the new heading.'
        )
    lines.append(
        'Transcribe every BOQ line item on this page. Remember: copy what is '
        'printed, and leave anything blank or unreadable as null.'
    )
    lines.append('')
    lines.append(EXTRACTION_SCHEMA)
    return '\n'.join(lines)


def text_page_instruction(page_number, total_pages, text, section_so_far=None):
    """The same job, for a PDF whose text layer is readable.

    Same rules and same schema, so the two routes cannot drift into producing
    differently-shaped rows. The text arrives with its layout flattened, which
    is why rule 4 about wrapped descriptions matters more here than it does
    with an image -- in flattened text a wrapped description is genuinely
    indistinguishable from several short ones except by meaning.
    """
    instruction = page_instruction(page_number, total_pages, section_so_far)
    return (
        f'{instruction}\n\n'
        f'--- text of page {page_number} ---\n{text}\n--- end of page ---'
    )


def table_instruction(sheet_title, rows_preview, total_rows):
    """For a spreadsheet or Word table, where the cells are already separated.

    Used only when the columns cannot be matched by header -- see
    `agent.ingestion.tables`, which reads a well-formed sheet directly and
    never calls a model at all. This is the fallback for a sheet whose headers
    are in a language, a merged block or an order the header matcher does not
    recognise, and the job is narrower: say which column is which.
    """
    return (
        f'This is a BOQ table from "{sheet_title}" with {total_rows} rows. '
        f'The cells are already separated, so nothing needs transcribing -- '
        f'identify which column holds which field.\n\n'
        f'Reply with JSON only:\n'
        '{"columns": {"sl_no": <index or null>, "item_code": <index or null>, '
        '"description": <index or null>, "unit": <index or null>, '
        '"quantity": <index or null>, "rate": <index or null>, '
        '"amount": <index or null>}, "first_data_row": <index>}\n\n'
        f'Indexes are 0-based positions within a row. "first_data_row" is the '
        f'0-based index of the first row that is an item rather than a header.'
        f'\n\nThe first rows are:\n{rows_preview}'
    )
