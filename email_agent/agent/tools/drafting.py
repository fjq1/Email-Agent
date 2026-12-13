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
    item_number: int = Field(
        default=1,
        ge=1,
        le=20,
        description="同一正文片段中独立事项按原文顺序从 1 编号。重述同一事项必须沿用原序号。",
    )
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

    @property
    def origin(self):
        primary = next((key for key in self.sources if key.startswith(self.ref + "_p")), None)
        if not primary and self.ref + "_subject" in self.sources:
            primary = self.ref + "_subject"
        if not primary:
            raise ValidationError("请引用提出事项的正文或主题。")
        return f"{primary}:{self.item_number}"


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
        "proposal_ref": f"action_{item.pk}",
        "kind": proposal.kind,
        "title": proposal.content.get("subject") or proposal.content.get("title", ""),
        "to": proposal.content.get("to", []),
        "preview": proposal.content.get("body", "")[:120],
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
    origin = None
    reply = None
    tasks = []
    if isinstance(args, Reply):
        if any(c in args.subject for c in "\r\n\x00") or "\x00" in args.body:
            raise ValidationError("邮件主题或正文无效。")
        reply = {"subject": args.subject, "body": args.body, "evidence": evidence}
        summary = args.subject
    else:
        origin = args.origin.removeprefix(args.ref + "_")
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
        task,
        args.ref,
        result,
        origin=origin,
        use_signature=isinstance(args, Reply) and args.use_saved_signature,
    )


def propose_reply(task, args, budget):
    analysis = finding(task, args)
    proposal = prepare_proposal(analysis.id, task.run.owner, agent_task=task)
    return link(task, budget.call, proposal, reused=proposal.analysis_id != analysis.id)


def propose_task(task, args, budget):
    analysis = finding(task, args)
    source = analysis.task_sources.get()
    location = {"ref": args.ref, "sources": args.sources, "origin": args.origin}
    existing = TaskItem.objects.filter(candidate=source.candidate, owner=task.run.owner).first()
    if existing:
        return {
            **location,
            "already_created": True,
            "title": existing.title,
            "status": existing.status,
            "due_date": str(existing.due_date) if existing.due_date else None,
        }
    proposal = prepare_proposal(analysis.id, task.run.owner, candidate_id=source.candidate_id)
    return {
        **location,
        **link(task, budget.call, proposal, reused=proposal.analysis_id != analysis.id),
        "due_date": proposal.content.get("due_date"),
        "due_time": proposal.content.get("due_time"),
    }


def propose_email(task, args, budget):
    recipients = {addr.casefold() for addr in args.to + args.cc}
    if not recipients.issubset(mentioned_addresses(task.goal)):
        raise ValidationError("地址必须由用户明确提供。")
    content = {
        "from": task.mailbox.email_address,
        "to": args.to,
        "cc": args.cc,
        "subject": args.subject,
        "body": signed_body(args.body, task.preference_snapshot, args.use_saved_signature),
    }
    # Keep the original identity stable across retries and subsequent manual edits.
    key = fingerprint(
        [
            sorted(a.casefold() for a in args.to),
            sorted(a.casefold() for a in args.cc),
            content["subject"],
            content["body"],
        ]
    )
    proposal = prepare_new_proposal(task, uuid.uuid5(task.pk, key), content)
    return link(task, budget.call, proposal)
