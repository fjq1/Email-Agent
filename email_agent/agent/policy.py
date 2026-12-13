"""The model proposes searches. Only user input may establish or expand scope."""

from datetime import date
from time import monotonic
from typing import Literal

from django.conf import settings
from django.core.exceptions import ValidationError
from pydantic import Field

from email_agent.intelligence.filters import PreferenceSuggestion, ProcessingOptions, SearchFilters
from email_agent.intelligence.schemas import StructuredData
from email_agent.models import AgentRun, MailboxAccount
from email_agent.services.search import matches_metadata

MAX_MODELS = 16
MAX_CALLS = 20
MAX_READ = 10
MAX_SCAN = 30
MAX_TEXT = 48000


class Scope(StructuredData):
    filters: SearchFilters = Field(default_factory=SearchFilters)
    limit: int = Field(default=5, ge=1, le=MAX_READ)
    options: ProcessingOptions = Field(default_factory=ProcessingOptions)
    capabilities: list[Literal["mail", "tasks", "reply", "compose", "task"]] = Field(
        default_factory=list, max_length=5
    )
    preferences: list[PreferenceSuggestion] = Field(default_factory=list, max_length=4)
    question: str = Field(default="", max_length=500)
    refusal: str = Field(default="", max_length=500)


class Search(SearchFilters):
    folder: Literal["inbox", "sent", "all"] | None = None
    limit: int = Field(default=5, ge=1, le=10)
    clear_filters: list[
        Literal["sender", "recipient", "subject", "date_from", "date_to", "unread"]
    ] = Field(
        default_factory=list,
        max_length=6,
        description="要解除的限定条件，须先获用户同意。未指定的条件默认继承。",
    )
    page: str = Field(default="", max_length=40)


class Reference(StructuredData):
    ref: str = Field(pattern=r"^mail_[0-9]+$")


class ReadEmails(StructuredData):
    refs: list[str] = Field(
        min_length=1, max_length=MAX_READ, description="一次列出要阅读的所有 mail_N 引用"
    )


class Thread(Reference):
    page: str = Field(default="", max_length=40)


class Tasks(StructuredData):
    status: Literal["todo", "doing", "done", "blocked", "cancelled"] | None = None
    due_before: date | None = None
    limit: int = Field(default=5, ge=1, le=10)


class ScopeRequired(Exception):
    def __init__(self, filters):
        self.filters = filters


class StopTask(Exception):
    """Exhausted a cumulative budget."""


class PauseTask(Exception):
    """The request expired. No grant or cumulative budget resets on resume."""


class Budget:
    def __init__(self, task):
        self.task = task
        self.end = monotonic() + settings.AGENT_REQUEST_SECONDS

    def remaining(self):
        if AgentRun.objects.filter(pk=self.task.run_id, status="cancelled").exists():
            raise ValidationError("任务已取消。")
        seconds = self.end - monotonic()
        if seconds <= 0:
            raise PauseTask()
        return seconds

    def account(self, key, maximum, count=1):
        used = self.task.usage.get(key, 0)
        if used + count > maximum:
            raise StopTask()
        self.task.usage[key] = used + count
        self.task.save(update_fields=["usage"])

    def reserve_model(self):
        self.remaining()
        self.account("models", MAX_MODELS)

    def record_usage(self, usage):
        if not usage:
            self.task.usage["incomplete"] = True
        for name in ("input_tokens", "output_tokens", "total_tokens"):
            self.task.usage[name] = self.task.usage.get(name, 0) + usage.get(name, 0)
        self.task.save(update_fields=["usage"])


def check_mailbox(task):
    if not MailboxAccount.objects.filter(
        pk=task.mailbox_id, owner_id=task.run.owner_id, status="connected"
    ).exists():
        raise ValidationError("邮箱需要重新连接。")


def constrained_filters(task, search):
    boundary = task.scope["filters"]
    values = search.model_dump(mode="json", exclude={"page", "limit", "clear_filters"})
    expansion = {}
    for name in ("folder", "sender", "recipient", "subject", "date_from", "date_to", "unread"):
        rule = boundary.get(name)
        supplied = values[name]
        if name in search.clear_filters:
            if supplied not in (None, ""):
                raise ValidationError("不能同时设置与解除同一条件。")
            if rule not in (None, ""):
                expansion[name] = supplied
        elif supplied in (None, ""):
            values[name] = rule
        elif rule not in (None, "") and supplied != rule:
            if name == "folder" and rule == "all":
                continue
            if name == "date_from" and supplied >= rule:
                continue
            if name == "date_to" and supplied <= rule:
                continue
            expansion[name] = supplied
    if expansion:
        change = SearchFilters.model_validate({**boundary, **expansion}).model_dump(mode="json")
        if any(row.get("filters") == change and row.get("allow") is False for row in task.inputs):
            raise ValidationError("用户已拒绝这一范围。")
        raise ScopeRequired(change)
    return SearchFilters.model_validate(values).model_dump(mode="json")


def allowed(message, filters, zone):
    if not matches_metadata(message, filters, zone):
        return False
    if filters.get("subject") and filters["subject"].casefold() not in message.subject.casefold():
        return False
    for key, people in (
        ("sender", [message.sender]),
        ("recipient", message.to_recipients + message.cc_recipients),
    ):
        request = filters.get(key, "").casefold()
        if request and not any(
            (
                p.get("address", "").casefold() == request
                if "@" in request
                else request in (p.get("name", "") + " " + p.get("address", "")).casefold()
            )
            for p in people
        ):
            return False
    return True
