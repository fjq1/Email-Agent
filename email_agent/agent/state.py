from typing import Literal, TypedDict

from pydantic import Field

from email_agent.intelligence.schemas import StructuredData


class AnswerItem(StructuredData):
    text: str = Field(min_length=1, max_length=3000)
    sources: list[str] = Field(
        default_factory=list, max_length=10, description="邮件结论必须引用证据编号，例如 mail_1_p1"
    )


class Answer(StructuredData):
    kind: Literal["answer"] = "answer"
    text: str = Field(default="", max_length=8000)
    sources: list[str] = Field(default_factory=list, max_length=20)
    items: list[AnswerItem] = Field(default_factory=list, max_length=20)
    uncertainties: list[str] = Field(default_factory=list, max_length=10)


class Decision(Answer):
    kind: Literal["tool", "answer", "ask"]
    name: str = Field(default="", max_length=64)
    arguments: dict = Field(default_factory=dict)


class State(TypedDict, total=False):
    stalled: int
    progress: dict
    task_id: str
    step: int
    route: str
    pending: dict
    wait: dict
    feedback: str
    correcting: bool
    last: dict
    status: str
