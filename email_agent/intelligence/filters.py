"""Agent 检索条件与处理选项。"""

from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from .schemas import StructuredData


class SearchFilters(StructuredData):
    folder: Literal["inbox", "sent", "all"] = "inbox"
    sender: str = Field(default="", max_length=120)
    recipient: str = Field(default="", max_length=120)
    subject: str = Field(default="", max_length=120)
    keywords: list[str] = Field(default_factory=list, max_length=4)
    date_from: date | None = None
    date_to: date | None = None
    unread: bool | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("起始日期不能晚于结束日期")
        for value in (self.sender, self.recipient, self.subject, *self.keywords):
            if len(value) > 120 or any(char in value for char in '\\"\r\n\x00'):
                raise ValueError("查询文字不能含引号、反斜杠或换行")
        return self


class ProcessingOptions(StructuredData):
    reply_language: Literal["auto", "zh", "en"] | None = None
    reply_tone: Literal["professional", "friendly", "concise"] | None = None


class PreferenceSuggestion(StructuredData):
    key: Literal["timezone_name", "reply_language", "reply_tone", "signature"]
    value: str = Field(min_length=1, max_length=500)
    evidence: str = Field(
        min_length=1, max_length=600, description="逐字引用用户明确要求记住的原指令"
    )
