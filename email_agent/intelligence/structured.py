"""Common structured model protocol with optional request-local accounting."""

import json
from contextvars import ContextVar

from langchain_core.messages import HumanMessage, SystemMessage

from .models import get_chat_model, mail_model_extra_body

meter = ContextVar("model_meter", default=None)


def count_usage(raw, totals):
    usage = getattr(raw, "usage_metadata", None) or {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        totals[key] = totals.get(key, 0) + usage.get(key, 0)
    if tracker := meter.get():
        tracker.record_usage(usage)


def invoke(provider, schema, prompt, data, *, usage=None, feedback=""):
    if tracker := meter.get():
        tracker.reserve_model()
    model = get_chat_model(provider, extra_body=mail_model_extra_body(provider))
    messages = [
        SystemMessage(
            content=prompt
            + "\nJSON Schema:\n"
            + json.dumps(schema.model_json_schema(), ensure_ascii=False)
        ),
        HumanMessage(content=json.dumps(data, ensure_ascii=False)),
    ]
    if feedback:
        messages.append(SystemMessage(content=feedback))
    response = model.with_structured_output(schema, method="json_mode", include_raw=True).invoke(
        messages
    )
    totals = {} if usage is None else usage
    count_usage(response["raw"], totals)
    if response.get("parsed") is None or response.get("parsing_error"):
        raise InvalidOutput("模型响应格式错误")
    return response["parsed"], totals


class InvalidOutput(ValueError):
    pass
