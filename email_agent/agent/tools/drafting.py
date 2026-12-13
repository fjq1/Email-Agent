"""Only local suggestions. Approval and dispatch are not model tools."""

import uuid

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from pydantic import Field, field_validator

from email_agent.intelligence.drafting import mentioned_addresses, signed_body, valid_addresses
from email_agent.intelligence.schemas import MailUnderstanding, StructuredData
from email_agent.models import TaskItem
from email_agent.services.analysis import save_agent_finding
from email_agent.services.content import fingerprint
from email_agent.services.drafts import prepare_new_proposal
from email_agent.services.reviews import prepare_proposal

from ..policy import Reference
from .evidence import citations
from .mailbox import resolve


class Compose(StructuredData):
    to: list[str] = Field(min_length=1, max_length=20)
    cc: list[str] = Field(default_factory=list, max_length=20)
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(min_length=1, max_length=20000)
    use_saved_signature: bool = True

    @field_validator("to", "cc")
    @classmethod
    def addresses(cls, values):
        return valid_addresses(values)


class Sourced(Reference):
    sources: list[str] = Field(min_length=1, max_length=3, description="该封邮件的 evidence 编号")


class Reply(Sourced):
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(min_length=1, max_length=6000)
    use_saved_signature: bool = True


class Task(Sourced):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1, max_length=1500)
    owner: str | None = None
    owner_email: str | None = None
    deadline_raw: str | None = Field(default=None, description="截止日期的原文，填写日期时必需")
    due_date: str | None = None
    due_time: str | None = None
    timezone: str | None = None
    inferred: bool = False
    dependencies: list[str] = Field(default_factory=list, max_length=10)
    recurring: bool = False
    occurrence: str | None = None
    uncertainties: list[str] = Field(default_factory=list, max_length=10)


def link(task, call, proposal, *, reused=False):
    if proposal.run.owner_id != task.run.owner_id or proposal.mailbox_id != task.mailbox_id:
        raise ValidationError("审核建议不属于此邮箱。")
    item, created = task.actions.get_or_create(
        proposal=proposal,
        defaults={
            "call": call,
            "proposal_version": proposal.version,
            "content_hash": proposal.content_hash,
            "reused": reused,
        },
    )
    return {
        "kind": proposal.kind,
        "review": proposal.review_state,
        "reused": not created or item.reused,
    }


def finding(task, args):
    resolve(task, args.ref, body=True)
    quotes = citations(task, args.sources, ref=args.ref)
    evidence = [
        {"field": "body_text" if row["field"] == "body" else row["field"], "quote": row["quote"]}
        for row in quotes.values()
    ]
    reply = None
    tasks = []
    if isinstance(args, Reply):
        if any(c in args.subject for c in "\r\n\x00") or "\x00" in args.body:
            raise ValidationError("邮件主题或正文无效。")
        reply = {"subject": args.subject, "body": args.body, "evidence": evidence}
        summary = args.subject
    else:
        if (args.due_date or args.due_time) and not args.deadline_raw:
            raise ValidationError("请提供截止日期原文和对应证据。")
        if args.owner_email and not args.owner:
            raise ValidationError("请提供负责人原文。")
        if args.owner_email:
            validate_email(args.owner_email)
        item = args.model_dump(
            include={"title", "description", "recurring", "occurrence", "uncertainties"}
        )
        item.update(
            evidence=evidence,
            dependencies=[{"text": d, "evidence": evidence} for d in args.dependencies],
        )
        if args.owner:
            item["owner"] = {"raw": args.owner, "email": args.owner_email, "evidence": evidence}
        if args.deadline_raw:
            item["deadline"] = {
                "raw": args.deadline_raw,
                "date": args.due_date,
                "time": args.due_time,
                "timezone": args.timezone,
                "inferred": args.inferred,
                "evidence": evidence,
            }
        tasks.append(item)
        summary = args.title
    result = MailUnderstanding(
        primary_category="reply_required" if reply else "task_required",
        requires_reply=bool(reply),
        contains_tasks=bool(tasks),
        needs_review=True,
        classification_evidence=evidence,
        summary=[{"text": summary, "evidence": evidence}],
        tasks=tasks,
        reply_draft=reply,
    )
    return save_agent_finding(
        task, args.ref, result, use_signature=isinstance(args, Reply) and args.use_saved_signature
    )


def propose_reply(task, args, budget):
    analysis = finding(task, args)
    proposal = prepare_proposal(analysis.id, task.run.owner, agent_task=task)
    return link(task, budget.call, proposal, reused=proposal.analysis_id != analysis.id)


def propose_task(task, args, budget):
    analysis = finding(task, args)
    source = analysis.task_sources.get()
    if TaskItem.objects.filter(candidate=source.candidate).exists():
        return {"already_created": True}
    proposal = prepare_proposal(analysis.id, task.run.owner, candidate_id=source.candidate_id)
    return link(task, budget.call, proposal, reused=proposal.analysis_id != analysis.id)


def propose_email(task, args, budget):
    recipients = {addr.casefold() for addr in args.to + args.cc}
    if not recipients.issubset(mentioned_addresses(task.goal)):
        raise ValidationError("地址必须由用户明确提供。")
    key = fingerprint(
        [sorted(a.casefold() for a in args.to), sorted(a.casefold() for a in args.cc)]
    )
    identity = uuid.uuid5(task.pk, key)
    content = {
        "from": task.mailbox.email_address,
        "to": args.to,
        "cc": args.cc,
        "subject": args.subject,
        "body": signed_body(args.body, task.preference_snapshot, args.use_saved_signature),
    }
    proposal = prepare_new_proposal(task, identity, content)
    return link(task, budget.call, proposal)
