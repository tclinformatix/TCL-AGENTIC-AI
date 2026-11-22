#!/usr/bin/env python
"""
One-off: copy this service's media files from MEDIA_ROOT to its Cloudflare R2
bucket, then check that every file the database points at exists in the bucket.

Each object key is the file's path relative to MEDIA_ROOT, which is exactly the
value stored in the FileField column, so no database rows change.

Run on the production server from the repo root, with the venv active and the
production .env in place (PROD_R2_* variables set; PROD_USE_R2 may still be
False -- this script talks to R2 directly):

    python migrate_media_to_r2.py --dry-run    # what would be uploaded
    python migrate_media_to_r2.py              # upload, then verify
    python migrate_media_to_r2.py --verify     # verify only

Safe to re-run: objects already in the bucket with the same size are skipped.
Local files are never deleted. Exit code is 0 only when nothing failed and
nothing referenced by the database is missing from the bucket.
"""
import argparse
import mimetypes
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

SETTINGS = 'nexora_ai.settings.prod'
# Short-lived exports written straight to disk; never part of the migration.
SKIP_DIRS = {'Temporary_Files'}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
os.environ['DJANGO_SETTINGS_MODULE'] = SETTINGS

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(BASE_DIR, '.env'))

import django  # noqa: E402

django.setup()

import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from django.apps import apps  # noqa: E402
from django.conf import settings  # noqa: E402
from django.db import models  # noqa: E402

REQUIRED_ENV = (
    'PROD_R2_ACCOUNT_ID', 'PROD_R2_ACCESS_KEY_ID',
    'PROD_R2_SECRET_ACCESS_KEY', 'PROD_R2_BUCKET_NAME',
)
_missing = [name for name in REQUIRED_ENV if not os.getenv(name)]
if _missing:
    sys.exit(f'Missing environment variables: {", ".join(_missing)}')

BUCKET = os.environ['PROD_R2_BUCKET_NAME']
s3 = boto3.client(
    's3',
    endpoint_url=f"https://{os.environ['PROD_R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
    aws_access_key_id=os.environ['PROD_R2_ACCESS_KEY_ID'],
    aws_secret_access_key=os.environ['PROD_R2_SECRET_ACCESS_KEY'],
    region_name='auto',
    config=Config(signature_version='s3v4', retries={'max_attempts': 5, 'mode': 'standard'}),
)


def remote_size(key):
    """Size of the object in the bucket, or None if it does not exist."""
    try:
        return s3.head_object(Bucket=BUCKET, Key=key)['ContentLength']
    except ClientError as exc:
        if exc.response.get('Error', {}).get('Code') in ('404', 'NoSuchKey', 'NotFound'):
            return None
        raise


def iter_local_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            full = os.path.join(dirpath, name)
            yield full, os.path.relpath(full, root).replace(os.sep, '/')


def upload_one(full, key, dry_run):
    if remote_size(key) == os.path.getsize(full):
        return 'skipped'
    if dry_run:
        return 'would_upload'
    content_type = mimetypes.guess_type(full)[0] or 'application/octet-stream'
    s3.upload_file(full, BUCKET, key, ExtraArgs={'ContentType': content_type})
    return 'uploaded'


def migrate(dry_run, workers):
    root = str(settings.MEDIA_ROOT)
    if not os.path.isdir(root):
        print(f'MEDIA_ROOT does not exist: {root}')
        return False
    print(f'Copying {root} -> r2://{BUCKET}  (dry_run={dry_run}, workers={workers})')
    counts, failures = {}, []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(upload_one, full, key, dry_run): key
            for full, key in iter_local_files(root)
        }
        for done, future in enumerate(as_completed(futures), 1):
            try:
                status = future.result()
                counts[status] = counts.get(status, 0) + 1
            except Exception as exc:  # keep going; report at the end
                failures.append((futures[future], repr(exc)))
            if done % 200 == 0:
                print(f'  {done} processed: {counts}, failed: {len(failures)}')
    print(f'Copy result: {counts}, failed: {len(failures)}')
    for key, err in failures:
        print(f'  FAILED {key}: {err}')
    return not failures


def verify():
    """Every non-empty FileField/ImageField value in the database must be in R2."""
    checked, missing = 0, []
    for model in apps.get_models():
        file_fields = [
            f for f in model._meta.concrete_fields if isinstance(f, models.FileField)
        ]
        for field in file_fields:
            names = (
                model._base_manager
                .exclude(**{f'{field.name}__isnull': True})
                .exclude(**{field.name: ''})
                .values_list('pk', field.name)
            )
            for pk, name in names.iterator():
                checked += 1
                if remote_size(name) is None:
                    local = os.path.join(str(settings.MEDIA_ROOT), name)
                    note = '' if os.path.exists(local) else ' (also missing on local disk)'
                    missing.append(f'{model._meta.label}.{field.name} pk={pk} key={name}{note}')
    print(f'Verified {checked} database file references; missing from R2: {len(missing)}')
    for line in missing:
        print(f'  MISSING {line}')
    return not missing


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dry-run', action='store_true', help='list what would be uploaded, change nothing')
    parser.add_argument('--verify', action='store_true', help='only check database references against the bucket')
    parser.add_argument('--workers', type=int, default=8, help='parallel uploads (default 8)')
    args = parser.parse_args()

    if args.verify:
        ok = verify()
    else:
        ok = migrate(args.dry_run, args.workers)
        if ok and not args.dry_run:
            ok = verify()
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
