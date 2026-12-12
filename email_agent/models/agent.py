"""Agent input, replay records and review links. Run status lives on AgentRun."""

import uuid

from django.db import models

from .mailboxes import MailboxAccount
from .operations import AgentRun, TimestampedModel
from .reviews import ActionProposal


class AgentTask(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.OneToOneField(AgentRun, related_name="agent_task", on_delete=models.PROTECT)
    mailbox = models.ForeignKey(MailboxAccount, on_delete=models.PROTECT)
    submission_key = models.UUIDField(unique=True)
    instruction = models.TextField()
    timezone_name = models.CharField(max_length=80)
    provider = models.CharField(max_length=16)
    model_name = models.CharField(max_length=200)
    protocol = models.CharField(max_length=16, default="native")
    graph_version = models.PositiveSmallIntegerField(default=1)
    preference_snapshot = models.JSONField(default=dict)
    scope = models.JSONField(default=dict)
    inputs = models.JSONField(default=list)
    result = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=1)
    approved_manifest = models.JSONField(default=list)
    # Internal references, opaque cursors and content hashes never enter prompts.
    context = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created_at"]

    @property
    def goal(self):
        return "\n".join(
            [self.instruction] + [row["answer"] for row in self.inputs if "answer" in row]
        )


class AgentToolCall(TimestampedModel):
    task = models.ForeignKey(AgentTask, on_delete=models.CASCADE, related_name="calls")
    call_key = models.CharField(max_length=80)
    tool = models.CharField(max_length=64)
    input_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default="running")
    result = models.JSONField(default=dict)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["task", "call_key"], name="unique_agent_tool_call")
        ]


class AgentTaskAction(models.Model):
    task = models.ForeignKey(AgentTask, on_delete=models.CASCADE, related_name="actions")
    call = models.ForeignKey(AgentToolCall, on_delete=models.PROTECT)
    proposal = models.ForeignKey(
        ActionProposal, on_delete=models.PROTECT, related_name="agent_links"
    )
    proposal_version = models.PositiveIntegerField()
    content_hash = models.CharField(max_length=64)
    reused = models.BooleanField(default=False)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    error_message = models.CharField(max_length=400, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["task", "proposal"], name="unique_agent_proposal")
        ]
