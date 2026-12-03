from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DRAFT_FIELD_NAMES = (
    "equipment_id",
    "problem_description",
    "symptoms",
    "error_codes",
    "started_at_description",
    "operational_condition",
    "additional_details",
)
REQUIRED_INTAKE_FIELDS = ("equipment_id", "problem_description")


class ComplaintIntakeStatus(str, Enum):
    NOT_STARTED = "not_started"
    COLLECTING_INFORMATION = "collecting_information"
    AWAITING_CUSTOMER_CONFIRMATION = "awaiting_customer_confirmation"
    SUBMITTED = "submitted"
    CANCELLED = "cancelled"


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _normalize_string_list(value: list[str], *, item_limit: int) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        stripped = item.strip()
        if not stripped:
            continue
        if len(stripped) > item_limit:
            raise ValueError(f"List items must be at most {item_limit} characters.")
        key = stripped.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(stripped)
    return normalized


def _normalize_field_names(value: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        name = item.strip()
        if name not in DRAFT_FIELD_NAMES:
            raise ValueError(f"Unknown complaint draft field: {name!r}")
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    return normalized


class ComplaintDraft(BaseModel):
    """Structured, non-persisted complaint proposal maintained by the backend."""

    model_config = ConfigDict(extra="forbid")

    equipment_id: uuid.UUID | None = None
    problem_description: str | None = Field(default=None, max_length=10_000)
    symptoms: list[str] = Field(default_factory=list, max_length=50)
    error_codes: list[str] = Field(default_factory=list, max_length=20)
    started_at_description: str | None = Field(default=None, max_length=500)
    operational_condition: str | None = Field(default=None, max_length=2_000)
    additional_details: str | None = Field(default=None, max_length=5_000)
    confirmed_fields: list[str] = Field(default_factory=list, max_length=20)
    uncertain_fields: list[str] = Field(default_factory=list, max_length=20)
    version: int = Field(default=1, ge=1)

    @field_validator(
        "problem_description",
        "started_at_description",
        "operational_condition",
        "additional_details",
    )
    @classmethod
    def normalize_text(cls, value: str | None) -> str | None:
        return _normalize_optional_text(value)

    @field_validator("symptoms")
    @classmethod
    def normalize_symptoms(cls, value: list[str]) -> list[str]:
        return _normalize_string_list(value, item_limit=500)

    @field_validator("error_codes")
    @classmethod
    def normalize_error_codes(cls, value: list[str]) -> list[str]:
        return _normalize_string_list(value, item_limit=100)

    @field_validator("confirmed_fields", "uncertain_fields")
    @classmethod
    def normalize_field_names(cls, value: list[str]) -> list[str]:
        return _normalize_field_names(value)

    @model_validator(mode="after")
    def fields_must_not_be_both_confirmed_and_uncertain(self) -> ComplaintDraft:
        overlap = set(self.confirmed_fields) & set(self.uncertain_fields)
        if overlap:
            raise ValueError(
                "Fields cannot be both confirmed and uncertain: "
                f"{sorted(overlap)}"
            )
        return self

    @property
    def missing_required_fields(self) -> list[str]:
        missing: list[str] = []
        if self.equipment_id is None or "equipment_id" in self.uncertain_fields:
            missing.append("equipment_id")
        if (
            not self.problem_description
            or "problem_description" in self.uncertain_fields
        ):
            missing.append("problem_description")
        return missing

    @property
    def is_complete(self) -> bool:
        return not self.missing_required_fields


class ComplaintConfirmation(BaseModel):
    """Customer confirmation bound to one exact intake draft version."""

    model_config = ConfigDict(extra="forbid")

    submission_id: uuid.UUID
    draft_version: int = Field(ge=1)
    confirmed_at: datetime
    source_message_id: uuid.UUID


class ComplaintIntakeState(BaseModel):
    """Persisted intake state stored in Conversation.metadata."""

    model_config = ConfigDict(extra="forbid")

    status: ComplaintIntakeStatus = ComplaintIntakeStatus.NOT_STARTED
    submission_id: uuid.UUID
    draft: ComplaintDraft = Field(default_factory=ComplaintDraft)
    missing_fields: list[str] = Field(default_factory=list)
    confirmation: ComplaintConfirmation | None = None
    submitted_complaint_id: uuid.UUID | None = None
    last_updated_at: datetime

    @field_validator("missing_fields")
    @classmethod
    def validate_missing_field_names(cls, value: list[str]) -> list[str]:
        return _normalize_field_names(value)

    @model_validator(mode="after")
    def validate_consistency(self) -> ComplaintIntakeState:
        expected_missing = self.draft.missing_required_fields
        if self.missing_fields != expected_missing:
            raise ValueError(
                "missing_fields must match the derived draft requirements."
            )

        if (
            self.status is ComplaintIntakeStatus.SUBMITTED
            and self.submitted_complaint_id is None
        ):
            raise ValueError(
                "A submitted intake must reference the created complaint."
            )
        if (
            self.status is not ComplaintIntakeStatus.SUBMITTED
            and self.submitted_complaint_id is not None
        ):
            raise ValueError(
                "Only a submitted intake may reference a complaint."
            )
        if (
            self.status is ComplaintIntakeStatus.CANCELLED
            and self.confirmation is not None
        ):
            raise ValueError("A cancelled intake cannot retain confirmation.")
        if (
            self.status is ComplaintIntakeStatus.AWAITING_CUSTOMER_CONFIRMATION
            and expected_missing
        ):
            raise ValueError(
                "An intake awaiting confirmation must have all required fields."
            )

        if self.confirmation is not None:
            if self.confirmation.submission_id != self.submission_id:
                raise ValueError("Confirmation does not belong to this intake.")
            if self.confirmation.draft_version != self.draft.version:
                raise ValueError(
                    "Confirmation is bound to a different draft version."
                )

        return self


class ComplaintDraftUpdate(BaseModel):
    """Structured extraction result for one conversation turn."""

    model_config = ConfigDict(extra="forbid")

    equipment_id: uuid.UUID | None = None
    problem_description: str | None = Field(default=None, max_length=10_000)
    symptoms: list[str] = Field(default_factory=list, max_length=50)
    error_codes: list[str] = Field(default_factory=list, max_length=20)
    started_at_description: str | None = Field(default=None, max_length=500)
    operational_condition: str | None = Field(default=None, max_length=2_000)
    additional_details: str | None = Field(default=None, max_length=5_000)
    confirmed_fields: list[str] = Field(default_factory=list, max_length=20)
    uncertain_fields: list[str] = Field(default_factory=list, max_length=20)

    @field_validator(
        "problem_description",
        "started_at_description",
        "operational_condition",
        "additional_details",
    )
    @classmethod
    def normalize_text(cls, value: str | None) -> str | None:
        return _normalize_optional_text(value)

    @field_validator("symptoms")
    @classmethod
    def normalize_symptoms(cls, value: list[str]) -> list[str]:
        return _normalize_string_list(value, item_limit=500)

    @field_validator("error_codes")
    @classmethod
    def normalize_error_codes(cls, value: list[str]) -> list[str]:
        return _normalize_string_list(value, item_limit=100)

    @field_validator("confirmed_fields", "uncertain_fields")
    @classmethod
    def normalize_field_names(cls, value: list[str]) -> list[str]:
        return _normalize_field_names(value)

    @model_validator(mode="after")
    def fields_must_not_be_both_confirmed_and_uncertain(
        self,
    ) -> ComplaintDraftUpdate:
        overlap = set(self.confirmed_fields) & set(self.uncertain_fields)
        if overlap:
            raise ValueError(
                "Fields cannot be both confirmed and uncertain: "
                f"{sorted(overlap)}"
            )
        return self


class ComplaintIntakeAnalysis(BaseModel):
    """LLM extraction output validated before touching persisted state."""

    model_config = ConfigDict(extra="forbid")

    complaint_reported: bool = False
    cancellation_requested: bool = False
    customer_confirmed: bool = False
    draft: ComplaintDraftUpdate = Field(default_factory=ComplaintDraftUpdate)


__all__ = [
    "DRAFT_FIELD_NAMES",
    "REQUIRED_INTAKE_FIELDS",
    "ComplaintConfirmation",
    "ComplaintDraft",
    "ComplaintDraftUpdate",
    "ComplaintIntakeAnalysis",
    "ComplaintIntakeState",
    "ComplaintIntakeStatus",
]
