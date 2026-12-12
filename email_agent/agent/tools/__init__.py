"""The only callable tools. The model cannot supply task, owner, mailbox or URLs."""

from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction
from pydantic import ValidationError as SchemaError

from email_agent.intelligence.drafting import ComposeRequest
from email_agent.models import AgentToolCall
from email_agent.providers.base import MailError
from email_agent.services.content import fingerprint

from ..policy import (
    MAX_CALLS,
    Reference,
    Search,
    StopTask,
    Tasks,
    Thread,
    check_mailbox,
)
from .analysis import analyze_email
from .drafting import Candidate, propose_email, propose_reply, propose_task
from .mailbox import list_tasks, read_email, read_thread, search_emails


@dataclass(frozen=True)
class Tool:
    schema: type
    capability: str
    description: str
    handler: object


TOOLS = {
    "propose_reply": Tool(
        Reference, "reply", "为已分析邮件准备本地待审核回复，不能发送。", propose_reply
    ),
    "propose_email": Tool(
        ComposeRequest, "compose", "使用用户明确提供的地址和要求起草待审核新邮件。", propose_email
    ),
    "propose_task": Tool(
        Candidate, "task", "选择已分析邮件的待办候选 index，提交审核。", propose_task
    ),
    "search_emails": Tool(
        Search, "mail", "检索精简列表。使用关键词，page 用上次返回的分页引用。", search_emails
    ),
    "read_email": Tool(Reference, "mail", "用当前任务的 mail_N 引用阅读正文。", read_email),
    "read_thread": Tool(Thread, "mail", "阅读来源所在会话的相关邮件。", read_thread),
    "analyze_email": Tool(
        Reference, "mail", "对已读邮件做证据分析，提取候选待办和回复建议。", analyze_email
    ),
    "list_tasks": Tool(Tasks, "tasks", "查询当前邮箱相关的已有内部待办。", list_tasks),
}


def definitions(task):
    return [
        {
            "name": name,
            "description": tool.description,
            "parameters": tool.schema.model_json_schema(),
        }
        for name, tool in TOOLS.items()
        if tool.capability in task.scope["capabilities"]
    ]


def dispatch(task, budget, key, name, arguments):
    check_mailbox(task)
    digest = fingerprint([name, arguments])
    call = task.calls.filter(call_key=key).first()
    if call:
        if call.input_hash != digest:
            raise ValidationError("重放参数不一致。")
        if call.status != "running":
            return call.result
    else:
        recent = list(task.calls.order_by("-pk").values_list("input_hash", flat=True)[:2])
        if recent == [digest, digest]:
            raise StopTask()
        with transaction.atomic():
            budget.account("tools", MAX_CALLS)
            call = AgentToolCall.objects.create(
                task=task, call_key=key, tool=name[:64], input_hash=digest
            )
    budget.call = call
    tool = TOOLS.get(name)
    try:
        if tool is None or tool.capability not in task.scope["capabilities"]:
            raise ValidationError("本次任务未授权该工具。")
        args = tool.schema.model_validate(arguments)
        result = tool.handler(task, args, budget)
        call.status = "succeeded"
    except SchemaError:
        result = {"error": "参数无效，请根据工具定义修正。"}
        call.status = "failed"
    except (MailError, ValidationError) as exc:
        result = {"error": exc.code if isinstance(exc, MailError) else " ".join(exc.messages)[:200]}
        call.status = "failed"
    with transaction.atomic():
        task.usage["read"] = sum(
            bool(v.get("digest")) for v in task.context.get("refs", {}).values()
        )
        task.save(update_fields=["context", "usage", "updated_at"])
        call.result = result
        call.save()
    return result
