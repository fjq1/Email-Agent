import uuid

import pytest
from django.core.exceptions import ValidationError

from email_agent.models import AgentTask
from email_agent.services.agent_runtime import create_task

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("checkpoints")]


def test_submission_and_freeze(owner, mailbox, settings, django_user_model):
    args = dict(instruction="查邮件", submission_key=uuid.uuid4(), mailbox=mailbox)
    task, created = create_task(owner, **args)
    assert created and task.run.kind == "mail_agent"
    settings.MAIL_ANALYSIS_PROVIDER = "other"
    assert create_task(owner, **args) == (task, False)
    assert AgentTask.objects.get().provider != "other"
    with pytest.raises(ValidationError):
        create_task(django_user_model.objects.create_user(username="other"), **args)


def test_concurrent_advancement_is_rejected(owner, mailbox):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    from email_agent.services.agent_runtime import advance_task
    from email_agent.workflows.locking import run_lock

    task, _ = create_task(owner, mailbox=mailbox, instruction="查询", submission_key=uuid.uuid4())

    def competing_request():
        try:
            return advance_task(owner, task.id, 1)
        finally:
            connections.close_all()

    with run_lock(task.run_id), ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(ValidationError, match="正在运行"):
            pool.submit(competing_request).result(timeout=10)
    task.refresh_from_db()
    assert task.version == 1 and task.run.status == "pending" and not task.calls.exists()


def test_agent_preference_requires_confirmation_and_matches_version(
    owner, mailbox, monkeypatch, client
):
    from email_agent.agent import nodes
    from email_agent.agent.policy import Scope
    from email_agent.models import UserPreference
    from email_agent.services.agent_runtime import advance_task

    instruction = "记住以后使用英文回复"
    task, _ = create_task(
        owner, mailbox=mailbox, instruction=instruction, submission_key=uuid.uuid4()
    )
    suggestion = {"key": "reply_language", "value": "en", "evidence": instruction}
    monkeypatch.setattr(nodes, "invoke", lambda *a: (Scope(preferences=[suggestion]), {}))
    task = advance_task(owner, task.id, 1)
    client.force_login(owner)
    url = f"/agent/tasks/{task.id}/"
    assert "确认保存此邮箱偏好" in client.get(url).content.decode()
    assert not UserPreference.objects.exists()
    data = {"version": task.version, "expected_version": "0", "index": "0", "value": "zh"}
    for _ in range(2):
        client.post(url + "preference/", data)
    item = UserPreference.objects.get()
    assert item.value == "en" and item.mailbox == mailbox and item.version == 1
