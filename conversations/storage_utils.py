"""Local file paths for stored attachments, on any storage backend.

Most readers here take a file object, but a few tools only take a path:
poppler's ``pdftoppm`` and ``openpyxl.load_workbook`` (which also insists the
path ends in ``.xlsx``/``.xlsm``). In production the files live in a private
R2 bucket, where ``FieldFile.path`` raises ``NotImplementedError``, so those
callers get a temporary local copy instead.
"""
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


def suffix_for(attachment):
    """The extension of the name the file was uploaded with, e.g. ``'.xlsx'``.

    Stored names carry no extension (see ``attachment_upload_path``), so the
    original name is the only place it is kept.
    """
    return Path(attachment.original_name or '').suffix.lower()


@contextmanager
def local_copy(field_file, suffix=''):
    """Yield a local path to ``field_file``'s contents; clean up afterwards.

    On the filesystem backend the stored file is used as is when its name
    already ends with ``suffix``. Otherwise -- object storage, or a stored name
    without the extension a reader needs -- the bytes are copied to a temporary
    file named with ``suffix`` and removed when the block exits.
    """
    try:
        path = field_file.path
    except NotImplementedError:
        path = None

    if path and os.path.exists(path) and path.lower().endswith(suffix.lower()):
        yield path
        return

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        with field_file.open('rb') as source:
            shutil.copyfileobj(source, tmp)
        tmp_path = tmp.name
    try:
        yield tmp_path
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
