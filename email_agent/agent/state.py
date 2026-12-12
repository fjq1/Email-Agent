from typing import Literal, TypedDict

from pydantic import Field

from email_agent.intelligence.schemas import StructuredData

from .policy import Reference


class Citation(Reference):
    field: Literal["subject", "body", "snippet", "sender"] = "body"
    quote: str = Field(min_length=1, max_length=600)


class Decision(StructuredData):
    kind: Literal["tool", "answer", "ask"]
    name: str = Field(default="", max_length=64)
    arguments: dict = Field(default_factory=dict)
    text: str = Field(default="", max_length=8000)
    sources: list[Citation] = Field(default_factory=list, max_length=20)
    uncertainties: list[str] = Field(default_factory=list, max_length=10)


class State(TypedDict, total=False):
    task_id: str
    step: int
    route: str
    pending: dict
    wait: dict
    feedback: str
    last: dict
    status: str
