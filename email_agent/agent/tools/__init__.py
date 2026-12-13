"""The only callable tools. The model cannot supply task, owner, mailbox or URLs."""

import re
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction
from pydantic import ValidationError as SchemaError

from email_agent.models import AgentToolCall
from email_agent.providers.base import MailError
from email_agent.services.content import fingerprint

from ..policy import (
    MAX_CALLS,
    ReadEmails,
    Search,
    Tasks,
    Thread,
    check_mailbox,
)
from .drafting import Compose, Reply, Task, propose_email, propose_reply, propose_task
from .mailbox import list_tasks, read_emails, read_thread, search_emails


@dataclass(frozen=True)
class Tool:
    schema: type
    capability: str
    description: str
    handler: object


TOOLS = {
    "propose_reply": Tool(
        Reply,
        "reply",
        "提交已写好的回复、来源编号和证据编号供审核。收件人由程序确定。",
        propose_reply,
    ),
    "propose_email": Tool(
        Compose, "compose", "提交完整新邮件供审核，只能使用用户提供的地址。", propose_email
    ),
    "propose_task": Tool(
        Task,
        "task",
        "仅在用户要求查找或提取待办时，提交已读邮件中的单项待办和证据供审核。",
        propose_task,
    ),
    "search_emails": Tool(
        Search, "mail", "检索精简列表。使用关键词，page 用上次返回的分页引用。", search_emails
    ),
    "read_emails": Tool(
        ReadEmails, "mail", "批量读取已检索的邮件正文与证据编号，单封也用 refs 数组。", read_emails
    ),
    "read_thread": Tool(Thread, "mail", "阅读来源所在会话的相关邮件。", read_thread),
    "list_tasks": Tool(Tasks, "tasks", "查询当前邮箱相关的已有内部待办。", list_tasks),
}


def available(task, tool):
    capabilities = task.scope["capabilities"]
    if tool.capability == "task":
        # Recover an omitted extraction intent only from a user's explicit question,
        # never from message bodies, subjects or the model's own clarifications.
        if "mail" not in capabilities or not any(
            row.get("digest") for row in task.context.get("refs", {}).values()
        ):
            return False
        return "task" in capabilities or bool(
            re.search(
                r"(?:有没有|是否有|有无)\s*(?:需要处理的)?待办|\bany (?:to-?dos?|action items?)\b",
                task.goal,
                re.IGNORECASE,
            )
        )
    return tool.capability in capabilities


def definitions(task):
    return [
        {
            "name": name,
            "description": tool.description,
            "parameters": tool.schema.model_json_schema(),
        }
        for name, tool in TOOLS.items()
        if available(task, tool)
    ]


def already_handled(task, decision, progress):
    """Check fresh decisions only. Resume always replays the original step via dispatch."""
    name, arguments = decision["name"], decision["arguments"]
    if name == "propose_task" and "proposals" in progress:
        origin = Task.model_validate(arguments).origin
        return origin in progress["existing_tasks"] or any(
            row.get("origin") == origin for row in progress["proposals"].values()
        )
    if name == "read_emails":
        return set(ReadEmails.model_validate(arguments).refs).issubset(progress.get("read", []))
    return (
        name in {"propose_email", "propose_reply", "propose_task"}
        and task.calls.filter(
            status="succeeded", input_hash=fingerprint([name, arguments])
        ).exists()
    )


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
        with transaction.atomic():
            budget.account("tools", MAX_CALLS)
            call = AgentToolCall.objects.create(
                task=task, call_key=key, tool=name[:64], input_hash=digest
            )
    budget.call = call
    tool = TOOLS.get(name)
    try:
        if tool is None or not available(task, tool):
            raise ValidationError("本次任务未授权该工具。")
        args = tool.schema.model_validate(arguments)
        result = tool.handler(task, args, budget)
        call.status = "succeeded"
    except SchemaError as exc:
        error = exc.errors(include_input=False)[0]
        result = {
            "error": f"参数校验失败 {str(error['loc'])[:80]} ({error['type']})，请根据工具定义修正。"
        }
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
