"""
Schémas Pydantic v2 — Règles de génération de créneaux (Lot B, Tâche 3).

Fichier dédié (distinct de `schemas/slot.py`) pour isoler l'ajout Tâche 3.
"""
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.slot import _check_hhmm

RULE_TYPES = ("holiday", "closure", "special_hours", "absence")
RuleTypeLiteral = Literal["holiday", "closure", "special_hours", "absence"]


def _check_weekdays(value: list[int] | None) -> list[int] | None:
    if value is None:
        return None
    if not value or any(not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6 for d in value):
        raise ValueError("weekdays doit être une liste non vide d'entiers 0..6 (0=lundi)")
    return sorted(set(value))


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def validate_rule_fields(
    *,
    rule_type: str,
    start_date: date,
    end_date: date,
    start_time: str | None,
    end_time: str | None,
    resource_id: str | None,
) -> None:
    """Valide la cohérence métier d'une règle (création ou fusion d'update)."""
    if end_date < start_date:
        raise ValueError("end_date doit être postérieure ou égale à start_date")
    if (end_date - start_date).days > 366:
        raise ValueError("La plage d'une règle ne peut pas dépasser 366 jours")

    has_start = start_time is not None
    has_end = end_time is not None
    if rule_type == "holiday":
        # Un jour férié couvre toujours la journée entière.
        return
    if rule_type == "special_hours":
        if not (has_start and has_end):
            raise ValueError("start_time et end_time sont requis pour des horaires spéciaux")
    elif has_start != has_end:
        raise ValueError("start_time et end_time doivent être fournis ensemble")

    if has_start and has_end and _minutes(end_time) <= _minutes(start_time):  # type: ignore[arg-type]
        raise ValueError("end_time doit être postérieur à start_time")

    if rule_type == "absence" and not (resource_id and resource_id.strip()):
        raise ValueError("resource_id est requis pour une absence de professionnel")


class SlotRuleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_type: RuleTypeLiteral
    start_date: date
    end_date: date | None = None
    weekdays: list[int] | None = None
    start_time: str | None = Field(default=None, min_length=5, max_length=5)
    end_time: str | None = Field(default=None, min_length=5, max_length=5)
    service_id: str | None = Field(default=None, max_length=36)
    resource_id: str | None = Field(default=None, max_length=36)
    label: str | None = Field(default=None, max_length=200)

    _validate_times = field_validator("start_time", "end_time")(_check_hhmm)
    _validate_weekdays = field_validator("weekdays")(_check_weekdays)

    @model_validator(mode="after")
    def _check_consistency(self) -> "SlotRuleCreateRequest":
        resolved_end = self.end_date or self.start_date
        self.end_date = resolved_end
        if self.label is not None:
            self.label = self.label.strip() or None
        if self.rule_type == "holiday":
            self.start_time = None
            self.end_time = None
        validate_rule_fields(
            rule_type=self.rule_type,
            start_date=self.start_date,
            end_date=resolved_end,
            start_time=self.start_time,
            end_time=self.end_time,
            resource_id=self.resource_id,
        )
        return self


class SlotRuleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_date: date | None = None
    end_date: date | None = None
    weekdays: list[int] | None = None
    start_time: str | None = Field(default=None, min_length=5, max_length=5)
    end_time: str | None = Field(default=None, min_length=5, max_length=5)
    service_id: str | None = Field(default=None, max_length=36)
    resource_id: str | None = Field(default=None, max_length=36)
    label: str | None = Field(default=None, max_length=200)
    is_active: bool | None = None

    _validate_times = field_validator("start_time", "end_time")(_check_hhmm)
    _validate_weekdays = field_validator("weekdays")(_check_weekdays)


def slot_rule_to_dict(rule) -> dict:
    return {
        "id": rule.id,
        "org_id": rule.org_id,
        "branch_id": rule.branch_id,
        "service_id": rule.service_id,
        "resource_id": rule.resource_id,
        "rule_type": rule.rule_type,
        "start_date": rule.start_date.isoformat(),
        "end_date": rule.end_date.isoformat(),
        "weekdays": list(rule.weekdays) if rule.weekdays is not None else None,
        "start_time": rule.start_time,
        "end_time": rule.end_time,
        "label": rule.label,
        "is_active": bool(rule.is_active),
        "created_by": rule.created_by,
        "created_at": rule.created_at.isoformat() if rule.created_at else None,
        "updated_at": rule.updated_at.isoformat() if rule.updated_at else None,
    }
