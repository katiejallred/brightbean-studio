import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("inbox", "0006_inboxmessage_api_refreshed_at"),
        ("social_accounts", "0026_socialaccount_inbox_routine_cursor"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="inboxreply",
            name="status",
            field=models.CharField(
                choices=[("draft", "Draft"), ("scheduled", "Scheduled"), ("sent", "Sent"), ("failed", "Failed")],
                db_index=True, default="draft", max_length=10,
            ),
        ),
        migrations.CreateModel(
            name="ReplyPublishGate",
            fields=[
                ("social_account", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    serialize=False, to="social_accounts.socialaccount")),
                ("next_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("waiting_on_limit", models.BooleanField(default=False)),
            ],
        ),
        migrations.CreateModel(
            name="ScheduledReply",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("platform_parent_id", models.CharField(max_length=255)),
                ("platform_parent_url", models.URLField(blank=True, default="", max_length=2000)),
                ("parent_author_username", models.CharField(blank=True, default="", max_length=255)),
                ("parent_text_snapshot", models.TextField(blank=True, default="")),
                ("parent_extra", models.JSONField(blank=True, default=dict)),
                ("body", models.TextField()),
                ("status", models.CharField(choices=[
                    ("draft", "Draft"), ("scheduled", "Scheduled"), ("sending", "Sending"),
                    ("sent", "Sent"), ("failed", "Failed"), ("cancelled", "Cancelled")
                ], default="draft", max_length=10)),
                ("scheduled_at", models.DateTimeField(blank=True, null=True)),
                ("next_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("attempt_count", models.PositiveIntegerField(default=0)),
                ("last_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
                ("waiting_on_limit", models.BooleanField(default=False)),
                ("delivery_uncertain", models.BooleanField(default=False)),
                ("sent_at", models.DateTimeField(blank=True, null=True)),
                ("platform_reply_id", models.CharField(blank=True, default="", max_length=255)),
                ("platform_reply_url", models.URLField(blank=True, default="", max_length=2000)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("author", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    to=settings.AUTH_USER_MODEL)),
                ("inbox_reply", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name="scheduled_delivery", to="inbox.inboxreply")),
                ("social_account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                    to="social_accounts.socialaccount")),
            ],
            options={
                "indexes": [
                    models.Index(fields=["status", "scheduled_at"], name="scheduled_reply_due_idx"),
                    models.Index(fields=["social_account", "status"], name="scheduled_reply_account_idx"),
                ],
            },
        ),
    ]
