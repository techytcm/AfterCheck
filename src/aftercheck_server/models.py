import re
from datetime import UTC, datetime
from typing import Annotated, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

ID = r"^[A-Za-z0-9_-][A-Za-z0-9_.~-]{0,127}$"
NAME = r"^[a-z][a-z0-9_.-]{0,63}$"
Identifier = Annotated[str, Field(pattern=ID)]
Name = Annotated[str, Field(pattern=NAME)]
Duration = Annotated[int, Field(strict=True, ge=1, le=31536000)]
Title = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=False)

    @model_validator(mode="after")
    def safe_text(self) -> Self:
        if "\\u0000" in self.model_dump_json() or re.search(
            r"ac_[a-f0-9]{16}\.", self.model_dump_json()
        ):
            raise ValueError("Invalid text")
        return self


class Pair(Strict):
    trigger: Name
    expect: Name

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if self.trigger == self.expect:
            raise ValueError("Self expectation")
        return self


class Rule(Pair):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "trigger": "payment.success",
                    "expect": "course.enrolled",
                    "name": "Paid course must unlock",
                    "timeout_seconds": 300,
                    "enabled": True,
                }
            ]
        }
    )
    name: Title
    timeout_seconds: Duration
    enabled: bool = Field(strict=True, default=True)


class Revision(Strict):
    revision: int = Field(strict=True, ge=1)
    enabled: bool | None = Field(strict=True, default=None)
    timeout_seconds: Duration | None = None
    name: Title | None = None

    @model_validator(mode="after")
    def changes(self) -> Self:
        if len(self.model_fields_set) < 2 or any(
            getattr(self, k) is None for k in self.model_fields_set
        ):
            raise ValueError("Supply at least one change")
        return self


class Event(Strict):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "event_id": "payment-1042-line-1-paid",
                    "event": "payment.success",
                    "reference": "order-1042-line-1",
                    "metadata": {"course_id": "python-101"},
                },
                {
                    "event_id": "enrollment-8831-created",
                    "event": "course.enrolled",
                    "reference": "order-1042-line-1",
                },
            ]
        }
    )
    event_id: Identifier
    reference: Identifier
    event: Name
    occurred_at: AwareDatetime | None = None
    metadata: dict[
        Annotated[str, Field(min_length=1, max_length=64)], str | bool | int | float | None
    ] = Field(default_factory=dict, max_length=24)
    expect: Name | None = None
    timeout_seconds: Duration | None = None

    @field_validator("occurred_at", mode="before")
    @classmethod
    def timestamp(cls, v):
        if v is not None and (
            not isinstance(v, (str, datetime)) or isinstance(v, str) and "T" not in v
        ):
            raise ValueError("Use RFC3339")
        return v

    @model_validator(mode="after")
    def validate_event(self) -> Self:
        if (self.expect is None) != (self.timeout_seconds is None) or self.expect == self.event:
            raise ValueError("Invalid inline check")
        if any(len(str(v)) > 256 for v in self.metadata.values()):
            raise ValueError("Metadata too large")
        if self.occurred_at:
            self.occurred_at = self.occurred_at.astimezone(UTC)
        return self


class Reason(Strict):
    reason: Title


class Receipt(BaseModel):
    event_id: str
    reference: str
    received_at: datetime
    expectation_ids: list[int]
    replayed: bool
