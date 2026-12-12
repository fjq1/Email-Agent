"""Only the wait node accepts a user response. Tools never resume review graphs."""

from django.core.exceptions import ValidationError
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError as SchemaError

from email_agent.intelligence.structured import InvalidOutput

from . import nodes
from .policy import MAX_CALLS, MAX_MODELS, PauseTask, ScopeRequired, StopTask
from .state import Decision, State
from .tools import definitions, dispatch


def build_graph(task, budget, saver):
    def finish(result, status="succeeded"):
        task.result = result
        task.save(update_fields=["result", "updated_at"])
        return {"route": "done", "status": status, "pending": {}, "wait": {}}

    def partial(reason="budget"):
        return finish(
            {
                "answer": "已达到本次处理限制，请查看已找到的邮件和建议。"
                if reason == "budget"
                else "未取得可验证的完整答案，请核对已找到的邮件和建议。",
                "reason": reason,
                "sources": [],
            },
            "partial",
        )

    def wait(kind, question, after, **kwargs):
        return {
            "route": "wait",
            "wait": {"kind": kind, "question": question, "after": after, **kwargs},
        }

    def guard(node):
        def wrapped(state):
            try:
                budget.remaining()
                return node(state)
            except StopTask:
                return partial()
            except PauseTask:
                return wait("pause", "已保存本次进度，可继续处理。", node.__name__)

        return wrapped

    def initialize(state):
        if not task.scope:
            task.scope = nodes.initial_scope(task)
            task.save(update_fields=["scope"])
        if task.scope.get("refusal"):
            return finish({"answer": task.scope["refusal"], "reason": "unsupported"})
        if task.scope.get("question"):
            return wait("question", task.scope["question"], "initialize")
        if not task.scope["capabilities"] and task.scope["preferences"]:
            return finish({"answer": "已整理偏好建议，确认后才会保存。"})
        return {"route": "decide"}

    def decide(state):
        if task.usage.get("models", 0) >= MAX_MODELS:
            return partial()
        try:
            decision = nodes.decide(task, state, budget)
            if decision["kind"] == "tool":
                if len(nodes.encode(decision)) > 12000:
                    raise ValidationError("参数过长。")
                if task.usage.get("tools", 0) >= MAX_CALLS:
                    return partial()
                return {"route": "execute", "pending": decision, "feedback": ""}
            parsed = Decision.model_validate(decision)
            if parsed.kind == "ask" and parsed.text:
                return wait("question", parsed.text[:500], "decide")
            if parsed.kind != "answer":
                raise ValidationError("请提供有效问题。")
            return finish(nodes.checked_answer(task, parsed))
        except (SchemaError, InvalidOutput, ValidationError):
            if state.get("feedback") == "retry":
                return partial("unverified")
            return {
                "route": "decide",
                "feedback": "retry",
            }

    def execute(state):
        request = state["pending"]
        step = state.get("step", 0) + 1
        name = request["name"]
        try:
            dispatch(task, budget, str(step), name, request["arguments"])
        except ScopeRequired as change:
            return wait(
                "scope", "本次搜索希望更改范围，是否允许？", "execute", filters=change.filters
            )
        last = {}
        if name in {t["name"] for t in definitions(task)}:
            last = {
                "name": name,
                "args": request["arguments"],
                "id": request.get("id") or f"call_{step}",
            }
        return {"route": "decide", "step": step, "pending": {}, "last": last}

    def receive(state):
        pending = state["wait"]
        receipt = interrupt(pending)
        # The HTTP service persists and validates the decision before resuming.
        if receipt != len(task.inputs) or not task.inputs:
            raise ValidationError("补充信息已失效。")
        reply = task.inputs[-1]
        after = pending["after"]
        if pending["kind"] == "scope":
            if not reply["allow"]:
                key = state.get("step", 0) + 1
                task.calls.filter(call_key=str(key), status="running").update(
                    status="denied", result={"error": "用户拒绝扩大范围"}
                )
                return {
                    "route": "decide",
                    "step": key,
                    "wait": {},
                    "pending": {},
                    "last": {},
                    "feedback": "用户拒绝扩大范围。请使用已有信息，不得再次请求同样范围。",
                }
            task.scope["filters"] = pending["filters"]
            task.save(update_fields=["scope"])
        elif after == "initialize":
            task.scope = {}
            task.save(update_fields=["scope"])
        return {"route": after, "wait": {}}

    builder = StateGraph(State)
    builder.add_edge(START, "initialize")
    for name, fn in (
        ("initialize", guard(initialize)),
        ("decide", guard(decide)),
        ("execute", guard(execute)),
        ("wait", receive),
    ):
        builder.add_node(name, fn)
        builder.add_conditional_edges(
            name, lambda state: END if state["route"] == "done" else state["route"]
        )
    return builder.compile(checkpointer=saver)
