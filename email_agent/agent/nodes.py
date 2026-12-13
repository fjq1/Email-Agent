"""Bounded observations are rebuilt from task-owned records on each decision."""

import json
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from email_agent.intelligence.models import get_chat_model, mail_model_extra_body
from email_agent.intelligence.structured import count_usage, invoke
from email_agent.services.preferences import validate_preference

from . import prompts
from .policy import Scope
from .state import Decision
from .tools import definitions
from .tools.evidence import citations, observations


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


def decide(task, state, budget):
    tools = definitions(task)
    history = observations(task)
    protocol = task.protocol == "native" and bool(tools)
    payload = {
        "instruction": task.instruction,
        "inputs": [{k: v for k, v in row.items() if k != "interrupt"} for row in task.inputs],
        "scope": {k: v for k, v in task.scope.items() if k != "preferences"},
        "usage": task.usage,
        "feedback": state.get("feedback", ""),
        "style": {
            **{
                k: v["value"]
                for k, v in task.preference_snapshot.items()
                if k in {"reply_language", "reply_tone"}
            },
            **{k: v for k, v in task.scope["options"].items() if v},
        },
        "current_mailbox": task.mailbox.email_address,
        "timezone": task.timezone_name,
        "start_time": task.created_at.isoformat(),
    }
    if not protocol:
        payload.update(tools=tools, observations=history)
        value, _ = invoke(task.provider, Decision, prompts.DECIDE, payload)
        return value.model_dump(mode="json")
    last = state.get("last")
    latest = (
        history.pop()
        if history and last and last["name"] in {tool["name"] for tool in tools}
        else None
    )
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
    source_ids = decision.sources + [key for item in decision.items for key in item.sources]
    if not (decision.text or decision.items) or (task.context.get("refs") and not source_ids):
        raise ValidationError("请提供答案和 evidence 中的证据编号。")
    sources = citations(task, source_ids)
    items = [
        {"text": item.text, "sources": list(dict.fromkeys(item.sources))} for item in decision.items
    ]
    return {
        "answer": decision.text,
        "items": items,
        "sources": list(sources.values()),
        "uncertainties": decision.uncertainties,
    }
