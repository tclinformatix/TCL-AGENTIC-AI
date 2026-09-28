"""Force `Attachment.file` to the 255 its model has always claimed.

`0001_initial` declares `max_length=255`, and on a database created from it
that is what exists. On one created *before* that line was edited, the column
is still Django's default `varchar(100)` and no later migration ever disagreed
with the model -- so `makemigrations` sees nothing to do and the drift is
invisible until a real upload hits it.

It is a 155-character difference and the path is
`attachments/<conversation uuid>/<attachment uuid>/<original filename>`: 36 +
36 + separators is 76 before the filename, so **any file with a name longer
than about 23 characters fails**, with a 500 and a `DataError` the user sees
as "upload failed". Found uploading a BOQ.

**`AlterField` cannot fix this**, which is the trap worth recording: a field
alteration is computed from the *migration state*, and that already says 255.
Django compares 255 to 255, emits no SQL, and marks the migration applied while
the column stays at 100. It looks like it worked. So the change has to be
written as SQL against the column itself, with `state_operations` empty because
the state needs no correcting -- only the database does.

The ALTER is idempotent in effect: widening a varchar that is already 255 to
255 is a no-op, and Postgres takes no table rewrite for a widening, so this is
safe to run everywhere including production.
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('conversations', '0005_interaction_stage'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql='ALTER TABLE conversations_attachment '
                        'ALTER COLUMN file TYPE varchar(255);',
                    # Reversing would truncate real paths, so it refuses to
                    # narrow the column back rather than losing a file.
                    reverse_sql=migrations.RunSQL.noop,
                ),
            ],
            # The model and the migration state already agree. Nothing to say.
            state_operations=[],
        ),
    ]
