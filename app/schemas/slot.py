"""
Schémas Pydantic v2 — Lot B : slots (créneaux) et bookings (réservations).
"""
import re
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

_HHMM_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


def _validate_hhmm(value: str) -> str:
    """Rejette '99:99', '9:0' ou un '\n' final avant tout calcul de minutes."""
    if not _HHMM_RE.fullmatch(value):
        raise ValueError("format HH:MM attendu (00:00 à 23:59)")
    return value


# ── Slot ────────────────────────────────────────────────────────────────────

class SlotGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: date
    start_time: str = Field(min_length=5, max_length=5)   # "09:00"
    end_time: str = Field(min_length=5, max_length=5)     # "09:30"
    # Durée d'un créneau. 30 par défaut : le mobile envoie 09:00→09:30 sans
    # ce champ et doit continuer à recevoir exactement un créneau.
    duration_minutes: int = Field(default=30, ge=1, le=1440)
    capacity: int = Field(default=1, ge=1, le=100)

    @field_validator("start_time", "end_time")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        return _validate_hhmm(value)


MAX_RANGE_DAYS = 31  # borne calendaire d'une génération multi-jours


class SlotGridGenerateRequest(BaseModel):
    """Génération sur une plage de dates, avec filtre optionnel par jours.

    Route dédiée `POST /slots/generate-range` : `SlotGenerateRequest` et
    `POST /generate` restent inchangés pour le mobile (une seule date).
    """

    model_config = ConfigDict(extra="forbid")
    date_from: date
    date_to: date
    start_time: str = Field(min_length=5, max_length=5)
    end_time: str = Field(min_length=5, max_length=5)
    duration_minutes: int = Field(default=30, ge=1, le=1440)
    capacity: int = Field(default=1, ge=1, le=100)
    weekdays: list[StrictInt] | None = Field(default=None, max_length=7)  # 0=lundi … 6=dimanche

    @field_validator("start_time", "end_time")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        return _validate_hhmm(value)

    @field_validator("weekdays")
    @classmethod
    def _check_weekdays(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        # bool est un sous-type de int en Python : on l'exclut explicitement.
        if not value or any(not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6 for d in value):
            raise ValueError("weekdays doit être une liste non vide d'entiers 0..6 (0=lundi)")
        return sorted(set(value))


class SlotUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_time: str | None = Field(default=None, min_length=5, max_length=5)
    end_time: str | None = Field(default=None, min_length=5, max_length=5)
    capacity: int | None = Field(default=None, ge=1, le=100)
    is_active: bool | None = None


class SlotResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    org_id: str
    branch_id: str
    service_id: str
    date: date
    start_time: str
    end_time: str
    status: str
    capacity: int
    booked_count: int
    is_active: bool


# ── Booking ─────────────────────────────────────────────────────────────────

class BookingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_name: str = Field(min_length=1, max_length=200)
    customer_phone: str | None = None
    customer_email: str | None = None
    notes: str | None = Field(default=None, max_length=500)


class BookingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    org_id: str
    branch_id: str
    service_id: str
    slot_id: str
    user_id: str | None
    customer_name: str
    customer_phone: str | None
    status: str
    created_at: datetime
