"""Task-scoped references and cursor binding. Never send provider identifiers to a model."""

from django.conf import settings
from django.core.exceptions import ValidationError

from email_agent.intelligence.understanding import local_dates
from email_agent.models import EmailMessage, TaskItem
from email_agent.services import mailboxes
from email_agent.services.content import fingerprint, message_digest
from email_agent.services.search import build_query

from ..policy import MAX_SCAN, ReadEmails, allowed, constrained_filters


def resolve(task, ref, *, body=False):
    entry = task.context.get("refs", {}).get(ref)
    if not entry or (body and not entry.get("digest")):
        raise ValidationError("请先检索并阅读本任务内的邮件。")
    msg = EmailMessage.objects.get(
        pk=entry["id"], mailbox=task.mailbox, mailbox__owner=task.run.owner
    )
    if body and message_digest(msg) != entry["digest"]:
        raise ValidationError("邮件已变化，请重新检索和阅读。")
    return msg


def describe(task, msg, *, body=False):
    refs = task.context.setdefault("refs", {})
    ref = next((k for k, v in refs.items() if v["id"] == str(msg.pk)), None)
    if not ref:
        if len(refs) >= task.scope["limit"]:
            return None
        ref = f"mail_{len(refs) + 1}"
        refs[ref] = {"id": str(msg.pk)}
    if body:
        if refs[ref].get("digest") and refs[ref]["digest"] != message_digest(msg):
            raise ValidationError("来源已变化，请新建任务。")
        refs[ref]["digest"] = message_digest(msg)
    return {
        "ref": ref,
        "subject": msg.subject,
        "sender": msg.sender.get("address", ""),
        "received_at": msg.received_at.isoformat() if msg.received_at else None,
        "snippet": msg.snippet[:300],
        "read": body,
    }


def body_data(msg, zone):
    limit = min(settings.MAIL_ANALYSIS_MAX_CHARS, 24000)
    return {
        "body": msg.body_text[:limit],
        "truncated": msg.body_truncated or len(msg.body_text) > limit,
        **local_dates(msg, zone),
        "attachments": [
            {"name": a.get("name", "")[:200], "size": a.get("size")} for a in msg.attachments[:20]
        ],
    }


def page_data(task, page, kind):
    if not page:
        return None
    cursor = task.context.get("pages", {}).get(page)
    if not cursor or cursor["kind"] != kind or cursor["scope"] != fingerprint(task.scope):
        raise ValidationError("分页引用无效，请重新查询。")
    return cursor


def collect(task, budget, emails, after, filters, kind, size):
    rows = []
    remaining = MAX_SCAN - task.usage.get("scanned", 0)
    budget.account("scanned", MAX_SCAN, max(1, min(len(emails), remaining)))
    more = len(emails) > remaining
    for msg in emails[:remaining]:
        if not allowed(msg, filters, task.timezone_name):
            continue
        row = describe(task, msg)
        if row is None:
            more = True
            break
        rows.append(row)
    result = {"messages": rows, "has_more": bool(after or more)}
    if (
        after
        and task.usage["scanned"] < MAX_SCAN
        and len(task.context.get("refs", {})) < task.scope["limit"]
    ):
        pages = task.context.setdefault("pages", {})
        ref = f"page_{len(pages) + 1}"
        pages[ref] = dict(
            kind=kind, scope=fingerprint(task.scope), cursor=after, filters=filters, size=size
        )
        result["page"] = ref
    return result


def search_emails(task, args, budget):
    if task.usage.get("scanned", 0) >= MAX_SCAN:
        raise ValidationError("检索预算已用完，请根据当前结果作答。")
    saved = page_data(task, args.page, "search")
    filters = saved["filters"] if saved else constrained_filters(task, args)
    size = saved["size"] if saved else min(args.limit, task.scope["limit"])
    emails, after = mailboxes.search_messages(
        task.mailbox_id,
        task.run.owner,
        query=build_query(task.mailbox.provider, filters, task.timezone_name),
        folder=filters["folder"],
        page_size=size,
        cursor=saved["cursor"] if saved else "",
    )
    task.context.setdefault("searches", {})[budget.call.call_key] = filters
    return collect(task, budget, emails, after, filters, "search", size)


def read_emails(task, args, budget):
    refs = list(dict.fromkeys(args.refs))
    if len(refs) > task.scope["limit"]:
        raise ValidationError("本批超出授权数量。")
    # Validate the entire batch before accessing a provider.
    messages = [resolve(task, ref) for ref in refs]
    filters = task.scope["filters"]
    if not all(allowed(msg, filters, task.timezone_name) for msg in messages):
        raise ValidationError("邮件不在授权范围内。")
    rows = []
    for ref, msg in zip(refs, messages, strict=True):
        budget.remaining()
        if task.context["refs"][ref].get("digest"):
            msg = resolve(task, ref, body=True)
        else:
            msg = mailboxes.read_message(task.mailbox_id, task.run.owner, msg.pk)
            if str(msg.pk) != task.context["refs"][ref]["id"] or not allowed(
                msg, filters, task.timezone_name
            ):
                raise ValidationError("邮件不在授权范围内。")
        rows.append(describe(task, msg, body=True))
        # A resumed batch can reuse completed reads even before the graph checkpoint.
        task.save(update_fields=["context"])
    return {"messages": rows}


def read_thread(task, args, budget):
    msg = resolve(task, args.ref)
    if task.usage.get("scanned", 0) >= MAX_SCAN:
        raise ValidationError("检索预算已用完。")
    kind = "thread:" + args.ref
    saved = page_data(task, args.page, kind)
    filters = task.scope["filters"]
    size = min(5, task.scope["limit"])
    emails, after = mailboxes.read_thread(
        task.mailbox_id,
        task.run.owner,
        msg.pk,
        page_size=size,
        cursor=saved["cursor"] if saved else "",
        folder=filters["folder"],
        metadata_only=True,
    )
    if any(item.provider_thread_id != msg.provider_thread_id for item in emails):
        raise ValidationError("返回的会话不匹配。")
    result = collect(task, budget, emails, after, filters, kind, size)
    # Request bodies only for matching messages that fit the user's limit.
    if result["messages"]:
        batch = ReadEmails(refs=[row["ref"] for row in result["messages"]])
        result.update(read_emails(task, batch, budget))
    return result


def list_tasks(task, args, budget):
    rows = TaskItem.objects.filter(owner=task.run.owner, candidate__mailbox=task.mailbox)
    if args.status:
        rows = rows.filter(status=args.status)
    if args.due_before:
        rows = rows.filter(due_date__lte=args.due_before)
    return {
        "tasks": [
            {
                "title": t.title,
                "status": t.status,
                "due_date": t.due_date.isoformat() if t.due_date else None,
            }
            for t in rows[: args.limit]
        ]
    }
