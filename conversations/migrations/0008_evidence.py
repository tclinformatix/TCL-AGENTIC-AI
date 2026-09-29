import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('conversations', '0007_workstate'),
    ]

    operations = [
        migrations.CreateModel(
            name='Evidence',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('service', models.CharField(blank=True, max_length=16)),
                ('provider', models.CharField(blank=True, db_index=True, max_length=64)),
                ('tool_name', models.CharField(blank=True, max_length=64)),
                ('params', models.JSONField(blank=True, default=dict)),
                ('scope', models.JSONField(blank=True, default=dict)),
                ('period_start', models.DateField(blank=True, null=True)),
                ('period_end', models.DateField(blank=True, null=True)),
                ('retrieved_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('computed_at', models.DateTimeField(blank=True, null=True)),
                ('ttl_seconds', models.IntegerField(blank=True, null=True)),
                ('metric_version', models.CharField(blank=True, max_length=32)),
                ('values', models.JSONField(blank=True, default=dict)),
                ('coverage', models.JSONField(blank=True, null=True)),
                ('derived_from', models.JSONField(blank=True, default=list)),
                ('conversation', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='evidence', to='conversations.conversation')),
                ('message', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='evidence', to='conversations.message')),
            ],
            options={
                'ordering': ['-retrieved_at'],
            },
        ),
        migrations.AddIndex(
            model_name='evidence',
            index=models.Index(fields=['conversation', 'provider', 'period_start', 'period_end'], name='evidence_reuse_lookup'),
        ),
    ]
