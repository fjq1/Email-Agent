"""Only explicitly requested analysis invokes a second model."""

from django.core.exceptions import ValidationError

from email_agent.services.analysis import analyze_message

from .mailbox import resolve


def analyze_email(task, args, budget):
    msg = resolve(task, args.ref, body=True)
    result = analyze_message(
        msg.pk,
        task.run.owner,
        provider=task.provider,
        expected_digest=task.context["refs"][args.ref]["digest"],
        timezone_name=task.timezone_name,
        preferences=task.preference_snapshot,
        processing_options={
            **task.scope["options"],
            "instruction": task.goal,
            "action": "draft_replies"
            if "reply" in task.scope["capabilities"]
            else "extract_tasks"
            if "task" in task.scope["capabilities"]
            else "summarize",
        },
    )
    if result.run.status != "succeeded":
        raise ValidationError(result.error_message or "邮件分析未完成。")
    task.context.setdefault("analyses", {})[args.ref] = str(result.pk)
    return {
        "ref": args.ref,
        "summary": result.payload["summary"],
        "tasks": [
            {"index": row.item_index, "title": row.details["title"]}
            for row in result.task_sources.all()
        ],
        "has_reply": bool(result.payload.get("reply_draft")),
    }
