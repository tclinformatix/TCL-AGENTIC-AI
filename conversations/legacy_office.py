"""Reading Office 97-2003 files: ``.doc``, ``.xls``, ``.ppt``.

These are still what a great many letters, price lists and tender documents
arrive as, so they are read -- but only read. Each is an OLE container of
named streams, and the text is taken out of the relevant stream by walking
the format's own records. Nothing in the file is run, no converter is
launched, and no office suite is installed for it: handing a hostile document
to a full application is a much larger thing to trust than these few loops.

Macros are refused at upload (:func:`kind`), for the same reason they are for
the newer formats. A file with a macro project is not opened further.

Every reader is bounded by ``limit`` characters and never trusts a length
written in the file further than the bytes actually there.
"""
import struct

import olefile

DOC = 'application/msword'
XLS = 'application/vnd.ms-excel'
PPT = 'application/vnd.ms-powerpoint'

#: The stream that makes an OLE container one of these.
_MARKERS = (
    ('worddocument', DOC),
    ('workbook', XLS),
    ('book', XLS),
    ('powerpoint document', PPT),
)

#: Storage and stream names a VBA project lives under.
_MACRO_PARTS = frozenset({'macros', 'vba', '_vba_project', '_vba_project_cur'})


class HasMacros(Exception):
    """The file carries a macro project."""


def kind(handle):
    """Which legacy Office type this OLE container is, or ``None``.

    Raises :class:`HasMacros` for one with a VBA project, and ``OSError`` for
    a container that cannot be opened.
    """
    with olefile.OleFileIO(handle) as container:
        entries = [[part.lower() for part in entry] for entry in container.listdir()]

    names = {part for entry in entries for part in entry}
    if names & _MACRO_PARTS:
        raise HasMacros()

    top = {entry[0] for entry in entries if len(entry) == 1}
    return next((content_type for marker, content_type in _MARKERS if marker in top), None)


def _clean(text):
    """Drop the control characters these formats use as markup."""
    text = text.replace('\r', '\n').replace('\x0b', '\n').replace('\x07', '\t')
    return ''.join(ch for ch in text if ch in '\n\t' or ord(ch) >= 32)


# -- .doc --------------------------------------------------------------------

def doc_text(handle, limit):
    """The text of a Word 97-2003 document.

    A ``.doc`` keeps its text in pieces, listed in a table (the CLX) held in a
    second stream; each piece is either 8-bit or UTF-16. The pieces are read
    in order and that is the document.
    """
    with olefile.OleFileIO(handle) as container:
        with container.openstream('WordDocument') as stream:
            main = stream.read()
        if len(main) < 0x01AA:
            return ''

        flags = struct.unpack_from('<H', main, 0x0A)[0]
        if flags & 0x0100:
            # Encrypted: there is no text to read without the password.
            return ''
        table_name = '1Table' if flags & 0x0200 else '0Table'
        if not container.exists(table_name):
            return ''
        with container.openstream(table_name) as stream:
            table = stream.read()

    clx_at, clx_size = struct.unpack_from('<II', main, 0x01A2)
    clx = table[clx_at:clx_at + clx_size]

    # Skip any property modifiers (type 1) to reach the piece table (type 2).
    at = 0
    while at < len(clx) and clx[at] == 0x01:
        if at + 3 > len(clx):
            return ''
        at += 3 + struct.unpack_from('<H', clx, at + 1)[0]
    if at + 5 > len(clx) or clx[at] != 0x02:
        return ''
    size = struct.unpack_from('<I', clx, at + 1)[0]
    pieces = clx[at + 5:at + 5 + size]

    count = (len(pieces) - 4) // 12
    if count <= 0:
        return ''
    positions = struct.unpack_from(f'<{count + 1}I', pieces, 0)

    parts, used = [], 0
    for index in range(count):
        if used >= limit:
            break
        length = positions[index + 1] - positions[index]
        if length <= 0:
            continue
        length = min(length, limit - used)
        where = struct.unpack_from('<I', pieces, (count + 1) * 4 + index * 8 + 2)[0]
        if where & 0x40000000:
            start = (where & 0x3FFFFFFF) // 2
            text = main[start:start + length].decode('cp1252', 'replace')
        else:
            text = main[where:where + length * 2].decode('utf-16-le', 'replace')
        parts.append(text)
        used += len(text)

    return _clean(''.join(parts))[:limit]


# -- .ppt --------------------------------------------------------------------

_TEXT_CHARS = 0x0FA0     # UTF-16 text
_TEXT_BYTES = 0x0FA8     # 8-bit text


def ppt_text(handle, limit):
    """The text on the slides of a PowerPoint 97-2003 presentation.

    The stream is a tree of records, each with an eight-byte header. A
    container's contents follow its header directly, so walking the stream
    header by header visits every record; only the two text atoms are read.
    """
    with olefile.OleFileIO(handle) as container:
        with container.openstream('PowerPoint Document') as stream:
            data = stream.read()

    parts, used, at = [], 0, 0
    while at + 8 <= len(data) and used < limit:
        version, record_type, length = struct.unpack_from('<HHI', data, at)
        at += 8
        if version & 0x000F == 0x000F:
            continue                      # a container: its children are next
        if record_type in (_TEXT_CHARS, _TEXT_BYTES):
            raw = data[at:at + length]
            text = raw.decode('utf-16-le' if record_type == _TEXT_CHARS else 'latin-1',
                              'replace')
            text = _clean(text).strip()
            if text:
                parts.append(text)
                used += len(text)
        at += length

    return '\n'.join(parts)[:limit]


# -- .xls --------------------------------------------------------------------

def xls_text(handle, limit):
    """The cells of an Excel 97-2003 workbook, a sheet at a time.

    Values only: ``xlrd`` reads what is stored and evaluates no formula.
    """
    import xlrd

    workbook = xlrd.open_workbook(file_contents=handle.read(), on_demand=True)
    parts, used = [], 0
    try:
        for name in workbook.sheet_names():
            if used >= limit:
                break
            sheet = workbook.sheet_by_name(name)
            parts.append(f'--- {name} ---')
            for row in range(sheet.nrows):
                if used >= limit:
                    break
                line = '\t'.join(_cell(workbook, cell) for cell in sheet.row(row))
                parts.append(line)
                used += len(line)
            workbook.unload_sheet(name)
    finally:
        workbook.release_resources()
    return '\n'.join(parts)


def _cell(workbook, cell):
    import xlrd

    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            moment = xlrd.xldate_as_datetime(cell.value, workbook.datemode)
        except Exception:
            return str(cell.value)
        return moment.date().isoformat() if not moment.time() else moment.isoformat(sep=' ')
    if cell.ctype == xlrd.XL_CELL_NUMBER and float(cell.value).is_integer():
        # 120.0 is how a spreadsheet stores 120.
        return str(int(cell.value))
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return ''
    return str(cell.value)
