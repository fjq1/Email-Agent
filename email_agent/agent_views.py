"""No graph execution or mailbox calls on GET."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from email_agent.forms import AgentStartForm
from email_agent.models import AgentTask, EmailMessage, TaskItem, UserPreference
from email_agent.services import agent_runtime
from email_agent.services.preferences import display_preference


@login_required
@require_http_methods(["GET", "POST"])
@never_cache
def index(request):
    form = AgentStartForm(request.POST if request.method == "POST" else None, owner=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            task, created = agent_runtime.create_task(request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if created:
                try:
                    agent_runtime.advance_task(request.user, task.pk, task.version)
                except ValidationError as exc:
                    messages.error(request, "；".join(exc.messages))
            return redirect("agent_detail", task_id=task.pk)
    tasks = (
        AgentTask.objects.filter(run__owner=request.user, mailbox__owner=request.user)
        .select_related("run", "mailbox")
        .only("id", "mailbox__email_address", "run__status", "instruction", "created_at")[:20]
    )
    return render(request, "email_agent/agent.html", {"form": form, "tasks": tasks})


def owned(request, task_id):
    return get_object_or_404(
        AgentTask.objects.select_related("run", "mailbox"),
        pk=task_id,
        run__owner=request.user,
        mailbox__owner=request.user,
    )


@login_required
@require_GET
@never_cache
def detail(request, task_id):
    task = owned(request, task_id)
    links = list(
        task.actions.select_related("proposal")
        .filter(proposal__run__owner=request.user, proposal__mailbox=task.mailbox)
        .prefetch_related("proposal__executions")
    )
    dependencies = TaskItem.objects.filter(owner=request.user).in_bulk(
        [pk for row in links for pk in row.proposal.content.get("dependencies", [])]
    )
    by_id = {str(pk): item for pk, item in dependencies.items()}
    frozen = {e["action_id"]: e["version"] for e in task.approved_manifest}
    pending = False
    for row in links:
        proposal = row.proposal
        row.stale = (row.proposal_version, row.content_hash) != (
            proposal.version,
            proposal.content_hash,
        )
        row.selectable = not frozen and not row.stale and proposal.review_state == "pending"
        row.version = frozen.get(row.pk, proposal.version)
        row.execution = next(
            (e for e in proposal.executions.all() if e.version == row.version), None
        )
        pending |= row.pk in frozen and not row.dispatched_at
        row.dependencies = [
            by_id[pk] for pk in proposal.content.get("dependencies", []) if pk in by_id
        ]
    draft_count = sum(row.proposal.is_email for row in links)
    saved = {
        p.key: p for p in UserPreference.objects.filter(owner=request.user, mailbox=task.mailbox)
    }
    suggestions = []
    for i, item in enumerate(task.scope.get("preferences", [])):
        current = saved.get(item["key"])
        confirmed = (
            current
            and current.enabled
            and current.confirmation_source == f"agent:{task.id}:{i}"
            and current.value == item["value"]
        )
        suggestions.append(
            {
                **display_preference(item["key"], item["value"]),
                "evidence": item["evidence"],
                "index": i,
                "version": current.version if current else 0,
                "confirmed": confirmed,
            }
        )
    refs = task.context.get("refs", {})
    found = EmailMessage.objects.filter(
        mailbox=task.mailbox, pk__in=[v["id"] for v in refs.values()]
    ).only("pk", "subject", "received_at")
    return render(
        request,
        "email_agent/agent_detail.html",
        {
            "task": task,
            "answer_items": task.result.get("items", []),
            "run": task.run,
            "links": links,
            "draft_count": draft_count,
            "task_count": len(links) - draft_count,
            "suggestions": suggestions,
            "pending": pending and task.run.status in ("succeeded", "partial"),
            "finished": task.run.status in ("succeeded", "partial")
            and task.result.get("reason") != "unsupported",
            "can_cancel": task.run.status
            in ("pending", "running", "waiting_input", "paused", "failed"),
            "can_approve": any(row.selectable for row in links),
            "found": found,
            "calls": task.calls.only("tool", "status", "created_at", "result"),
            "analyses": task.context.get("analyses", {}).items(),
        },
    )


@login_required
@require_POST
@never_cache
def act(request, task_id, operation):
    task = owned(request, task_id)
    version = request.POST.get("version")
    try:
        if operation == "cancel":
            agent_runtime.cancel_task(request.user, task.pk, version)
        elif operation in {"continue", "respond", "retry"}:
            agent_runtime.advance_task(request.user, task.pk, version, operation, request.POST)
        elif operation in {"refresh", "approve", "execute", "stop_batch", "preference"}:
            agent_runtime.user_action(request.user, task.pk, version, operation, request.POST)
        else:
            raise Http404
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    return redirect("agent_detail", task_id=task.pk)
