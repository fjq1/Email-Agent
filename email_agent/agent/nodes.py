"""Bounded observations are rebuilt from task-owned records on each decision."""

import json
from copy import deepcopy
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from email_agent.intelligence.models import get_chat_model, mail_model_extra_body
from email_agent.intelligence.structured import count_usage, invoke
from email_agent.services.preferences import validate_preference

from . import prompts
from .policy import MAX_TEXT, Scope
from .state import Decision
from .tools import definitions
from .tools.mailbox import body_data, resolve


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def initial_scope(task):
    parsed, _ = invoke(
        task.provider,
        Scope,
        prompts.SCOPE,
        {
            "instruction": task.instruction,
            "clarifications": [
                {"question": row["question"], "answer": row["answer"]}
                for row in task.inputs
                if "answer" in row
            ],
            "timezone": task.timezone_name,
            "current_time": task.created_at.astimezone(ZoneInfo(task.timezone_name)).isoformat(),
        },
    )
    for item in parsed.preferences:
        validate_preference(item.key, item.value)
        if item.evidence not in task.goal or (
            item.key == "signature" and item.value not in item.evidence
        ):
            raise ValidationError("偏好缺少用户原文。")
    return parsed.model_dump(mode="json")


def observations(task):
    remaining = MAX_TEXT
    data = []
    seen = set()
    for call in task.calls.exclude(status="running").order_by("-pk"):
        result = deepcopy(call.result)
        for row in result.get("messages", []):
            if row.get("read") and row["ref"] not in seen:
                msg = resolve(task, row["ref"], body=True)
                row.update(body_data(msg))
                seen.add(row["ref"])
                if len(row["body"]) > remaining:
                    row["body"] = row["body"][:remaining]
                    row["truncated"] = True
                remaining -= len(row["body"])
        entry = {"tool": call.tool, "result": result}
        if search := task.context.get("searches", {}).get(call.call_key):
            entry["search"] = search
        data.append(entry)
    return list(reversed(data))


def decide(task, state, budget):
    tools = definitions(task)
    history = observations(task)
    protocol = task.protocol == "native" and bool(tools)
    payload = {
        "instruction": task.instruction,
        "inputs": [{k: v for k, v in row.items() if k != "interrupt"} for row in task.inputs],
        "scope": {k: v for k, v in task.scope.items() if k != "preferences"},
        "usage": task.usage,
        "feedback": "上次回答未通过校验。请先调用授权工具取得结果，并附可逐字核对的引文。每次只输出一项有效调用或答案。"
        if state.get("feedback") == "retry"
        else state.get("feedback", ""),
        "current_mailbox": task.mailbox.email_address,
        "timezone": task.timezone_name,
        "start_time": task.created_at.isoformat(),
    }
    if not protocol:
        payload.update(tools=tools, observations=history)
        value, _ = invoke(task.provider, Decision, prompts.DECIDE, payload)
        return value.model_dump(mode="json")
    last = state.get("last")
    latest = history.pop() if history and last else None
    payload["observations"] = history
    messages = [
        SystemMessage(content=prompts.DECIDE + "\n" + encode(Decision.model_json_schema())),
        HumanMessage(content=encode(payload)),
    ]
    if latest:
        messages.extend(
            [
                AIMessage(content="", tool_calls=[last]),
                ToolMessage(content=encode(latest["result"]), tool_call_id=last["id"]),
            ]
        )
    budget.reserve_model()
    model = get_chat_model(task.provider, extra_body=mail_model_extra_body(task.provider))
    response = model.bind_tools(tools).invoke(messages)
    count_usage(response, {})
    if response.invalid_tool_calls or len(response.tool_calls) > 1:
        return {"kind": "invalid"}
    if response.tool_calls:
        call = response.tool_calls[0]
        return {
            "kind": "tool",
            "name": call["name"],
            "arguments": call["args"],
            "id": call.get("id"),
        }
    return Decision.model_validate_json(response.text).model_dump(mode="json")


def checked_answer(task, decision):
    completed = set(task.calls.filter(status="succeeded").values_list("tool", flat=True))
    for capability, tool in (
        ("mail", "search_emails"),
        ("tasks", "list_tasks"),
        ("compose", "propose_email"),
    ):
        if capability in task.scope["capabilities"] and tool not in completed:
            raise ValidationError("请求缺少已完成的工具结果。")
    refs = task.context.get("refs", {})
    if not decision.text or (refs and not decision.sources):
        raise ValidationError("请提供答案和已取得的逐字引文。")
    sources = []
    for citation in decision.sources:
        msg = resolve(task, citation.ref, body=citation.field == "body")
        values = {
            "subject": msg.subject,
            "snippet": msg.snippet[:300],
            "sender": msg.sender.get("address", ""),
            "body": body_data(msg)["body"],
        }
        if citation.quote not in values[citation.field]:
            raise ValidationError("证据无法在已读内容定位。")
        sources.append({**citation.model_dump(), "message_id": str(msg.pk), "subject": msg.subject})
    return {"answer": decision.text, "sources": sources, "uncertainties": decision.uncertainties}
