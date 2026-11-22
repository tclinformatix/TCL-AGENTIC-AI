"""``local_copy`` must hand path-only readers a real file on any backend.

Production keeps attachments in R2, where ``FieldFile.path`` raises
``NotImplementedError``. ``BucketFieldFile`` below behaves the same way (over
``InMemoryStorage``), so it stands in for the bucket here.
"""
import os
import tempfile
from types import SimpleNamespace

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, InMemoryStorage
from django.db.models import FileField
from django.db.models.fields.files import FieldFile
from django.test import SimpleTestCase

from conversations.storage_utils import local_copy, suffix_for


class BucketFieldFile(FieldFile):
    """A stored file with no local path, as on S3/R2 (``S3Storage.path`` raises)."""

    @property
    def path(self):
        raise NotImplementedError("This backend doesn't support absolute paths.")


def _stored(storage, name, data):
    saved = storage.save(name, ContentFile(data))
    file_class = FieldFile if isinstance(storage, FileSystemStorage) else BucketFieldFile
    return file_class(instance=None, field=FileField(storage=storage), name=saved)


class LocalCopyTests(SimpleTestCase):
    def test_object_storage_gets_a_temporary_copy_with_the_suffix(self):
        field_file = _stored(InMemoryStorage(), 'attachments/1/2/abc', b'pdf bytes')

        with local_copy(field_file, suffix='.pdf') as path:
            self.assertTrue(path.endswith('.pdf'))
            with open(path, 'rb') as handle:
                self.assertEqual(handle.read(), b'pdf bytes')

        self.assertFalse(os.path.exists(path), 'temporary copy must be removed')

    def test_filesystem_file_with_matching_suffix_is_used_in_place(self):
        with tempfile.TemporaryDirectory() as root:
            field_file = _stored(FileSystemStorage(location=root), 'book.xlsx', b'x')
            with local_copy(field_file, suffix='.xlsx') as path:
                self.assertEqual(path, field_file.path)
            self.assertTrue(os.path.exists(field_file.path), 'stored file must survive')

    def test_filesystem_file_without_the_suffix_is_copied(self):
        # Stored attachment names have no extension, and openpyxl refuses a
        # path that does not end in .xlsx.
        with tempfile.TemporaryDirectory() as root:
            field_file = _stored(FileSystemStorage(location=root), 'attachments/abc', b'x')
            with local_copy(field_file, suffix='.xlsx') as path:
                self.assertNotEqual(path, field_file.path)
                self.assertTrue(path.endswith('.xlsx'))
            self.assertFalse(os.path.exists(path))
            self.assertTrue(os.path.exists(field_file.path))

    def test_missing_object_raises_file_not_found(self):
        field_file = BucketFieldFile(
            instance=None, field=FileField(storage=InMemoryStorage()), name='gone',
        )
        with self.assertRaises(FileNotFoundError):
            with local_copy(field_file, suffix='.pdf'):
                pass

    def test_suffix_comes_from_the_original_name(self):
        self.assertEqual(suffix_for(SimpleNamespace(original_name='BOQ Final.XLSX')), '.xlsx')
        self.assertEqual(suffix_for(SimpleNamespace(original_name='')), '')
