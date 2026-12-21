"""
Schémas Pydantic v2 — Lot B : slots (créneaux) et bookings (réservations).
"""
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field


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
