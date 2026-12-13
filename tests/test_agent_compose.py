"""Agent 起草、对话修改、审批与用户偏好。"""

import base64
import json
import uuid
from copy import deepcopy

import httpx
import httpx2
import openai
import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from email_agent.models import (
    ActionExecution,
    AgentTask,
    AnalysisResult,
    DraftTurn,
    UserPreference,
)
from email_agent.providers.gmail import GmailProvider
from email_agent.providers.outlook import OutlookProvider
from email_agent.services.preferences import (
    change_preference,
    effective_preferences,
    save_preference,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("checkpoints")]


@pytest.fixture
def model_api(monkeypatch, settings):
    settings.MAIL_ANALYSIS_PROVIDER = "bailian"
    settings.MAIL_ANALYSIS_EXTRA_BODY = {}
    settings.MODEL_PROVIDERS = deepcopy(settings.MODEL_PROVIDERS)
    settings.MODEL_PROVIDERS["bailian"]["api_key"] = "test-agent-model-key"
    settings.AGENT_JSON_PROVIDERS = ["bailian", "openai", "deepseek"]
    captured = []
    outputs = []

    def respond(request):
        payload = json.loads(request.content)
        messages = payload.get("messages") or payload["input"]
        content = messages[1]["content"]
        if isinstance(content, list):
            content = content[0]["text"]
        value = json.loads(content)
        value["_model_request"] = {
            "host": request.url.host,
            "model": payload["model"],
            "enable_thinking": payload.get("enable_thinking"),
        }
        captured.append(value)
        result = outputs.pop(0)
        if request.url.path.endswith("/responses"):
            return httpx2.Response(
                200,
                json={
                    "id": "resp_agent_test",
                    "object": "response",
                    "created_at": 1,
                    "model": payload["model"],
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg_agent_test",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(result),
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "parallel_tool_calls": True,
                    "tool_choice": "auto",
                    "tools": [],
                },
            )
        return httpx2.Response(
            200,
            json={
                "id": "chat-agent-test",
                "object": "chat.completion",
                "created": 1,
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(result, ensure_ascii=False),
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 100, "total_tokens": 200},
            },
        )

    original = openai.OpenAI
    with httpx2.Client(transport=httpx2.MockTransport(respond)) as client:
        monkeypatch.setattr(
            openai, "OpenAI", lambda **options: original(**{**options, "http_client": client})
        )

        yield captured, outputs


@pytest.fixture
def mail_api(mail_http, monkeypatch):
    calls = []
    for provider in (GmailProvider, OutlookProvider):
        monkeypatch.setattr(
            provider, "access_token", lambda self, saved, **options: ("test-access", saved)
        )

    def respond(request):
        calls.append(request)
        assert request.method == "POST"
        if request.url.host == "graph.microsoft.com":
            return httpx.Response(202, json={})
        return httpx.Response(200, json={"id": "new-mail", "threadId": "new-thread"})

    mail_http(respond)
    return calls


def test_preference_confirmation_scope_edit_disable_delete(client, owner, mailbox):
    client.force_login(owner)
    assert not UserPreference.objects.exists()
    assert client.get(reverse("preferences")).status_code == 200
    assert not UserPreference.objects.exists()
    response = client.post(
        reverse("preferences"),
        {"key": "timezone_name", "value": "Asia/Shanghai", "mailbox": "", "version": 0},
        follow=True,
    )
    assert response.status_code == 200
    scoped = save_preference(owner, key="timezone_name", value="America/New_York", mailbox=mailbox)
    assert effective_preferences(owner, mailbox)["timezone_name"]["value"] == "America/New_York"
    response = client.post(
        reverse("preference_edit", args=[scoped.id]),
        {"value": "Europe/London", "version": 1},
        follow=True,
    )
    assert response.status_code == 200
    scoped.refresh_from_db()
    assert scoped.value == "Europe/London"
    change_preference(scoped.id, owner, scoped.version, "toggle")
    assert effective_preferences(owner, mailbox)["timezone_name"]["value"] == "Asia/Shanghai"
    scoped.refresh_from_db()
    assert (
        client.post(
            reverse("preference_action", args=[scoped.id]),
            {"version": scoped.version, "operation": "delete"},
        ).status_code
        == 302
    )
    assert not UserPreference.objects.filter(pk=scoped.id).exists()


def test_provider_selector_saves_per_user_and_rejects_missing_configuration(
    client, owner, mailbox, model_api, settings, django_user_model
):
    """仅保存明确的平台选择；不探测模型接口，不泄漏密钥，也不接受邮箱级平台。"""
    from email_agent.services.model_selection import selected_provider

    settings.MODEL_PROVIDERS["deepseek"]["api_key"] = "test-deepseek-selector"
    settings.MODEL_PROVIDERS["openai"]["api_key"] = ""
    client.force_login(owner)
    page = client.get(reverse("agent"))
    assert not UserPreference.objects.exists()
    options = page.context["model_selector"]["options"]
    assert len(options) == 3 and not options[2]["configured"]
    for config in settings.MODEL_PROVIDERS.values():
        assert config["model"] in page.content.decode()
        if config["api_key"]:
            assert config["api_key"] not in page.content.decode()
    response = client.post(
        reverse("model_provider_switch"),
        {"provider": "deepseek", "version": 0, "next": reverse("agent")},
        follow=True,
    )
    assert response.status_code == 200 and selected_provider(owner) == "deepseek"
    assert "model_provider" not in effective_preferences(owner, mailbox)
    other = django_user_model.objects.create_user(username="other-model-user")
    assert selected_provider(other) == "bailian"
    for provider, version in [("openai", 1), ("unknown", 1), ("bailian", 0)]:
        client.post(reverse("model_provider_switch"), {"provider": provider, "version": version})
        assert selected_provider(owner) == "deepseek"
    with pytest.raises(ValidationError, match="全局"):
        save_preference(owner, key="model_provider", value="deepseek", mailbox=mailbox)
    response = client.post(
        reverse("model_provider_switch"),
        {"provider": "bailian", "version": 1, "next": "https://external.example/"},
    )
    assert response.url == reverse("agent")
    assert selected_provider(owner) == "bailian" and not model_api[0]


@pytest.mark.parametrize(
    "provider,model_provider,receipt",
    [
        ("gmail", "bailian", {}),
        ("outlook", "deepseek", {"items": [{"text": "已准备草稿，请审核。", "sources": []}]}),
        ("gmail", "openai", {"items": [{"text": "已准备草稿，请审核。", "sources": ["draft_1"]}]}),
    ],
)
def test_agent_compose_conversation_then_explicit_send(
    client,
    owner,
    mailbox,
    model_api,
    mail_api,
    provider,
    model_provider,
    receipt,
    django_user_model,
    settings,
):
    """双平台写信主流程：两轮修改、错误不覆盖、最后明确确认才发送。"""
    from email import policy
    from email.parser import BytesParser

    from email_agent.services.reviews import decide_proposal

    mailbox.provider, mailbox.can_send = provider, True
    mailbox.save()
    settings.MODEL_PROVIDERS[model_provider]["api_key"] = "test-selected-provider"
    settings.MAIL_ANALYSIS_EXTRA_BODY = {"enable_thinking": False}
    save_preference(owner, key="model_provider", value=model_provider)
    save_preference(owner, key="signature", value="测试签名")
    model_api[1].extend(
        [
            {"capabilities": ["compose"]},
            {
                "kind": "tool",
                "name": "propose_email",
                "arguments": {
                    "to": ["recipient@example.com"],
                    "subject": "项目讨论邀请",
                    "body": "你好，希望与你讨论项目。",
                },
            },
            {"kind": "answer", **receipt},
            {
                "subject": "项目讨论邀请",
                "body": "你好，方便时一起讨论项目吗？",
                "summary": "语气更友好。",
            },
            {
                "subject": "下周项目讨论",
                "body": "你好，方便时一起讨论项目吗？时间可安排在下周。",
                "cc": ["copy@example.com"],
                "summary": "补充时间并增加抄送。",
            },
            {
                "subject": "不应覆盖",
                "body": "不应覆盖",
                "to": ["invented@example.com"],
                "summary": "错误的收件人。",
            },
        ]
    )
    client.force_login(owner)
    data = {
        "mailbox": mailbox.id,
        "instruction": "向 recipient@example.com 发一封邮件，邀请讨论项目。",
        "submission_key": uuid.uuid4(),
    }
    response = client.post(reverse("agent"), data, follow=True)
    assert response.status_code == 200
    task = AgentTask.objects.get()
    assert task.provider == model_provider
    assert task.model_name == settings.MODEL_PROVIDERS[model_provider]["model"]
    proposal = task.actions.get().proposal
    html = response.content.decode()
    review_url = reverse("action_review", args=[proposal.id])
    assert f'href="{review_url}">查看与修改</a>' in html
    assert "1 封邮件草稿" in html and "已准备草稿，请审核。" not in html and "draft_1" not in html
    assert proposal.kind == "send_email" and proposal.analysis_id is None
    assert proposal.mailbox_id == mailbox.id and task.run.status == "succeeded"
    assert not AnalysisResult.objects.exists() and not mail_api
    assert client.post(reverse("agent"), data).status_code == 302
    assert len(model_api[0]) == 3
    page = client.get(review_url)
    assert "新邮件审核" in page.content.decode() and "让助理修改草稿" in page.content.decode()
    # 改变用户的新任务默认值，当前草稿的后续对话仍必须使用初稿平台。
    save_preference(owner, key="model_provider", value="bailian", expected_version=1)
    first = {"version": 1, "instruction": "再友好一些。", "request_id": uuid.uuid4()}
    assert (
        client.post(
            reverse("action_review_revise", args=[proposal.id]), first, follow=True
        ).status_code
        == 200
    )
    client.post(reverse("action_review_revise", args=[proposal.id]), first)
    assert len(model_api[0]) == 4
    client.post(
        reverse("action_review_revise", args=[proposal.id]),
        {
            "version": 2,
            "instruction": "补充可安排在下周，主题改为下周项目讨论，抄送 copy@example.com。",
            "request_id": uuid.uuid4(),
        },
        follow=True,
    )
    proposal.refresh_from_db()
    assert proposal.version == 3 and proposal.review_state == "pending"
    assert "方便时" in model_api[0][4]["current_draft"]["body"]
    assert model_api[0][4]["conversation"][-1]["instruction"] == "再友好一些。"
    assert "方便时" in model_api[0][4]["conversation"][-1]["draft"]["body"]
    assert "测试签名" not in str(model_api[0][4]["conversation"])
    assert proposal.content["body"].count("测试签名") == 1
    client.post(
        reverse("action_review_revise", args=[proposal.id]),
        {
            "version": 3,
            "instruction": "改一下语气。",
            "request_id": uuid.uuid4(),
        },
        follow=True,
    )
    proposal.refresh_from_db()
    assert proposal.version == 3 and proposal.content["subject"] == "下周项目讨论"
    assert DraftTurn.objects.filter(status="failed").count() == 1
    assert set(DraftTurn.objects.filter(status="succeeded").values_list("provider", flat=True)) == {
        model_provider
    }
    for captured in model_api[0]:
        request = captured["_model_request"]
        assert request["model"] == task.model_name
        assert request["host"] in settings.MODEL_PROVIDERS[model_provider]["base_url"]
        assert request["enable_thinking"] is (False if model_provider == "bailian" else None)
    assert not mail_api and not ActionExecution.objects.exists()
    with pytest.raises(ValidationError, match="过期"):
        decide_proposal(proposal.id, owner, 1, "approve")
    for _ in range(2):
        client.post(
            reverse("action_review_decide", args=[proposal.id]),
            {"version": 3, "decision": "approve"},
        )
    detail = client.get(reverse("agent_detail", args=[task.id]))
    assert detail.context["links"][0].execution.version == 3
    assert len(mail_api) == 1 and mail_api[0].method == "POST"
    payload = json.loads(mail_api[0].content)
    if provider == "gmail":
        mime = BytesParser(policy=policy.default).parsebytes(
            base64.urlsafe_b64decode(payload["raw"])
        )
        assert "In-Reply-To" not in mime and "References" not in mime and "threadId" not in payload
        assert mime["To"] == "recipient@example.com" and mime["Cc"] == "copy@example.com"
        assert "时间可安排在下周" in mime.get_content()
    else:
        assert mail_api[0].url.path == "/v1.0/me/sendMail"
        assert payload["message"]["body"]["content"] == proposal.content["body"]
        assert (
            payload["message"]["toRecipients"][0]["emailAddress"]["address"]
            == "recipient@example.com"
        )
    client.force_login(django_user_model.objects.create_user(username="other-drafter"))
    assert (
        client.post(reverse("action_review_revise", args=[proposal.id]), first).status_code == 404
    )
