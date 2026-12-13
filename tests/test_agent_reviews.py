import uuid

import pytest
from django.core.exceptions import ValidationError
from django.http import QueryDict
from test_reviews import edit_data

from email_agent.agent.policy import Budget, Scope
from email_agent.agent.tools import dispatch
from email_agent.models import ActionExecution, ActionProposal, TaskItem
from email_agent.services.agent_runtime import create_task, user_action
from email_agent.services.preferences import save_preference
from email_agent.services.reviews import save_proposal

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("checkpoints"),
]


def test_agent_review_links_and_batch(owner, mailbox, review_message, review_mail_api, client):
    mailbox.can_send = True
    mailbox.save()
    save_preference(owner, key="signature", value="Regards, Me")
    task, _ = create_task(
        owner, mailbox=mailbox, submission_key=uuid.uuid4(), instruction="回复并创建待办"
    )
    task.scope = Scope(capabilities=["mail", "reply", "task"]).model_dump(mode="json")
    task.context = {
        "refs": {"mail_1": {"id": str(review_message.id)}},
    }
    task.save()
    budget = Budget(task)
    dispatch(task, budget, "read", "read_emails", {"refs": ["mail_1"]})
    for _ in range(2):
        reply = dispatch(
            task,
            budget,
            "a",
            "propose_reply",
            {"ref": "mail_1", "sources": ["mail_1_p1"], "subject": "Re: 项目", "body": "收到。"},
        )
        assert reply["review"] == "pending"
    dispatch(
        task,
        budget,
        "b",
        "propose_task",
        {
            "ref": "mail_1",
            "sources": ["mail_1_p1"],
            "title": "提交季度报告",
            "description": "准备并提交报告。",
        },
    )
    assert task.actions.count() == 2 and not TaskItem.objects.exists() and not review_mail_api[0]
    task.run.status = "succeeded"
    task.run.save()
    client.force_login(owner)
    page = client.get(f"/agent/tasks/{task.id}/")
    assert "确认并执行所选版本" in page.content.decode()
    proposal = ActionProposal.objects.get(kind="send_reply")
    assert proposal.content["body"] == "收到。\n\nRegards, Me"
    assert proposal.analysis.run.kind == "agent_finding"
    assert "Agent 建议依据" in client.get(f"/analyses/{proposal.analysis_id}/").content.decode()
    save_proposal(proposal.id, owner, edit_data(proposal, body="updated"))
    data = QueryDict(mutable=True)
    data.setlist("action_ids", list(task.actions.values_list("pk", flat=True)))
    with pytest.raises(ValidationError):
        user_action(owner, task.id, 1, "approve", data)
    user_action(owner, task.id, 1, "refresh", data)
    user_action(owner, task.id, 2, "approve", data)
    user_action(owner, task.id, 3, "execute", data)
    assert (
        len(review_mail_api[0]) == 1
        and TaskItem.objects.count() == 1
        and ActionExecution.objects.count() == 2
    )


def test_agent_compose_only_explicit_addresses(owner, mailbox):
    task, _ = create_task(
        owner,
        mailbox=mailbox,
        submission_key=uuid.uuid4(),
        instruction="请分别给 test@example.org 和 copy@example.org 写信讨论项目",
    )
    task.scope = Scope(capabilities=["compose"]).model_dump(mode="json")
    task.save()
    budget = Budget(task)

    bad = dispatch(
        task,
        budget,
        "a",
        "propose_email",
        {"to": ["bad@example.org"], "subject": "Subject", "body": "Text"},
    )
    assert "error" in bad and not task.actions.exists()
    draft = {"to": ["test@example.org"], "subject": "Subject", "body": "Text"}
    first = dispatch(task, budget, "b", "propose_email", draft)
    assert dispatch(task, budget, "b", "propose_email", draft) == first
    reused = dispatch(task, budget, "c", "propose_email", draft)
    assert reused["reused"] and reused["proposal_ref"] == first["proposal_ref"]
    for key, changes in [("d", {"to": ["copy@example.org"]}), ("e", {"subject": "Other"})]:
        other = dispatch(task, budget, key, "propose_email", {**draft, **changes})
        assert not other["reused"] and other["proposal_ref"] != first["proposal_ref"]
    assert task.actions.count() == 3
    assert not ActionExecution.objects.exists()


@pytest.mark.parametrize("resume", [False, True])
def test_interrupted_batch_can_stop_or_continue(
    owner, mailbox, review_message, review_mail_api, monkeypatch, client, resume
):
    from email_agent.services import batches

    mailbox.can_send = True
    mailbox.save()
    task, _ = create_task(
        owner, mailbox=mailbox, submission_key=uuid.uuid4(), instruction="待办和回复"
    )
    task.scope = Scope(capabilities=["mail", "reply", "task"]).model_dump(mode="json")
    task.context = {
        "refs": {"mail_1": {"id": str(review_message.id)}},
    }
    task.save()
    budget = Budget(task)
    dispatch(task, budget, "1", "read_emails", {"refs": ["mail_1"]})
    dispatch(
        task,
        budget,
        "2",
        "propose_task",
        {
            "ref": "mail_1",
            "sources": ["mail_1_p1"],
            "title": "提交季度报告",
            "description": "准备并提交报告。",
        },
    )
    dispatch(
        task,
        budget,
        "3",
        "propose_reply",
        {"ref": "mail_1", "sources": ["mail_1_p1"], "subject": "Re: 项目", "body": "收到。"},
    )
    task.run.status = "succeeded"
    task.run.save()
    client.force_login(owner)
    url = f"/agent/tasks/{task.pk}/"
    original = batches.decide_proposal

    def interrupted(*args):
        if TaskItem.objects.exists():
            raise SystemExit()
        return original(*args)

    data = QueryDict(mutable=True)
    data.setlist("action_ids", list(task.actions.values_list("pk", flat=True)))
    with monkeypatch.context() as patch, pytest.raises(SystemExit):
        patch.setattr(batches, "decide_proposal", interrupted)
        user_action(owner, task.pk, 1, "approve", data)
    assert "停止剩余批次" in client.get(url).content.decode()
    if resume:
        client.post(url + "execute/", {"version": 2})
        assert len(review_mail_api[0]) == 1 and TaskItem.objects.count() == 1
        assert task.actions.filter(dispatched_at__isnull=False).count() == 2
        return
    client.post(url + "stop_batch/", {"version": 2})
    client.post(url + "execute/", {"version": 3})
    task.refresh_from_db()
    assert (
        task.run.status == "cancelled" and not review_mail_api[0] and TaskItem.objects.count() == 1
    )
    assert "停止剩余批次" not in client.get(url).content.decode()


@pytest.mark.usefixtures("review_mail_api")
def test_tasks_use_message_passage_and_ordinal_across_runs(owner, mailbox, review_message):
    from email_agent.services.reviews import decide_proposal

    def start():
        task, _ = create_task(
            owner, mailbox=mailbox, submission_key=uuid.uuid4(), instruction="提取待办"
        )
        task.scope = Scope(capabilities=["mail", "task"]).model_dump(mode="json")
        task.context = {"refs": {"mail_1": {"id": str(review_message.id)}}}
        task.save()
        result = dispatch(task, Budget(task), "1", "read_emails", {"refs": ["mail_1"]})
        assert result["messages"][0]["read"]
        return task

    task = start()
    args = dict(ref="mail_1", sources=["mail_1_p1"], title="处理报告", description="提交季度报告")
    first = dispatch(task, Budget(task), "2", "propose_task", args)
    repeated = dispatch(
        task, Budget(task), "3", "propose_task", {**args, "title": "提交报告", "owner": "收件人"}
    )
    assert repeated["reused"] and repeated["proposal_ref"] == first["proposal_ref"]
    second = dispatch(
        task,
        Budget(task),
        "4",
        "propose_task",
        {**args, "item_number": 2, "description": "回复确认"},
    )
    assert second["proposal_ref"] != first["proposal_ref"] and task.actions.count() == 2
    proposal = task.actions.first().proposal
    decide_proposal(proposal.pk, owner, proposal.version, "approve")
    TaskItem.objects.update(status="cancelled")
    again = start()
    result = dispatch(again, Budget(again), "2", "propose_task", {**args, "title": "再次改写"})
    assert result["already_created"] and result["status"] == "cancelled"
    assert not again.actions.exists() and TaskItem.objects.get().status == "cancelled"
