"""Only local suggestions. Approval and dispatch are not model tools."""

import uuid

from django.core.exceptions import ValidationError
from pydantic import Field

from email_agent.intelligence.drafting import generate_draft, mentioned_addresses
from email_agent.models import ActionProposal, AnalysisResult, TaskItem
from email_agent.services.content import fingerprint
from email_agent.services.drafts import prepare_new_proposal
from email_agent.services.reviews import prepare_proposal

from ..policy import Reference
from .mailbox import resolve


class Candidate(Reference):
    index: int = Field(ge=0, lt=15)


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


def analysis_for(task, ref):
    msg = resolve(task, ref, body=True)
    pk = task.context.get("analyses", {}).get(ref)
    analysis = AnalysisResult.objects.filter(
        pk=pk, message=msg, run__owner=task.run.owner, run__status="succeeded"
    ).first()
    if not analysis:
        raise ValidationError("请先调用 analyze_email。")
    return analysis


def propose_reply(task, args, budget):
    analysis = analysis_for(task, args.ref)
    proposal = prepare_proposal(analysis.id, task.run.owner, agent_task=task)
    return link(task, budget.call, proposal, reused=proposal.analysis_id != analysis.id)


def propose_task(task, args, budget):
    analysis = analysis_for(task, args.ref)
    source = analysis.task_sources.filter(
        item_index=args.index, candidate__mailbox=task.mailbox
    ).first()
    if not source:
        raise ValidationError("未找到当前邮件中的该项建议。")
    if TaskItem.objects.filter(candidate=source.candidate).exists():
        return {"already_created": True}
    proposal = prepare_proposal(analysis.id, task.run.owner, candidate_id=source.candidate_id)
    return link(task, budget.call, proposal, reused=proposal.analysis_id != analysis.id)


def propose_email(task, args, budget):
    owner = task.run.owner
    recipients = {addr.casefold() for addr in args.to + args.cc}
    if not recipients.issubset(mentioned_addresses(task.goal)):
        raise ValidationError("地址必须由用户明确提供。")
    key = fingerprint(
        [sorted(a.casefold() for a in args.to), sorted(a.casefold() for a in args.cc)]
    )
    identity = uuid.uuid5(task.pk, key)
    existing = ActionProposal.objects.filter(
        mailbox=task.mailbox, source_key=f"compose:{identity}"
    ).first()
    if existing:
        return link(task, budget.call, existing)
    saved = task.context.get("draft", {})
    if saved.get("key") != key:
        result = generate_draft(
            provider=task.provider,
            mode="compose",
            instruction=task.goal,
            current={
                "from": task.mailbox.email_address,
                "to": args.to,
                "cc": args.cc,
                "subject": args.subject,
                "body": "",
            },
            preferences=task.preference_snapshot,
            options=task.scope["options"],
        )
        task.context["draft"] = {"key": key, "data": result}
        task.save(update_fields=["context"])
    proposal = prepare_new_proposal(
        owner,
        task.context["draft"]["data"],
        draft_id=identity,
        mailbox_id=task.mailbox_id,
        instruction=task.goal,
        preferences=task.preference_snapshot,
    )
    task.context.pop("draft", None)
    return link(task, budget.call, proposal)
