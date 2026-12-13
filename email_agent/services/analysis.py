"""邮件分析入口：冻结输入、复用相同分析、保存任务候选及其所有来源。"""

import re
import unicodedata
from difflib import SequenceMatcher

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from email_agent.intelligence.models import mail_model_extra_body
from email_agent.intelligence.understanding import (
    PROMPT_VERSION,
    UnderstandingError,
    local_dates,
    understand_mail,
)
from email_agent.models import AgentRun, AnalysisResult, EmailMessage, TaskCandidate, TaskSource
from email_agent.services.audit import record_event
from email_agent.services.mailboxes import read_message
from email_agent.services.model_selection import selected_provider
from email_agent.services.preferences import effective_preferences
from email_agent.workflows.locking import RunBusyError, run_lock

from .content import clean_zone, fingerprint, message_digest


def analysis_input_key(message_id, snapshot, provider, config):
    """生成与重试共用同一规则，密钥不参与指纹，轮换密钥不改变业务输入。"""
    return fingerprint(
        {
            "message": str(message_id),
            "source": snapshot,
            "provider": provider,
            "model": config["model"],
            "endpoint": config["base_url"],
            "options": {"temperature": config["temperature"], "extra_body": config["extra_body"]},
            "analysis_extra_body": mail_model_extra_body(provider),
            "prompt": PROMPT_VERSION,
        }
    )


def source_snapshot(message, timezone_name, *, preferences=None, processing_options=None):
    """只发送当前邮件，不自动扩大到整个邮箱或会话；附件仅包含元信息。"""
    limit = settings.MAIL_ANALYSIS_MAX_CHARS
    if limit <= 0:
        raise ValidationError("MAIL_ANALYSIS_MAX_CHARS 必须大于 0。")
    result = {
        "subject": message.subject,
        "current_mailbox_address": message.mailbox.email_address,
        "sender": message.sender,
        "to_recipients": message.to_recipients,
        "cc_recipients": message.cc_recipients,
        "sent_at": message.sent_at.isoformat() if message.sent_at else None,
        "received_at": message.received_at.isoformat() if message.received_at else None,
        "interpretation_timezone": timezone_name,
        **local_dates(message, timezone_name),
        "body_text": message.body_text[:limit],
        "truncated": message.body_truncated or len(message.body_text) > limit,
        "attachments": message.attachments,
    }
    preferences = (
        preferences
        if preferences is not None
        else effective_preferences(message.mailbox.owner, message.mailbox)
    )
    # 没有偏好时不加入空字段；同一提示词版本下，相同快照仍可复用分析。
    if preferences:
        result["confirmed_preferences"] = preferences
    if processing_options:
        result["processing_request"] = processing_options
    return result


def analyze_message(
    message_id,
    owner,
    *,
    timezone_name=None,
    preferences=None,
    provider=None,
):
    """在事务外调用模型。已有正文可分析缓存，并在结果中保留准确的输入快照。"""
    message = EmailMessage.objects.select_related("mailbox").get(
        pk=message_id, mailbox__owner=owner
    )
    preferences = (
        preferences if preferences is not None else effective_preferences(owner, message.mailbox)
    )
    zone = timezone_name or preferences.get("timezone_name", {}).get("value") or settings.TIME_ZONE
    zone = clean_zone(zone)
    provider = provider or selected_provider(owner)
    config = settings.MODEL_PROVIDERS.get(provider)
    if not config:
        raise ValidationError("请选择有效的模型平台。")
    if not message.body_loaded:
        message = read_message(message.mailbox_id, owner, message.id)
    with transaction.atomic():
        # 锁住当前邮件，串行处理重复提交；锁在模型调用前释放。
        message = EmailMessage.objects.select_for_update().get(pk=message.id, mailbox__owner=owner)
        snapshot = source_snapshot(message, zone, preferences=preferences)
        key = analysis_input_key(message.id, snapshot, provider, config)
        analysis = AnalysisResult.objects.filter(input_key=key).first()
        if analysis is None:
            run = AgentRun.objects.create(owner=owner, kind="mail_analysis")
            analysis = AnalysisResult.objects.create(
                message=message,
                run=run,
                input_key=key,
                provider=provider,
                model_name=config["model"],
                prompt_version=PROMPT_VERSION,
                timezone_name=zone,
                source_snapshot=snapshot,
            )
            record_event(
                run,
                "mail_analysis_created",
                f"analysis-created:{run.id}",
                message_id=str(message.id),
                provider=provider,
            )
    return resume_analysis(analysis.id, owner)


@transaction.atomic
def save_agent_finding(task, ref, result, *, use_signature, origin=None):
    """记录主模型已提取的建议，复用审核来源和候选去重，不启动单封分析。"""
    from email_agent.intelligence.drafting import signed_body
    from email_agent.intelligence.understanding import ground_result

    entry = task.context["refs"][ref]
    message = EmailMessage.objects.select_for_update().get(
        pk=entry["id"], mailbox=task.mailbox, mailbox__owner=task.run.owner
    )
    if not entry.get("digest") or message_digest(message) != entry["digest"]:
        raise ValidationError("邮件已变化，请重新读取。")
    snapshot = source_snapshot(
        message,
        task.timezone_name,
        preferences=task.preference_snapshot,
        processing_options={
            **task.scope["options"],
            "instruction": task.goal,
            "capabilities": task.scope["capabilities"],
        },
    )
    try:
        payload = ground_result(result, snapshot)
    except UnderstandingError as exc:
        raise ValidationError(str(exc)) from None
    if draft := payload.get("reply_draft"):
        draft["body"] = signed_body(draft["body"], task.preference_snapshot, use_signature)
    if origin:
        # Anchor a task to the original mail and passage, independent of generated wording.
        anchor = fingerprint([str(message.pk), entry["digest"], origin])
        snapshot["processing_request"]["origin"] = anchor
        key = fingerprint(["agent-task", str(task.pk), anchor])
    else:
        key = fingerprint(["agent-finding-v1", str(task.pk), str(message.pk), snapshot, payload])
    existing = AnalysisResult.objects.filter(input_key=key).first()
    if existing:
        return existing
    run = AgentRun.objects.create(
        owner=task.run.owner, kind="agent_finding", status=AgentRun.Status.SUCCEEDED
    )
    analysis = AnalysisResult.objects.create(
        message=message,
        run=run,
        input_key=key,
        provider=task.provider,
        model_name=task.model_name,
        prompt_version="agent-finding-v1",
        timezone_name=task.timezone_name,
        source_snapshot=snapshot,
        payload=payload,
    )
    store_candidates(analysis)
    record_event(
        run,
        "agent_finding_saved",
        f"agent-finding:{analysis.pk}",
        task_id=str(task.pk),
        analysis_id=str(analysis.pk),
    )
    return analysis


def resume_analysis(analysis_id, owner):
    if connection.in_atomic_block:
        raise ValueError("请先提交分析输入。")
    analysis = AnalysisResult.objects.select_related("run", "message").get(
        pk=analysis_id, run__owner=owner
    )
    try:
        with run_lock(analysis.run_id):
            analysis.refresh_from_db()
            run = analysis.run
            if run.status == AgentRun.Status.SUCCEEDED:
                return analysis
            run.status, run.last_error_code = AgentRun.Status.RUNNING, ""
            run.save(update_fields=["status", "last_error_code", "updated_at"])
            try:
                if not analysis.payload:
                    config = settings.MODEL_PROVIDERS[analysis.provider]
                    if (
                        analysis_input_key(
                            analysis.message_id, analysis.source_snapshot, analysis.provider, config
                        )
                        != analysis.input_key
                    ):
                        raise UnderstandingError(
                            "模型配置或提示词已变化，请新建分析。", "model_changed"
                        )
                    analysis.payload, analysis.usage = understand_mail(
                        analysis.source_snapshot, analysis.provider
                    )
                    analysis.save(update_fields=["payload", "usage", "updated_at"])
                store_candidates(analysis)
            except Exception as exc:
                run.last_error_code = (
                    exc.code if isinstance(exc, UnderstandingError) else type(exc).__name__
                )
                analysis.error_message = (
                    str(exc)[:400]
                    if isinstance(exc, UnderstandingError)
                    else "分析未完成，已保存进度，可以重试。"
                )
                run.status = AgentRun.Status.FAILED
            else:
                analysis.error_message = ""
                run.status = AgentRun.Status.SUCCEEDED
                run.result = {"analysis_id": str(analysis.id), "external_action": False}
            with transaction.atomic():
                analysis.save(update_fields=["error_message", "updated_at"])
                run.save(update_fields=["status", "result", "last_error_code", "updated_at"])
                if run.status == AgentRun.Status.SUCCEEDED:
                    record_event(
                        run,
                        "mail_analysis_completed",
                        f"analysis-completed:{run.id}",
                        analysis_id=str(analysis.id),
                    )
                else:
                    record_event(
                        run,
                        "mail_analysis_failed",
                        f"analysis-failed:{run.id}:{run.updated_at.isoformat()}",
                        error_code=run.last_error_code,
                    )
    except RunBusyError:
        raise ValidationError("这封邮件正在分析，请稍后刷新结果页面。") from None
    return analysis


def normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def _identity(item):
    person = item.get("owner") or {}
    email = person.get("email")
    return (
        ("address", email.strip().casefold())
        if email
        else ("name", normalized(person.get("raw", "")))
    )


def _task_key(analysis, item, *, legacy=False):
    message = analysis.message
    owner = item.get("owner") or {}
    scope = message.provider_thread_id or message.provider_message_id
    if not owner or (
        not owner.get("email")
        and owner.get("raw") in {"你", "您", "大家", "我们", "负责人", "项目负责人"}
    ):
        # 不把两个‘负责人待确认’误认为是同一个人，模糊身份只给重复提示。
        scope = f"{scope}:owner-unresolved:{message.id}"
    occurrence = ""
    if item["recurring"]:
        # 周期实例不明确时按来源隔离，避免把两个月的同名工作合成一项。
        occurrence = item["occurrence"] or str(message.id)
    return fingerprint(
        [
            str(message.mailbox_id),
            scope,
            normalized(item["title"]),
            normalized(owner.get("email") or owner.get("raw") or "")
            if legacy
            else ("v2", _identity(item)),
            occurrence,
        ]
    )


def _deadline_identity(item):
    deadline = item.get("deadline") or {}
    return [
        deadline.get("date") or deadline.get("raw"),
        deadline.get("time"),
        deadline.get("timezone"),
    ]


def store_candidates(analysis):
    """只合并同会话中标题、负责人、周期实例都匹配的事项；改期保留差异。"""
    with transaction.atomic():
        # 不同邮件可能并发提取同一事项，账户锁让‘查找—建候选’保持一致。
        from email_agent.models import MailboxAccount

        MailboxAccount.objects.select_for_update().get(pk=analysis.message.mailbox_id)
        for index, item in enumerate(analysis.payload["tasks"]):
            if TaskSource.objects.filter(analysis=analysis, item_index=index).exists():
                continue
            key = _task_key(analysis, item)
            legacy = TaskCandidate.objects.filter(
                mailbox=analysis.message.mailbox, dedupe_key=_task_key(analysis, item, legacy=True)
            ).first()
            if legacy and _identity(legacy.details) == _identity(item):
                key = legacy.dedupe_key
            origin = analysis.source_snapshot.get("processing_request", {}).get("origin")
            if origin:
                sources = TaskSource.objects.filter(analysis__message_id=analysis.message_id)
                previous = (
                    sources.filter(analysis__source_snapshot__processing_request__origin=origin)
                    .select_related("candidate")
                    .first()
                )
                if previous:
                    key = previous.candidate.dedupe_key
                elif sources.filter(
                    candidate__dedupe_key=key,
                    analysis__source_snapshot__processing_request__origin__isnull=False,
                ).exists():
                    # A different action in this message may have the same title and owner.
                    key = origin
            candidate, created = TaskCandidate.objects.get_or_create(
                dedupe_key=key,
                defaults={
                    "mailbox_id": analysis.message.mailbox_id,
                    "title": item["title"],
                    "details": item,
                },
            )
            conflict = not created and (
                _deadline_identity(candidate.details) != _deadline_identity(item)
                or [
                    normalized(dependency["text"])
                    for dependency in candidate.details.get("dependencies", [])
                ]
                != [normalized(dependency["text"]) for dependency in item.get("dependencies", [])]
            )
            possible = []
            if created:
                # 简单相似度仅作辅助提示，限制候选数量，不引入向量库或额外模型调用。
                for other in TaskCandidate.objects.filter(mailbox_id=candidate.mailbox_id).exclude(
                    pk=candidate.pk
                )[:100]:
                    if (
                        SequenceMatcher(
                            None, normalized(other.title), normalized(candidate.title)
                        ).ratio()
                        >= 0.82
                    ):
                        possible.append(str(other.id))
                        if len(possible) == 5:
                            break
            TaskSource.objects.create(
                analysis=analysis,
                item_index=index,
                candidate=candidate,
                details=item,
                merged=not created,
                conflict=conflict,
                possible_duplicates=possible,
            )
        record_event(
            analysis.run,
            "mail_candidates_saved",
            f"candidates:{analysis.id}",
            count=len(analysis.payload["tasks"]),
        )
