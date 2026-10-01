"""Deciding what an uploaded file is, from the file.

People attach whatever they are working on -- a contract, a scan, a
spreadsheet, a log, a photo -- and the chat should take it. What it must not
do is take the browser's word for what it was given. ``Content-Type`` and the
file name are both written by the sender; a script renamed ``report.pdf`` with
``application/pdf`` on it passed the old check, which compared that header to a
list.

So the type is read from the bytes, and the result is one of a small set of
kinds this service knows how to handle safely:

* a PDF, an image, or a modern Office document (recognised by signature, and
  for Office by what is inside the container);
* **text** -- anything that decodes as text. Source code, HTML, JSON, logs and
  SVG all land here and are stored as ``text/plain``: read as text by the
  model, shown as text by the app, and never served as something a browser
  would run.

Office 97-2003 files (.doc, .xls, .ppt) are taken too, read by
:mod:`conversations.legacy_office` without running anything in them.

Everything else is refused: programs, scripts with an interpreter line,
archives, Office files of either generation that carry macros, and binary
formats nobody has taught this service to read.

Nothing uploaded is ever executed, opened by a shell, or unpacked to disk.
The container checks below exist because *reading* a hostile file is also
work: a few kilobytes of zip can ask for gigabytes of memory.
"""
import os
import zipfile

#: The kinds an upload can turn out to be. Also what
#: ``settings.ALLOWED_UPLOAD_TYPES`` is checked against.
PDF = 'application/pdf'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
PPTX = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
TEXT = 'text/plain'
CSV = 'text/csv'
MARKDOWN = 'text/markdown'

_IMAGES = (
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
    (b'\xff\xd8\xff', 'image/jpeg'),
    (b'GIF87a', 'image/gif'),
    (b'GIF89a', 'image/gif'),
)

#: Things that run. Refused by signature whatever they are called.
_PROGRAMS = (
    b'MZ',                    # Windows executables and DLLs
    b'\x7fELF',               # Linux executables
    b'\xca\xfe\xba\xbe',      # Mach-O (fat), Java class
    b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xfe\xed\xfa\xce', b'\xce\xfa\xed\xfe',
    b'#!',                    # a script with an interpreter line
)

#: Compressed containers that are not documents.
_ARCHIVES = (b'Rar!', b'7z\xbc\xaf\x27\x1c', b'\x1f\x8b', b'BZh', b'\xfd7zXZ\x00')

#: Office 97-2003 (.doc/.xls/.ppt) and anything else in an OLE container.
_OLE = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'

#: An Office container is identified by the part that makes it one.
_OFFICE_PARTS = (
    ('word/document.xml', DOCX),
    ('xl/workbook.xml', XLSX),
    ('ppt/presentation.xml', PPTX),
)

#: What an Office file may unpack to in total, and how hard it may be
#: compressed. A real 10 MB workbook is nowhere near either; a zip bomb is
#: far past both.
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
MAX_CONTAINER_PARTS = 5000

_TEXT_BY_EXTENSION = {'.csv': CSV, '.tsv': CSV, '.md': MARKDOWN, '.markdown': MARKDOWN}

#: How much of a file is looked at to decide it is text.
_SNIFF_BYTES = 64 * 1024


class Rejected(Exception):
    """This file will not be stored. ``message`` is for the person who sent it."""

    def __init__(self, message):
        self.message = message
        super().__init__(message)


def safe_name(name):
    """The browser's file name, reduced to something safe to show and send back.

    Display only -- it never chooses where the file is stored. Path parts are
    dropped and control characters removed, so the name cannot break out of a
    header or render as something other than a name.
    """
    name = os.path.basename(str(name or '').replace('\\', '/'))
    name = ''.join(ch for ch in name if ch.isprintable()).strip()
    return (name or 'file')[:255]


def identify(upload):
    """The real content type of ``upload``, or raise :class:`Rejected`.

    ``upload`` is a Django ``UploadedFile``; it is left rewound.
    """
    upload.seek(0)
    head = upload.read(_SNIFF_BYTES)
    upload.seek(0)

    if not head:
        raise Rejected('That file is empty.')

    if head.startswith(b'%PDF-'):
        return PDF
    for signature, content_type in _IMAGES:
        if head.startswith(signature):
            return content_type
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'image/webp'

    if any(head.startswith(signature) for signature in _PROGRAMS):
        raise Rejected('Programs and scripts cannot be attached.')
    if head.startswith(_OLE):
        return _legacy_office(upload)
    if any(head.startswith(signature) for signature in _ARCHIVES):
        raise Rejected('Archives cannot be attached. Attach the files inside it instead.')
    if head.startswith(b'PK\x03\x04') or head.startswith(b'PK\x05\x06'):
        return _office(upload)

    return _text(upload, head)


def _office(upload):
    """Which Office document this zip container is, if it is one."""
    try:
        with zipfile.ZipFile(upload) as container:
            parts = container.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise Rejected('That file is damaged and could not be opened.')
    finally:
        upload.seek(0)

    names = {part.filename for part in parts}
    content_type = next((kind for part, kind in _OFFICE_PARTS if part in names), None)
    if content_type is None:
        raise Rejected('Archives cannot be attached. Attach the files inside it instead.')

    # Macros. A .docx or .xlsx never has this part; a renamed .docm does.
    if any(name.lower().endswith('vbaproject.bin') for name in names):
        raise Rejected(
            'Office files with macros cannot be attached. Save a copy without '
            'macros and attach that.'
        )

    if len(parts) > MAX_CONTAINER_PARTS:
        raise Rejected('That file is too complex to read safely.')
    unpacked = sum(part.file_size for part in parts)
    packed = sum(part.compress_size for part in parts) or 1
    if unpacked > MAX_UNPACKED_BYTES or unpacked / packed > MAX_COMPRESSION_RATIO:
        raise Rejected('That file is too large to read safely once unpacked.')

    return content_type


def _legacy_office(upload):
    """Which Office 97-2003 document this OLE container is, if it is one.

    The same container format holds installers (.msi), saved e-mails (.msg)
    and a good deal else; only the three document types are taken.
    """
    from . import legacy_office

    try:
        content_type = legacy_office.kind(upload)
    except legacy_office.HasMacros:
        raise Rejected(
            'Office files with macros cannot be attached. Save a copy without '
            'macros and attach that.'
        )
    except Exception:
        raise Rejected('That file is damaged and could not be opened.')
    finally:
        upload.seek(0)

    if content_type is None:
        raise Rejected('That kind of file is not supported.')
    return content_type


def _text(upload, head):
    """``text/*`` for a file that is text, by reading it rather than believing it."""
    if head.startswith((b'\xff\xfe', b'\xfe\xff')):
        encoding = 'utf-16'
    else:
        encoding = 'utf-8'
        # A NUL byte is the plainest sign of a binary file.
        if b'\x00' in head:
            raise Rejected('That kind of file is not supported.')

    try:
        # The sniffed window can end mid-character; a full read cannot.
        sample = head if len(head) < _SNIFF_BYTES else head[:-4]
        text = sample.decode(encoding)
    except UnicodeDecodeError:
        raise Rejected('That kind of file is not supported.')

    # Control characters other than whitespace do not occur in text people
    # write. A handful are tolerated (a stray form feed); a file full of them
    # is binary that happened to decode.
    odd = sum(1 for ch in text if ord(ch) < 32 and ch not in '\t\n\r\f\x1b')
    if odd > max(8, len(text) // 200):
        raise Rejected('That kind of file is not supported.')

    extension = os.path.splitext(getattr(upload, 'name', '') or '')[1].lower()
    return _TEXT_BY_EXTENSION.get(extension, TEXT)
