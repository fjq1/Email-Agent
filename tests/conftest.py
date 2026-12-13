"""测试使用真实 PostgreSQL 和持久化检查点。"""

import pytest
from cryptography.fernet import Fernet

from email_agent.workflows.checkpoints import initialize_checkpoints


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user(username="owner", password="test-password-only")


@pytest.fixture
def checkpoints(transactional_db):
    initialize_checkpoints()


@pytest.fixture
def oauth_settings(settings):
    """全部使用测试凭据，避免测试读取或调用用户的真实 OAuth 应用。"""
    settings.DEBUG = True
    settings.MAIL_TOKEN_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
    settings.MAIL_OAUTH_PROVIDERS = {
        name: {
            "client_id": f"test-{name}-client",
            "client_secret": f"test-{name}-secret",
            "redirect_uri": f"http://localhost:8000/mailboxes/oauth/{name}/callback/",
            "tenant": "common",
        }
        for name in ["gmail", "outlook"]
    }


@pytest.fixture
def mailbox(owner, oauth_settings):
    from datetime import timedelta

    from django.utils import timezone

    from email_agent.models import MailboxAccount
    from email_agent.providers.config import GMAIL_SCOPES
    from email_agent.services.credentials import encrypt_credentials

    saved = {
        "token": "test-mail-access-token",
        "refresh_token": "test-mail-refresh-token",
        "expiry": (timezone.now() + timedelta(hours=1)).isoformat(),
        "scopes": GMAIL_SCOPES,
    }
    return MailboxAccount.objects.create(
        owner=owner,
        provider="gmail",
        provider_account_id="google-subject",
        email_address="owner@example.com",
        encrypted_credentials=encrypt_credentials(saved),
    )


@pytest.fixture
def mail_http(monkeypatch):
    """仅模拟邮箱 HTTP 响应，实际执行适配器的 URL、请求头和 JSON 解析代码。"""
    import httpx

    original = httpx.Client

    def install(handler):
        # 保留 Client 的类身份，兼容模型 SDK 对旧版 HTTP 客户端的 isinstance 检查。
        class IsolatedClient(original):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = httpx.MockTransport(handler)
                super().__init__(*args, **kwargs)

        monkeypatch.setattr("email_agent.providers.base.httpx.Client", IsolatedClient)

    return install


REVIEW_BODY = "请提交季度报告，完成后回复确认。"


@pytest.fixture
def review_message(mailbox):
    from datetime import datetime

    from email_agent.models import EmailMessage

    message = EmailMessage.objects.create(
        mailbox=mailbox,
        provider_message_id="source-message",
        provider_thread_id="thread-1",
        internet_message_id="<source@example.com>",
        subject="季度报告",
        sender={"name": "Alice", "address": "alice@example.com"},
        to_recipients=[{"name": "", "address": "owner@example.com"}],
        body_loaded=True,
        body_text=REVIEW_BODY,
        sent_at=datetime.fromisoformat("2026-10-28T09:00:00+08:00"),
    )
    message.refresh_from_db()
    return message


@pytest.fixture
def review_mail_api(mail_http, monkeypatch):
    import base64

    import httpx

    from email_agent.providers.gmail import GmailProvider
    from email_agent.providers.outlook import OutlookProvider

    posts, behavior = [], {"status": None, "body": REVIEW_BODY}
    # 不访问 OAuth 令牌服务器，HTTP 读取和真实 MIME/Graph 写入代码仍然执行。
    for provider in (GmailProvider, OutlookProvider):
        monkeypatch.setattr(
            provider, "access_token", lambda self, saved, **kwargs: ("test-access", saved)
        )

    def respond(request):
        if request.method == "POST":
            posts.append(request)
            if behavior["status"] == "timeout":
                raise httpx.ReadTimeout("模拟发送后等待响应超时", request=request)
            status = behavior["status"] or (
                202 if "graph.microsoft.com" in request.url.host else 200
            )
            return httpx.Response(
                status, json={"id": "sent-message", "threadId": "thread-1"} if status == 200 else {}
            )
        if request.url.host == "gmail.googleapis.com":
            return httpx.Response(
                200,
                json={
                    "id": "source-message",
                    "threadId": "thread-1",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "Subject", "value": "季度报告"},
                            {"name": "From", "value": "Alice <alice@example.com>"},
                            {"name": "To", "value": "owner@example.com"},
                            {"name": "Reply-To", "value": "reply@example.com"},
                            {"name": "Message-ID", "value": "<source@example.com>"},
                            {"name": "Date", "value": "Wed, 28 Oct 2026 09:00:00 +0800"},
                        ],
                        "body": {
                            "data": base64.urlsafe_b64encode(behavior["body"].encode()).decode()
                        },
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "source-message",
                "conversationId": "thread-1",
                "internetMessageId": "<source@example.com>",
                "sentDateTime": "2026-10-28T01:00:00Z",
                "subject": "季度报告",
                "from": {"emailAddress": {"name": "Alice", "address": "alice@example.com"}},
                "toRecipients": [{"emailAddress": {"name": "", "address": "owner@example.com"}}],
                "replyTo": [{"emailAddress": {"address": "reply@example.com"}}],
                "body": {"contentType": "Text", "content": behavior["body"]},
            },
        )

    mail_http(respond)
    return posts, behavior
