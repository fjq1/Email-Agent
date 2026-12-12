"""Shared approval boundary for historical plans and agent tasks."""

from django.core.exceptions import ValidationError
from django.utils import timezone

from email_agent.models import ActionExecution

from .reviews import check_approvable, decide_proposal

CHUNK_SIZE = 2


def selected_rows(queryset, ids):
    try:
        keys = {int(value) for value in ids}
    except (ValueError, TypeError):
        raise ValidationError("选择的项目无效。") from None
    rows = list(queryset.filter(pk__in=keys))
    if not keys or len(rows) != len(keys):
        raise ValidationError("请选择本计划中有效的项目。")
    return rows


def freeze_batch(plan, owner, action_ids):
    rows = selected_rows(
        plan.actions.select_related("proposal__run", "proposal__analysis__message__mailbox"),
        action_ids,
    )
    manifest = []
    # 在执行第一项前检查所有选择，避免最后才发现某项没有授权或已被编辑。
    for item in rows:
        proposal = item.proposal
        if (
            proposal.mailbox_id != plan.mailbox_id
            or proposal.version != item.proposal_version
            or proposal.content_hash != item.content_hash
            or proposal.review_state != "pending"
        ):
            raise ValidationError("有审核内容已更新或不再待审核，请更新批量预览再选择。")
        check_approvable(proposal, owner)
        manifest.append(
            {
                "action_id": item.pk,
                "proposal_id": str(proposal.id),
                "version": item.proposal_version,
                "content_hash": item.content_hash,
            }
        )

    return manifest


def dispatch_batch(plan, owner):
    actions = {
        row.pk: row for row in plan.actions.select_related("proposal").filter(dispatched_at=None)
    }
    remaining = [entry for entry in plan.approved_manifest if entry["action_id"] in actions]
    for entry in remaining[:CHUNK_SIZE]:
        item = actions[entry["action_id"]]
        try:
            if (
                str(item.proposal_id) != entry["proposal_id"]
                or item.proposal.version != entry["version"]
                or item.proposal.content_hash != entry["content_hash"]
            ):
                raise ValidationError("内容已变化，本项未执行，请单独审核新版本。")
            proposal = decide_proposal(item.proposal_id, owner, entry["version"], "approve")
            execution = proposal.executions.filter(version=entry["version"]).first()
            if execution is None or execution.status not in {
                ActionExecution.Status.SUCCEEDED,
                ActionExecution.Status.ACCEPTED,
            }:
                raise ValidationError(
                    execution.error_message
                    if execution
                    else "尚未取得执行结果，请查看单项审核记录。"
                )
        except Exception as exc:
            item.error_message = (
                "；".join(exc.messages)[:400]
                if isinstance(exc, ValidationError)
                else "执行未完成，请进入单项审核核对。"
            )
        item.dispatched_at = timezone.now()
        item.save(update_fields=["error_message", "dispatched_at"])
