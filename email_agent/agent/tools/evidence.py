"""Rebuild the same numbered excerpts for model input and server-side validation."""

from django.core.exceptions import ValidationError

from ..policy import MAX_TEXT
from .mailbox import body_data, resolve


def observations(task):
    calls = list(task.calls.exclude(status="running").order_by("-pk"))
    read = {
        row["ref"] for call in calls for row in call.result.get("messages", []) if row.get("read")
    }
    allowance = MAX_TEXT // max(1, len(read))
    history = []
    seen = set()
    for call in calls:
        result = call.result
        for row in result.get("messages", []):
            ref = row["ref"]
            evidence = row["evidence"] = {}
            for field in ("subject", "sender", "snippet"):
                value = row.pop(field, "")
                if value.strip():
                    evidence[f"{ref}_{field}"] = value[:600].strip()
            if row.get("read") and ref not in seen:
                seen.add(ref)
                data = body_data(resolve(task, ref, body=True), task.timezone_name)
                body = data.pop("body")
                row.update(data)
                remaining = allowance
                parts = (
                    line[offset : offset + 600].strip()
                    for line in body.splitlines()
                    for offset in range(0, len(line), 600)
                )
                for index, part in enumerate(filter(None, parts), 1):
                    if len(part) > remaining or index > 120:
                        row["truncated"] = True
                        break
                    evidence[f"{ref}_p{index}"] = part
                    remaining -= len(part)
        entry = {"tool": call.tool, "result": result}
        if search := task.context.get("searches", {}).get(call.call_key):
            entry["search"] = search
        history.append(entry)
    return list(reversed(history))


def citations(task, ids, *, ref=None, excerpts=False):
    """Only accept IDs actually exposed for this task and, for proposals, this message."""
    available = {}
    for entry in observations(task):
        for row in entry["result"].get("messages", []):
            for key, quote in row["evidence"].items():
                available[key] = (row["ref"], quote)
    if excerpts:
        ids = [key for key in available if key.endswith("_p1")]
    result = {}
    messages = {}
    for key in dict.fromkeys(ids):
        if key not in available:
            raise ValidationError("无效证据编号，请仅使用 evidence 中提供的键。")
        name, quote = available[key]
        field = key.rsplit("_", 1)[1]
        if field.startswith("p"):
            field = "body"
        if ref and (name != ref or field == "snippet"):
            raise ValidationError("建议须引用同封邮件的正文、主题或发件人。")
        if name not in messages:
            messages[name] = resolve(
                task, name, body=bool(task.context["refs"][name].get("digest"))
            )
        msg = messages[name]
        if field != "body":
            source = {
                "sender": msg.sender.get("address", ""),
                "subject": msg.subject,
                "snippet": msg.snippet,
            }[field]
            if quote not in source:
                raise ValidationError("邮件信息已变化，请重新检索。")
        result[key] = {
            "id": key,
            "ref": name,
            "message_id": str(msg.pk),
            "subject": msg.subject,
            "field": field,
            "quote": quote,
        }
    return result
