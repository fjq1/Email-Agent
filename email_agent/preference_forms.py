"""偏好表单；所有邮箱选择都限定在当前登录用户内。"""

from django import forms

from email_agent.intelligence.models import PROVIDER_LABELS, provider_statuses
from email_agent.models import MailboxAccount, UserPreference
from email_agent.services.preferences import LANGUAGES, TONES, validate_preference


class PreferenceForm(forms.Form):
    mailbox = forms.ModelChoiceField(
        label="适用范围",
        queryset=MailboxAccount.objects.none(),
        required=False,
        empty_label="所有邮箱的默认偏好",
    )
    key = forms.ChoiceField(label="偏好类型", choices=UserPreference.Key.choices)
    value = forms.CharField(
        label="偏好内容",
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="时区填 IANA 名称；语言填 auto/zh/en；风格填 professional/friendly/concise；签名直接填写文本。",
    )
    version = forms.IntegerField(min_value=0, initial=0, widget=forms.HiddenInput)

    def __init__(self, *args, owner, item=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mailbox"].queryset = MailboxAccount.objects.filter(owner=owner)
        key = (
            item.key
            if item
            else self.data.get("key")
            if self.is_bound
            else self.initial.get("key", "timezone_name")
        )
        self.fields["key"].widget = forms.HiddenInput()
        if key == "reply_language":
            self.fields["value"] = forms.ChoiceField(label="回复语言", choices=LANGUAGES.items())
        elif key == "reply_tone":
            self.fields["value"] = forms.ChoiceField(label="回复风格", choices=TONES.items())
        elif key == "timezone_name":
            self.fields["value"] = forms.CharField(
                label="默认时区",
                max_length=80,
                help_text="例如 Asia/Shanghai 或 America/New_York。",
            )
        elif key == "model_provider":
            self.fields["value"] = forms.ChoiceField(
                label="模型平台",
                choices=[
                    (item["name"], f"{item['label']} · {item['model'] or '未配置模型'}")
                    for item in provider_statuses()
                ],
                help_text="模型名称由 .env 配置。保存后仅影响新任务。",
            )
            self.fields["mailbox"].disabled = True
            self.initial["mailbox"] = None
        if item:
            self.initial.update(
                mailbox=item.mailbox_id, key=item.key, value=item.value, version=item.version
            )
            # 修改已有偏好时不偷偷移动范围，其他范围需要另建一项。
            self.fields["mailbox"].disabled = self.fields["key"].disabled = True

    def clean(self):
        data = super().clean()
        if "key" in data and "value" in data:
            data["value"] = validate_preference(data["key"], data["value"])
        return data


class ModelProviderForm(forms.Form):
    """只接收预设平台标识，不接受网页提交的密钥、地址或模型名。"""

    provider = forms.ChoiceField(choices=PROVIDER_LABELS.items())
    version = forms.IntegerField(min_value=0)
