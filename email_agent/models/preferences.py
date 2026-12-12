"""用户明确确认的偏好。"""

import uuid

from django.conf import settings
from django.db import models

from .mailboxes import MailboxAccount
from .operations import TimestampedModel


class UserPreference(TimestampedModel):
    class Key(models.TextChoices):
        TIMEZONE = "timezone_name", "默认时区"
        LANGUAGE = "reply_language", "回复语言"
        TONE = "reply_tone", "回复风格"
        SIGNATURE = "signature", "邮件签名"
        MODEL_PROVIDER = "model_provider", "模型平台"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    mailbox = models.ForeignKey(MailboxAccount, on_delete=models.PROTECT, null=True, blank=True)
    key = models.CharField("偏好类型", max_length=30, choices=Key)
    value = models.CharField("已确认的值", max_length=500)
    enabled = models.BooleanField("启用", default=True)
    version = models.PositiveIntegerField(default=1)
    confirmed_at = models.DateTimeField()
    confirmation_source = models.CharField("确认来源", max_length=120)

    @property
    def value_label(self):
        if self.key == self.Key.MODEL_PROVIDER:
            from email_agent.intelligence.models import PROVIDER_LABELS

            return PROVIDER_LABELS.get(self.value, self.value)
        labels = {
            "reply_language": {"auto": "跟随来信语言", "zh": "中文", "en": "英文"},
            "reply_tone": {"professional": "正式、专业", "friendly": "友好", "concise": "简洁"},
        }
        return labels.get(self.key, {}).get(self.value, self.value)

    class Meta:
        ordering = ["key", "-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "key"],
                condition=models.Q(mailbox__isnull=True),
                name="unique_global_preference",
            ),
            models.UniqueConstraint(
                fields=["owner", "mailbox", "key"],
                condition=models.Q(mailbox__isnull=False),
                name="unique_mailbox_preference",
            ),
        ]
