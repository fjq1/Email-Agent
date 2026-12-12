"""用户偏好与模型平台选择。"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from email_agent.models import UserPreference
from email_agent.preference_forms import (
    ModelProviderForm,
    PreferenceForm,
)
from email_agent.services.preferences import (
    change_preference,
    save_preference,
)


@login_required
@require_http_methods(["GET", "POST"])
@never_cache
def preferences(request, preference_id=None):
    item = (
        get_object_or_404(UserPreference, pk=preference_id, owner=request.user)
        if preference_id
        else None
    )
    key = item.key if item else request.GET.get("key", "timezone_name")
    if key not in UserPreference.Key.values:
        key = "timezone_name"
    form = PreferenceForm(
        request.POST if request.method == "POST" else None,
        owner=request.user,
        item=item,
        initial={"key": key},
    )
    if request.method == "POST" and form.is_valid():
        try:
            data = form.cleaned_data
            save_preference(
                request.user,
                key=data["key"],
                value=data["value"],
                mailbox=data["mailbox"],
                expected_version=data["version"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "偏好已确认保存并启用。")
            return redirect("preferences")
    return render(
        request,
        "email_agent/preferences.html",
        {
            "form": form,
            "item": item,
            "selected_key": key,
            "key_choices": UserPreference.Key.choices,
            "preferences": UserPreference.objects.filter(owner=request.user).select_related(
                "mailbox"
            ),
        },
    )


@login_required
@require_POST
@never_cache
def preference_action(request, preference_id):
    get_object_or_404(UserPreference, pk=preference_id, owner=request.user)
    try:
        change_preference(
            preference_id, request.user, request.POST.get("version"), request.POST.get("operation")
        )
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    return redirect("preferences")


@login_required
@require_POST
@never_cache
def switch_model_provider(request):
    form = ModelProviderForm(request.POST)
    if form.is_valid():
        try:
            save_preference(
                request.user,
                key=UserPreference.Key.MODEL_PROVIDER,
                value=form.cleaned_data["provider"],
                expected_version=form.cleaned_data["version"],
                source="model_selector",
            )
        except ValidationError as exc:
            messages.error(request, "；".join(exc.messages))
        else:
            messages.success(request, "模型平台已切换，仅对新任务生效。已有任务继续使用原平台。")
    else:
        messages.error(request, "平台选择无效，请刷新页面后重新选择。")
    # 返回提交前的页面，仅允许站内地址，避免把 next 参数变成外部跳转入口。
    target = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(target)
    return redirect("agent")
