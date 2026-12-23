"""
Schémas Pydantic v2 pour le module Branches.

Remplace app/schemas/agency.py (Sprint 2 — S2-01).
"""
from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, field_validator, EmailStr


BranchSector = Literal["bank", "hospital", "university", "administration", "other"]


# ── Requêtes ──────────────────────────────────────────────────────────────────

class CreateBranchRequest(BaseModel):
    name: str
    slug: str
    sector: BranchSector
    description: str | None = None
    phone: str | None = None
    email: EmailStr | None = None
    address: str | None = None
    city: str = "Bujumbura"
    country: str = "Burundi"
    latitude: float | None = None
    longitude: float | None = None
    opens_at: str = "08:00"
    closes_at: str = "17:00"
    logo_url: str | None = None
    max_daily_tickets: int = 500
    avg_service_minutes: int = 5
    timezone: str | None = None

    @field_validator("slug")
    @classmethod
    def slug_must_be_valid(cls, v: str) -> str:
        import re
        if not re.match(r"^[a-z0-9-]+$", v):
            raise ValueError("Le slug ne peut contenir que des lettres minuscules, chiffres et tirets")
        return v

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Le nom ne peut pas être vide")
        return v.strip()

    @field_validator("opens_at", "closes_at")
    @classmethod
    def time_format(cls, v: str) -> str:
        import re
        if not re.match(r"^\d{2}:\d{2}$", v):
            raise ValueError("Format horaire invalide, utiliser HH:MM")
        return v


class UpdateBranchRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    phone: str | None = None
    email: EmailStr | None = None
    address: str | None = None
    city: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    opens_at: str | None = None
    closes_at: str | None = None
    logo_url: str | None = None
    max_daily_tickets: int | None = None
    avg_service_minutes: int | None = None
    is_active: bool | None = None
    is_open: bool | None = None
    timezone: str | None = None

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("Le nom ne peut pas être vide")
        return v.strip() if v else v

    @field_validator("opens_at", "closes_at")
    @classmethod
    def time_format(cls, v: str | None) -> str | None:
        import re
        if v is not None and not re.match(r"^\d{2}:\d{2}$", v):
            raise ValueError("Format horaire invalide, utiliser HH:MM")
        return v


# ── Réponses ──────────────────────────────────────────────────────────────────

class BranchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    org_id: str | None
    name: str
    slug: str
    sector: str
    description: str | None
    phone: str | None
    email: str | None
    address: str | None
    city: str
    country: str
    latitude: float | None
    longitude: float | None
    opens_at: str
    closes_at: str
    logo_url: str | None
    max_daily_tickets: int
    avg_service_minutes: int
    is_active: bool
    is_open: bool
    timezone: str | None = None
    created_at: datetime
    updated_at: datetime


class BranchListResponse(BaseModel):
    items: list[BranchResponse]
    total: int
    page: int
    page_size: int
