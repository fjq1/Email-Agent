import uuid

import pytest
from django.core.exceptions import ValidationError

from email_agent.agent.policy import Budget, Scope, ScopeRequired
from email_agent.agent.tools import definitions, dispatch
from email_agent.models import EmailMessage
from email_agent.services import mailboxes
from email_agent.services.agent_runtime import create_task

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def task(owner, mailbox):
    task, _ = create_task(owner, mailbox=mailbox, instruction="查邮件", submission_key=uuid.uuid4())
    task.scope = Scope(capabilities=["mail"]).model_dump(mode="json")
    task.save()
    return task


@pytest.mark.parametrize("provider", ["gmail", "outlook"])
def test_tools_replay_scope_and_digest(task, monkeypatch, provider):
    task.mailbox.provider = provider
    task.mailbox.save()
    msg = EmailMessage.objects.create(
        mailbox=task.mailbox, provider_message_id="id", body_text="hello", body_loaded=True
    )
    requests = []

    def search(*args, **kwargs):
        requests.append(kwargs)
        return [msg], "secret-cursor"

    monkeypatch.setattr(mailboxes, "search_messages", search)
    monkeypatch.setattr(mailboxes, "read_message", lambda *args: msg)
    budget = Budget(task)
    for _ in range(2):
        page = dispatch(task, budget, "a", "search_emails", {})
        assert "secret-cursor" not in str(page)
    assert len(requests) == 1 and task.calls.count() == 1
    assert "owner" not in str(definitions(task))
    assert "error" in dispatch(task, budget, "b", "read_emails", {"refs": ["mail_2"]})
    assert dispatch(task, budget, "c", "read_emails", {"refs": ["mail_1"]})["messages"][0]["read"]
    assert task.usage["read"] == 1
    assert "propose_task" not in {entry["name"] for entry in definitions(task)}
    assert "error" in dispatch(
        task,
        budget,
        "no-task",
        "propose_task",
        {"ref": "mail_1", "title": "未授权", "description": "未授权", "sources": ["mail_1_p1"]},
    )
    assert "error" in dispatch(task, budget, "d", "search_emails", {"mailbox": "evil"})
    assert "error" in dispatch(task, budget, "e", "send_email", {})
    with pytest.raises(ScopeRequired):
        dispatch(task, budget, "f", "search_emails", {"folder": "all"})
    with pytest.raises(ValidationError):
        dispatch(task, budget, "a", "search_emails", {"sender": "changed"})
    assert len(requests) == 1


def test_thread_skips_out_of_scope_message_before_body_fetch(task, monkeypatch):
    task.scope["filters"].update(subject="updates", sender="a@example.org")
    sender = {"address": "a@example.org"}
    first = EmailMessage.objects.create(
        mailbox=task.mailbox,
        provider_message_id="m1",
        provider_thread_id="t1",
        subject="Updates",
        sender=sender,
        body_loaded=True,
    )
    other = EmailMessage.objects.create(
        mailbox=task.mailbox,
        provider_message_id="m2",
        provider_thread_id="t1",
        subject="Updates",
        sender={"address": "other@example.org"},
    )
    task.context = {"refs": {"mail_1": {"id": str(first.pk)}}}
    seen = []

    def thread(*a, **kw):
        assert kw["metadata_only"] and kw["folder"] == "inbox"
        return [first, other], ""

    def read(account, owner, pk):
        seen.append(pk)
        return first

    monkeypatch.setattr(mailboxes, "read_thread", thread)
    monkeypatch.setattr(mailboxes, "read_message", read)
    result = dispatch(task, Budget(task), "1", "read_thread", {"ref": "mail_1"})
    assert seen == [first.pk] and len(result["messages"]) == 1
    with pytest.raises(ScopeRequired):
        dispatch(task, Budget(task), "2", "search_emails", {"subject": "different"})


def test_search_reuses_page_size_and_stops_at_scan_limit(task, monkeypatch):
    from email_agent.agent.policy import MAX_SCAN

    sizes = []

    def search(*a, **kwargs):
        sizes.append(kwargs["page_size"])
        assert kwargs["cursor"] == ("" if len(sizes) == 1 else "opaque")
        return [], "opaque"

    monkeypatch.setattr(mailboxes, "search_messages", search)
    task.usage = {"scanned": MAX_SCAN - 2}
    budget = Budget(task)
    first = dispatch(task, budget, "a", "search_emails", {"limit": 3})
    second = dispatch(task, budget, "b", "search_emails", {"page": first["page"], "limit": 1})
    assert second["has_more"] and "page" not in second
    assert "error" in dispatch(task, budget, "c", "search_emails", {})
    assert sizes == [3, 3] and task.usage["scanned"] == MAX_SCAN


def test_batch_checks_all_ids_before_reading_and_rejects_stale_evidence(task, monkeypatch):
    from email_agent.agent.tools.evidence import citations

    msg = EmailMessage.objects.create(
        mailbox=task.mailbox, provider_message_id="m1", body_loaded=True, body_text="First\nSecond"
    )
    task.context = {"refs": {"mail_1": {"id": str(msg.pk)}}}
    reads = []

    def read(*args):
        reads.append(args)
        return msg

    monkeypatch.setattr(mailboxes, "read_message", read)
    budget = Budget(task)
    assert "error" in dispatch(task, budget, "1", "read_emails", {"refs": ["mail_1", "mail_8"]})
    assert not reads
    dispatch(task, budget, "2", "read_emails", {"refs": ["mail_1"]})
    key = "mail_1_p2"
    assert citations(task, [key])[key]["quote"] == "Second"
    with pytest.raises(ValidationError):
        citations(task, [key], ref="mail_2")
    msg.body_text = "Changed"
    msg.save()
    with pytest.raises(ValidationError):
        citations(task, [key])
