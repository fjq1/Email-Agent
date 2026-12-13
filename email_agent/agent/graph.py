"""Only the wait node accepts a user response. Tools never resume review graphs."""

from django.core.exceptions import ValidationError
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError as SchemaError

from email_agent.intelligence.structured import InvalidOutput

from . import nodes
from .policy import MAX_CALLS, MAX_MODELS, PauseTask, ScopeRequired, StopTask
from .state import Decision, State
from .tools import already_handled, definitions, dispatch
from .tools.evidence import citations


def build_graph(task, budget, saver):
    def finish(result, status="succeeded"):
        task.result = result
        task.save(update_fields=["result", "updated_at"])
        return {"route": "done", "status": status, "pending": {}, "wait": {}}

    def partial(reason="budget", error=""):
        sources = []
        if reason == "unverified":
            # Show real excerpts, never the rejected model response.
            try:
                sources = list(citations(task, [], excerpts=True).values())
            except ValidationError:
                sources = []
        return finish(
            {
                "answer": "已达到本次处理限制，请查看已找到的邮件和建议。"
                if reason == "budget"
                else (
                    "总结未通过校验。以下仅展示已核对的邮件原文片段。"
                    if sources
                    else "回答未通过校验，请核对处理记录和已找到的邮件。"
                ),
                "validation_error": error,
                "reason": reason,
                "sources": sources,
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
        return {"route": "decide", "progress": nodes.progress(task)}

    def decide(state):
        if task.usage.get("models", 0) >= MAX_MODELS:
            return partial()
        try:
            final_only = (
                task.usage.get("models", 0) >= MAX_MODELS - 1
                or task.usage.get("tools", 0) >= MAX_CALLS
                or state.get("stalled", 0) >= 3
            )
            decision = nodes.decide(task, {**state, "final_only": final_only}, budget)
            if final_only and decision["kind"] != "answer":
                return partial()
            if decision["kind"] == "tool":
                if len(nodes.encode(decision)) > 30000:
                    raise ValidationError("参数过长。")
                name = decision["name"]
                if already_handled(task, decision, state.get("progress", {})):
                    return {
                        "route": "decide",
                        "last": {},
                        "stalled": state.get("stalled", 0) + 1,
                        "feedback": f"{name} 的相同请求已成功，请使用已有结果，继续其他要求或结束。",
                    }
                return {
                    "route": "execute",
                    "pending": decision,
                    "feedback": "",
                    "correcting": False,
                }
            parsed = Decision.model_validate(decision)
            if parsed.kind == "ask" and parsed.text:
                return wait("question", parsed.text[:500], "decide")
            if parsed.kind != "answer":
                raise ValidationError("请提供有效问题。")
            result = nodes.checked_answer(task, parsed)
            if final_only:
                result["reason"] = "stalled" if state.get("stalled", 0) >= 3 else "budget"
                result["uncertainties"].append(
                    "已停止进一步调用工具，请核对以下处理范围和已完成事项。"
                )
                return finish(result, "partial")
            return finish(result)
        except (SchemaError, InvalidOutput, ValidationError) as exc:
            reason = "请按 Schema 返回一个有效 JSON 对象，sources 为证据编号字符串数组。"
            if isinstance(exc, ValidationError):
                reason = exc.messages[0]
            elif isinstance(exc, SchemaError):
                error = exc.errors(include_input=False)[0]
                reason += f" 错误字段 {str(error['loc'])[:80]} ({error['type']})"
            if (
                task.usage.get("models", 0) >= MAX_MODELS
                or state.get("correcting")
                or state.get("feedback") == "retry"
            ):
                return partial("unverified", reason)
            return {
                "route": "decide",
                "correcting": True,
                "feedback": reason,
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
        progress = nodes.progress(task)
        stalled = state.get("stalled", 0) + 1 if progress == state.get("progress") else 0
        return {
            "route": "decide",
            "step": step,
            "pending": {},
            "last": last,
            "progress": progress,
            "stalled": stalled,
            "feedback": "本次没有新增结果，请只处理剩余要求或直接总结。" if stalled else "",
        }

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
        return {
            "route": after,
            "wait": {},
            **({"stalled": 0} if pending["kind"] != "pause" else {}),
        }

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
