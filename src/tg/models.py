import base64
import hashlib

from django.contrib.contenttypes.fields import GenericRelation
from django.db import connection, models, transaction
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.utils.timezone import now

from pyclist.models import BaseModel
from ranking.models import Account
from true_coders.models import Coder


class Chat(BaseModel):
    # These columns retain historical SQL NULL values; changing them requires a migration.
    chat_id = models.CharField(max_length=100, blank=True, null=True)  # ruff: ignore[django-nullable-model-string-field]
    thread_id = models.TextField(blank=True, null=True, default=None)  # ruff: ignore[django-nullable-model-string-field]
    coder = models.ForeignKey(Coder, on_delete=models.CASCADE)
    title = models.CharField(max_length=100, blank=True, null=True)  # ruff: ignore[django-nullable-model-string-field]
    name = models.TextField(blank=True, null=True)  # ruff: ignore[django-nullable-model-string-field]
    secret_key = models.CharField(max_length=20, blank=True, null=True)  # ruff: ignore[django-nullable-model-string-field]
    secret_key_expires_at = models.DateTimeField(blank=True, null=True)
    last_command = models.JSONField(default=dict, blank=True)
    is_group = models.BooleanField(default=False)
    coders = models.ManyToManyField(Coder, blank=True, related_name="chats")
    accounts = models.ManyToManyField(Account, blank=True, related_name="chats")
    settings = models.JSONField(default=dict, blank=True)
    replying_rules = models.JSONField(default=dict, blank=True)

    discussions = GenericRelation(
        "clist.Discussion",
        content_type_field="where_type",
        object_id_field="where_id",
        related_query_name="where_telegram_chat",
    )

    def __str__(self):
        return f"{self.title or self.name or self.chat_id} Chat#{self.id}"

    def save(self, *args, **kwargs):
        if not self.thread_id:
            self.thread_id = None
        super().save(*args, **kwargs)

    def get_group_name(self):
        return f"{self.chat_id}@{self.title}"

    def get_notification_method(self):
        ret = f"telegram:{self.chat_id}"
        if self.thread_id:
            ret += f":{self.thread_id}"
        return ret

    @staticmethod
    def link_key_digest(key):
        # A 120-bit fingerprint fits in the existing 20-character column.
        return base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()[:15]).decode()

    @property
    def has_active_link_key(self):
        return bool(
            not self.chat_id and self.secret_key and self.secret_key_expires_at and self.secret_key_expires_at > now()
        )

    @classmethod
    def claim_link(cls, key, chat_id):
        digest = cls.link_key_digest(key)
        coder_id = cls.objects.filter(secret_key=digest, is_group=False).values_list("coder_id", flat=True).first()
        if coder_id is None:
            return None
        return cls.link_private(coder_id, chat_id, digest=digest)

    @classmethod
    @transaction.atomic
    def link_private(cls, coder_id, chat_id, *, digest=None, title=None):
        coder = Coder.objects.select_for_update().get(pk=coder_id)
        # Serialize claims for a Telegram chat even before a binding exists for it.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"telegram:{chat_id}"])
        chat = cls.objects.select_for_update().filter(coder=coder, is_group=False).first()
        if digest is not None and (not chat or not chat.has_active_link_key or chat.secret_key != digest):
            return None
        if chat and chat.chat_id and chat.chat_id != chat_id:
            return None
        if cls.objects.filter(chat_id=chat_id).exclude(pk=chat.pk if chat else None).exists():
            return None

        if not chat:
            chat = cls.objects.create(coder=coder, chat_id=chat_id, title=title)
        elif not chat.chat_id:
            chat.chat_id = chat_id
            chat.title = title or chat.title
            chat.secret_key = chat.secret_key_expires_at = None
            chat.save(update_fields=["chat_id", "title", "secret_key", "secret_key_expires_at"])
        if coder.settings.get("telegram", {}).pop("unauthorized", None):
            coder.save(update_fields=["settings"])
        return chat

    class Meta:
        # Django Meta consumes this value directly; an annotation adds an invalid Meta attribute.
        unique_together = ["chat_id", "thread_id"]  # ruff: ignore[mutable-class-default]

    def update_coders_or_accounts(self):
        coders, accounts = list(self.coders.all()), list(self.accounts.all())
        for subscription in self.subscription_set.all():
            subscription.coders.set(coders)
            subscription.accounts.set(accounts)


@receiver(m2m_changed, sender=Chat.coders.through)
@receiver(m2m_changed, sender=Chat.accounts.through)
def update_coders_or_accounts(sender, instance, reverse, pk_set, action, **kwargs):
    if not action.startswith("post_"):
        return
    if reverse:
        for chat in Chat.objects.filter(pk__in=pk_set):
            chat.update_coders_or_accounts()
    else:
        instance.update_coders_or_accounts()


class History(BaseModel):
    LIMIT_BY_CHAT = 7
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE)
    message = models.JSONField()

    def __str__(self):
        return f"Histroy {self.chat}"

    def save(self, *args, **kwargs):
        q = History.objects.filter(chat=self.chat).order_by("created")
        count = q.count()
        if count > self.LIMIT_BY_CHAT:
            for o in q[0 : count - self.LIMIT_BY_CHAT]:
                o.delete()
        super().save(*args, **kwargs)

    class Meta:
        verbose_name_plural = "History"
        # Django Meta consumes this value directly; an annotation adds an invalid Meta attribute.
        ordering = ["-created"]  # ruff: ignore[mutable-class-default]
