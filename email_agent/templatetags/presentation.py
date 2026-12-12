"""仅负责展示名称和状态配色，业务状态及历史审批记录保持原样。"""

from django import template

register = template.Library()


@register.filter
def provider_label(value):
    from email_agent.intelligence.models import PROVIDER_LABELS

    return PROVIDER_LABELS.get(value, value)


@register.filter
def review_label(value):
    return {
        "pending": "待审核",
        "approved": "已确认",
        "rejected": "未执行",
        "cancelled": "未执行",
    }.get(value, value)


@register.filter
def status_tone(value):
    if value in {"succeeded", "completed", "connected", "done", "accepted"}:
        return "success"
    if value in {"failed", "reconnect_required"}:
        return "danger"
    if value in {
        "pending",
        "waiting_input",
        "paused",
        "waiting_review",
        "preview",
        "ready",
        "unknown",
        "partial",
        "blocked",
    }:
        return "warning"
    if value in {"approved", "running", "processing", "dispatching"}:
        return "info"
    return "neutral"


@register.filter
def agent_tool_label(name):
    return {
        "search_emails": "检索邮件",
        "read_email": "阅读正文",
        "read_thread": "阅读会话",
        "analyze_email": "分析邮件",
        "list_tasks": "查询待办",
        "propose_reply": "起草回复",
        "propose_email": "起草新邮件",
        "propose_task": "准备待办建议",
    }.get(name, "未授权操作")


@register.filter
def agent_call_label(status):
    return {
        "running": "尚未完成",
        "succeeded": "已完成",
        "failed": "未完成",
        "denied": "已拒绝",
    }.get(status, status)
