import re
from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.models.functions import Cast


def redact_pairing_keys(value, pattern):
    if isinstance(value, dict):
        return {key: redact_pairing_keys(item, pattern) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_pairing_keys(item, pattern) for item in value]
    if isinstance(value, str):
        return pattern.sub(r"\1[redacted]", value)
    return value


def clear_legacy_pairing_data(apps, schema_editor):
    database = schema_editor.connection.alias
    chats = apps.get_model("tg", "Chat").objects.using(database)
    histories = apps.get_model("tg", "History").objects.using(database)
    chats.exclude(secret_key__isnull=True).update(secret_key=None)
    chats.filter(last_command__command="/start").update(last_command={})

    bot = re.escape(settings.TELEGRAM_NAME)
    pattern = re.compile(
        rf"(\A/start(?:@{bot})?\s+['\"]?|https?://(?:telegram\.me|t\.me)/{bot}\?start=)"
        r"[A-Za-z0-9]{20}(?![\w-])",
        re.IGNORECASE,
    )
    candidates = histories.alias(body=Cast("message", models.TextField())).filter(
        models.Q(body__contains="/start") | models.Q(body__contains="?start=")
    )
    for history in candidates.only("message").iterator():
        message = redact_pairing_keys(history.message, pattern)
        if message != history.message:
            histories.filter(pk=history.pk).update(message=message)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("tg", "0014_chat_replying_rules")]

    operations: ClassVar[list] = [
        migrations.AddField(
            model_name="chat",
            name="secret_key_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(clear_legacy_pairing_data, migrations.RunPython.noop),
    ]
