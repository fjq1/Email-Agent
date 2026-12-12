"""审核、改稿和执行共用的数据规则。"""

import hashlib
import json
from email.utils import getaddresses
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from email_agent.intelligence.schemas import Deadline
from email_agent.models import TaskItem


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def review_snapshot(message):
    return {
        key: getattr(message, key)
        for key in (
            "subject",
            "sender",
            "to_recipients",
            "cc_recipients",
            "reply_to",
            "references",
            "internet_message_id",
            "body_text",
            "body_truncated",
        )
    }


def message_digest(message):
    return fingerprint(review_snapshot(message))


def clean_zone(value):
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValidationError("请填写有效的 IANA 时区。") from None
    return value


def addresses(values):
    if not values:
        return []
    if isinstance(values, str):
        if any(c in values for c in "\r\n\x00"):
            raise ValidationError("地址不能包含换行。")
        values = [address for _, address in getaddresses([values])]
    result = []
    for address in values:
        validate_email(address)
        if address not in result:
            result.append(address)
    if len(result) > 20 or len(", ".join(result)) > 3000:
        raise ValidationError("最多 20 个地址，且总长度不得超过 3000。")
    return result


def checked_content(proposal, owner, data):
    if str(data.get("version")) != str(proposal.version):
        raise ValidationError("这份内容已被更新，请刷新页面后重新查看。")
    if proposal.mailbox.owner_id != owner.pk:
        raise ValidationError("邮箱归属不符。")

    def field(key, limit, required=False):
        value = data.get(key) or ""
        if (
            not isinstance(value, str)
            or len(value) > limit
            or "\x00" in value
            or (required and not value.strip())
        ):
            raise ValidationError("内容为空、过长或含有无效字符。")
        return value

    if proposal.is_email:
        to = addresses(data.get("to"))
        subject = field("subject", 998, True)
        if not to or "\r" in subject or "\n" in subject:
            raise ValidationError("请核对收件地址和邮件主题。")
        return {
            "to": to,
            "cc": addresses(data.get("cc")),
            "from": proposal.mailbox.email_address,
            "subject": subject,
            "body": field("body", 20000, True),
        }
    date = data.get("due_date") or None
    time = data.get("due_time") or None
    try:
        Deadline.valid_date(date)
        Deadline.valid_time(time)
    except (TypeError, ValueError):
        raise ValidationError("日期或时间格式错误。") from None
    if time and not date:
        raise ValidationError("请先填写日期。")
    email = field("responsible_email", 320)
    if email:
        validate_email(email)
    ids = list(dict.fromkeys(str(pk) for pk in data.get("dependencies", [])))
    if ids and TaskItem.objects.filter(owner=owner, pk__in=ids).exclude(
        status="cancelled"
    ).count() != len(ids):
        raise ValidationError("前置待办无效。")
    return {
        "title": field("title", 300, True),
        "description": field("description", 5000),
        "responsible_name": field("responsible_name", 200),
        "responsible_email": email,
        "due_date": date,
        "due_time": time,
        "timezone_name": clean_zone(field("timezone_name", 80, True)),
        "dependency_notes": field("dependency_notes", 5000),
        "dependencies": ids,
    }
