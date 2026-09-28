"""Getting something out of the file, before any model sees it.

Four formats, and the right treatment for each is different enough that
guessing wrong wastes a paid vision call or silently loses half the document.

**Spreadsheets are already the answer.** A BOQ in Excel is a real table with
real cells. There is nothing for a model to interpret, so it never sees one --
this module reads it directly and the pipeline skips extraction entirely. That
is free, exact, and the outcome to steer users towards.

**Word documents are tables too, and the existing reader misses them.**
`conversations.tasks._extract_docx` iterates `document.paragraphs`, and a table
cell is not a paragraph of the document body -- it is a paragraph inside a cell
inside a row inside a table. So a BOQ in Word currently extracts as its title
and nothing else, reports `DONE`, and hands the assistant an empty string. That
is fixed here rather than there, because a BOQ wants the cells kept apart and
the chat attachment path wants flowing text.

**A PDF is one of two entirely different documents** wearing the same
extension, and which one decides whether reading it is free or costs money per
page. `pypdf` gets the text out of a generated PDF exactly. It gets *nothing*
out of a scan -- not an error, an empty string -- which is why a scanned BOQ
currently reaches the assistant as "the user attached a file" with no contents.
So every page is measured, and only the pages that come back empty are
rasterised for the vision model.

Per-page throughout, because that is the unit everything downstream works in:
what gets sent to the model, what `pages_done` counts, and what a restart
resumes from.
"""
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings

logger = logging.getLogger('nexora_ai.agent')

PDF = 'application/pdf'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
XLSX_TYPES = (
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.ms-excel',
)


class UnreadableDocument(Exception):
    """The file cannot be read at all. Carries something to tell the user."""


def _scanned_page_chars():
    return int(getattr(settings, 'NEXORA_AI_SCANNED_PAGE_CHARS', 200))


def _max_pages():
    return int(getattr(settings, 'NEXORA_AI_MAX_INGEST_PAGES', 60))


# ---------------------------------------------------------------------------
# Spreadsheets — read directly, never sent to a model
# ---------------------------------------------------------------------------

def read_xlsx(path):
    """Every sheet as a list of row-lists, with merged cells filled in.

    `data_only=True` gets the cached *value* of a formula rather than the
    formula text -- a BOQ's Amount column is almost always `=G5*H5`, and
    `"=G5*H5"` is not a number anybody can import.

    Merged cells matter more than they look. A BOQ merges the item-code column
    down across a multi-line description, and openpyxl reports the value on the
    top-left cell and `None` on the rest. Left alone, every continuation row
    loses its code and arrives looking like a separate unnamed item.
    """
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise UnreadableDocument(f'Spreadsheet reader not installed: {exc}')

    # Not read_only: merged-cell ranges are unavailable in read-only mode, and
    # they are the thing this function exists to handle.
    workbook = load_workbook(path, data_only=True)
    sheets = []

    for sheet in workbook.worksheets:
        filled = {}
        for merged in sheet.merged_cells.ranges:
            top_left = sheet.cell(row=merged.min_row, column=merged.min_col).value
            if top_left is None:
                continue
            for row in range(merged.min_row, merged.max_row + 1):
                for column in range(merged.min_col, merged.max_col + 1):
                    filled[(row, column)] = top_left

        rows = []
        for row in sheet.iter_rows():
            values = []
            for cell in row:
                value = filled.get((cell.row, cell.column), cell.value)
                values.append('' if value is None else str(value).strip())
            if any(values):
                rows.append(values)

        if rows:
            sheets.append({'title': sheet.title, 'rows': rows})

    workbook.close()
    if not sheets:
        raise UnreadableDocument('That spreadsheet has no data in it.')
    return sheets


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------

def read_docx_tables(path):
    """Every table in the document, as lists of row-lists.

    Cells are kept apart rather than joined, because the column a value sits in
    is what tells a quantity from a rate. Joining them into a line -- which is
    what the chat attachment reader does -- throws that away and leaves a model
    to guess which of four numbers is the rate.
    """
    try:
        from docx import Document
    except ImportError as exc:
        raise UnreadableDocument(f'Word reader not installed: {exc}')

    document = Document(str(path))
    tables = []
    for table in document.tables:
        rows = []
        for row in table.rows:
            values = [cell.text.strip() for cell in row.cells]
            if any(values):
                rows.append(values)
        if rows:
            tables.append({'title': f'Table {len(tables) + 1}', 'rows': rows})

    if not tables:
        raise UnreadableDocument(
            'That Word document has no tables in it, so there is no BOQ to read.'
        )
    return tables


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def read_pdf_pages(path):
    """``(pages, scanned)`` -- per-page text, and whether this is a scan.

    A page is taken to be scanned when its text layer is shorter than
    `NEXORA_AI_SCANNED_PAGE_CHARS`. The threshold sits above the stray page
    number a scanner sometimes leaves behind and well below any real page of
    BOQ text.

    Mixed documents are common -- a scanned BOQ with a generated cover sheet --
    so this returns what every page held and lets the caller rasterise only the
    empty ones.
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise UnreadableDocument(f'PDF reader not installed: {exc}')

    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise UnreadableDocument(f'That PDF could not be opened. ({exc})')

    pages = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ''
        except Exception:
            logger.warning('pypdf failed on page %s of %s', index, path, exc_info=True)
            text = ''
        pages.append({'page': index, 'text': text.strip()})

    if not pages:
        raise UnreadableDocument('That PDF has no pages.')

    threshold = _scanned_page_chars()
    thin = sum(1 for page in pages if len(page['text']) < threshold)
    # A whole document, not a page-by-page verdict: a BOQ whose text layer is
    # this patchy is a scan with OCR noise, and reading half of it from text
    # and half from images would produce two different transcription styles in
    # one table.
    scanned = thin > len(pages) / 2
    return pages, scanned


def rasterise(path, first=1, last=None, dpi=None):
    """PDF pages as PNG bytes, via poppler's ``pdftoppm``.

    Poppler is already on the box, so this needs no new dependency -- which is
    the whole reason the vision route was chosen over installing an OCR stack.

    Bounded by `NEXORA_AI_MAX_INGEST_PAGES` at the caller, not here: this
    function renders what it is asked for, and the spend decision belongs where
    the page count can be shown to a person first.
    """
    binary = shutil.which('pdftoppm')
    if not binary:
        raise UnreadableDocument(
            'This server cannot turn PDF pages into images (pdftoppm is not '
            'installed), so a scanned PDF cannot be read.'
        )

    dpi = int(dpi or getattr(settings, 'NEXORA_AI_INGEST_DPI', 200))
    images = []

    with tempfile.TemporaryDirectory() as workspace:
        stem = Path(workspace) / 'page'
        command = [
            binary, '-png', '-r', str(dpi),
            '-f', str(first), '-l', str(last or first),
            str(path), str(stem),
        ]
        try:
            subprocess.run(
                command, check=True, capture_output=True,
                # A hung renderer must not hold a worker forever. Generous
                # because 200dpi on a dense A3 scan is genuinely slow.
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            raise UnreadableDocument('Rendering that PDF page timed out.')
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b'').decode('utf-8', 'replace')[:300]
            raise UnreadableDocument(f'That PDF page could not be rendered. {detail}')

        for rendered in sorted(Path(workspace).glob('page*.png')):
            images.append(rendered.read_bytes())

    if not images:
        raise UnreadableDocument('That PDF page produced no image.')
    return images


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def classify(content_type, filename=''):
    """Which of the four this is, from the declared type then the extension.

    The extension is a fallback rather than the authority: browsers send
    `application/octet-stream` for a `.xlsx` often enough that trusting the
    content type alone rejects real spreadsheets.
    """
    content_type = (content_type or '').lower()
    suffix = Path(filename or '').suffix.lower()

    if content_type == PDF or suffix == '.pdf':
        return 'pdf'
    if content_type == DOCX or suffix == '.docx':
        return 'docx'
    if content_type in XLSX_TYPES or suffix in ('.xlsx', '.xlsm'):
        return 'xlsx'
    return 'unsupported'


def unsupported_message(filename):
    """Why this file cannot be read, in words a person can act on.

    Names the formats that work, because "unsupported file type" leaves
    somebody to guess -- and the useful answer is almost always "send me the
    Excel one", which is both free to read and exact.
    """
    suffix = Path(filename or '').suffix.lower() or 'that file'
    if suffix in ('.doc', '.xls'):
        return (
            f'{suffix} is the old Office format, which cannot be read here. '
            f'Open it and save as .docx or .xlsx, and it will work.'
        )
    return (
        f'A BOQ can be read from a PDF, a Word .docx or an Excel .xlsx file. '
        f'{suffix} is not one of those. If you have the BOQ as a spreadsheet, '
        f'that is the best one to send — it reads exactly and costs nothing.'
    )
