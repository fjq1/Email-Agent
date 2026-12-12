"""Task creation freezes the selected mailbox, model and preference snapshot."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from langgraph.types import Command

from email_agent.agent.graph import build_graph
from email_agent.agent.policy import Budget, check_mailbox
from email_agent.intelligence.structured import meter
from email_agent.models import AgentRun, AgentTask, CommandPlan, MailboxAccount
from email_agent.services.audit import record_event
from email_agent.services.content import clean_zone
from email_agent.services.model_selection import check_task_model, selected_provider
from email_agent.services.preferences import effective_preferences
from email_agent.workflows.checkpoints import open_checkpointer
from email_agent.workflows.locking import RunBusyError, run_lock

from .batches import dispatch_batch, freeze_batch
from .preferences import save_preference


@transaction.atomic
def create_task(owner, *, mailbox, instruction, submission_key, timezone_name=""):
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    previous = AgentTask.objects.select_related("run").filter(submission_key=submission_key).first()
    if previous:
        if (
            previous.run.owner_id != owner.pk
            or previous.mailbox_id != mailbox.pk
            or previous.instruction != instruction.strip()
        ):
            raise ValidationError("请重新打开指令页面。")
        return previous, False
    if CommandPlan.objects.filter(submission_key=submission_key).exists():
        raise ValidationError("提交标识已被使用，请刷新。")
    if not MailboxAccount.objects.filter(pk=mailbox.pk, owner=owner, status="connected").exists():
        raise ValidationError("请选择自己的已连接邮箱。")
    if not instruction.strip() or len(instruction) > 2000:
        raise ValidationError("请填写不超过 2000 字的指令。")
    prefs = effective_preferences(owner, mailbox)
    zone = clean_zone(
        timezone_name or prefs.get("timezone_name", {}).get("value") or settings.TIME_ZONE
    )
    provider = selected_provider(owner)
    run = AgentRun.objects.create(owner=owner, kind="mail_agent")
    task = AgentTask.objects.create(
        run=run,
        mailbox=mailbox,
        submission_key=submission_key,
        instruction=instruction.strip(),
        timezone_name=zone,
        preference_snapshot=prefs,
        provider=provider,
        model_name=settings.MODEL_PROVIDERS[provider]["model"],
        protocol="json" if provider in settings.AGENT_JSON_PROVIDERS else "native",
    )
    record_event(run, "agent_created", f"agent:{task.id}", provider=provider)
    return task, True


def get_task(owner, task_id):
    return AgentTask.objects.select_related("run__owner", "mailbox").get(
        pk=task_id, run__owner=owner, mailbox__owner=owner, run__kind="mail_agent"
    )


def verify_version(task, version):
    if str(task.version) != str(version):
        raise ValidationError("任务版本已变化，请刷新。")


def cancel_task(owner, task_id, version):
    with transaction.atomic():
        task = AgentTask.objects.select_for_update().get(pk=task_id, run__owner=owner)
        verify_version(task, version)
        if not AgentRun.objects.filter(
            pk=task.run_id, status__in=["pending", "running", "failed", "paused", "waiting_input"]
        ).update(status="cancelled"):
            raise ValidationError("本次处理已结束。")
        task.version += 1
        task.save(update_fields=["version", "updated_at"])
        record_event(task.run, "agent_cancelled", f"agent-cancelled:{task.id}")


def _resume_input(task, interrupts, operation, data):
    if not interrupts:
        return None
    pause = interrupts[0]
    if task.inputs and task.inputs[-1]["interrupt"] == pause.id:
        return Command(resume=len(task.inputs))
    pending = pause.value
    kind = pending["kind"]
    if operation not in {"respond", "continue"} or (kind == "pause") != (operation == "continue"):
        return None
    response = {"interrupt": pause.id, "kind": kind}
    if kind == "scope":
        if data.get("allow") not in {"yes", "no"}:
            raise ValidationError("请确认或拒绝本次范围修改。")
        response.update(allow=data["allow"] == "yes", filters=pending["filters"])
    elif kind == "question":
        answer = data.get("answer", "").strip()
        if not answer or len(answer) > 2000:
            raise ValidationError("补充信息须为 1 到 2000 字。")
        response.update(question=pending["question"], answer=answer)
    task.inputs.append(response)
    task.save(update_fields=["inputs", "updated_at"])
    return Command(resume=len(task.inputs))


def advance_task(owner, task_id, version, operation="start", data=None):
    if connection.in_atomic_block:
        raise ValidationError("请先提交任务。")
    task = get_task(owner, task_id)
    try:
        with run_lock(task.run_id):
            task = get_task(owner, task_id)
            verify_version(task, version)
            run = task.run
            allowed = {
                "start": {"pending"},
                "continue": {"paused", "running", "pending"},
                "respond": {"waiting_input"},
                "retry": {"failed"},
            }
            if run.status not in allowed.get(operation, set()):
                raise ValidationError("当前任务状态不允许该操作。")
            check_mailbox(task)
            check_task_model(task.provider, task.model_name)
            if task.graph_version != 1:
                raise ValidationError("任务版本不兼容，未重新执行。")
            budget = Budget(task)
            token = meter.set(budget)
            try:
                with open_checkpointer() as saver:
                    graph = build_graph(task, budget, saver)
                    config = {
                        "configurable": {"thread_id": str(run.thread_id)},
                        "recursion_limit": 120,
                    }
                    previous = graph.get_state(config)
                    payload = (
                        {"task_id": str(task.pk), "step": 0}
                        if not previous.values
                        else _resume_input(task, previous.interrupts, operation, data or {})
                    )
                    if not AgentRun.objects.filter(pk=run.pk, status=run.status).update(
                        status="running", last_error_code=""
                    ):
                        raise ValidationError("任务已取消。")
                    if payload is not None or (previous.next and not previous.interrupts):
                        graph.invoke(payload, config, durability="sync")
                    snapshot = graph.get_state(config)
                    if snapshot.interrupts:
                        pending = snapshot.interrupts[0].value
                        task.result = {"waiting": pending}
                        task.save(update_fields=["result"])
                        status = "paused" if pending["kind"] == "pause" else "waiting_input"
                    else:
                        status = snapshot.values["status"]
                    error = ""
            except ValidationError:
                if (
                    run.status != "running"
                    and not AgentRun.objects.filter(pk=run.pk, status="running").exists()
                ):
                    raise
                status, error = "failed", "invalid_input"
            except Exception as exc:
                status, error = "failed", type(exc).__name__
            finally:
                meter.reset(token)
            with transaction.atomic():
                # Keep the task/run lock order identical to cancellation.
                AgentTask.objects.select_for_update().get(pk=task.pk)
                if AgentRun.objects.filter(pk=run.pk, status="running").update(
                    status=status, last_error_code=error
                ):
                    task.version += 1
                    task.save(update_fields=["version", "updated_at"])
                    record_event(
                        run,
                        "agent_progress",
                        f"agent:{task.id}:{task.version}",
                        status=status,
                        error_code=error,
                    )
    except RunBusyError:
        raise ValidationError("任务正在运行，请稍后刷新。") from None
    return get_task(owner, task_id)


def user_action(owner, task_id, version, operation, data):
    """No graph invocation, only explicit human decisions on the displayed versions."""
    task = get_task(owner, task_id)
    try:
        with run_lock(task.run_id):
            task = get_task(owner, task_id)
            verify_version(task, version)
            if (
                task.run.status not in {"succeeded", "partial"}
                or task.result.get("reason") == "unsupported"
            ):
                raise ValidationError("请先完成任务。")
            if operation == "preference":
                try:
                    index = int(data.get("index", ""))
                    if index < 0:
                        raise ValueError
                    item = task.scope["preferences"][index]
                except (ValueError, IndexError, KeyError):
                    raise ValidationError("无效的偏好建议。") from None
                if item["evidence"] not in task.goal:
                    raise ValidationError("未找到偏好来源。")
                save_preference(
                    owner,
                    key=item["key"],
                    value=item["value"],
                    mailbox=task.mailbox,
                    expected_version=data.get("expected_version"),
                    source=f"agent:{task.id}:{index}",
                )
                return
            if operation == "refresh" and not task.approved_manifest:
                with transaction.atomic():
                    for row in task.actions.select_related("proposal"):
                        row.proposal_version = row.proposal.version
                        row.content_hash = row.proposal.content_hash
                        row.save(update_fields=["proposal_version", "content_hash"])
                    task.version += 1
                    task.save(update_fields=["version", "updated_at"])
                return
            if operation == "approve" and not task.approved_manifest:
                manifest = freeze_batch(task, owner, data.getlist("action_ids"))
                with transaction.atomic():
                    task.approved_manifest = manifest
                    task.version += 1
                    task.save(update_fields=["approved_manifest", "version", "updated_at"])
                    record_event(
                        task.run,
                        "agent_batch_confirmed",
                        f"agent-batch:{task.id}",
                        actor_id=owner.pk,
                        manifest=manifest,
                    )
            elif operation in {"execute", "stop_batch"} and task.approved_manifest:
                outstanding = task.actions.filter(
                    pk__in=[item["action_id"] for item in task.approved_manifest],
                    dispatched_at__isnull=True,
                )
                if not outstanding.exists():
                    return
                with transaction.atomic():
                    task.version += 1
                    task.save(update_fields=["version", "updated_at"])
                    if operation == "stop_batch":
                        task.run.status = AgentRun.Status.CANCELLED
                        task.run.save(update_fields=["status", "updated_at"])
                        record_event(
                            task.run,
                            "agent_batch_stopped",
                            f"agent-batch-stop:{task.pk}",
                            actor_id=owner.pk,
                        )
                        return
            else:
                raise ValidationError("请核对并确认待执行版本。")
            dispatch_batch(task, owner)
    except RunBusyError:
        raise ValidationError("任务正在处理。") from None
