"""
Schémas Pydantic v2 — Lot B : slots (créneaux) et bookings (réservations).

Contrat unifié :
- le dashboard (tonde-web) envoie `service_id` et `step_minutes` dans le corps
  de génération ; le mobile historique envoie `duration_minutes` (ou rien → 30 min) ;
- les statuts de créneau exposés sont ceux du web (`available`, `booked`,
  `occupied`, `closed`) — l'alias historique `open` en entrée est accepté et
  normalisé en `available` ;
- la création d'une réservation accepte `customer_name` (web) ou
  `visitor_label` (mobile) ; à défaut le service pré-remplit depuis le profil.
"""
from datetime import date, datetime
import re

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SLOT_STATUSES = {"available", "booked", "occupied", "closed"}


def _check_hhmm(value: str | None) -> str | None:
    if value is not None and not _HHMM_RE.match(value):
        raise ValueError("Format horaire invalide, utiliser HH:MM")
    return value


# ── Slot ────────────────────────────────────────────────────────────────────

class SlotGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Optionnel dans le corps pour les routes où le service est dans le chemin.
    service_id: str | None = Field(default=None, max_length=36)
    date: date
    start_time: str = Field(min_length=5, max_length=5)   # "09:00"
    end_time: str = Field(min_length=5, max_length=5)     # "09:30"
    # Durée d'un créneau. 30 par défaut : le mobile envoie 09:00→09:30 sans
    # ce champ et doit continuer à recevoir exactement un créneau.
    duration_minutes: int = Field(default=30, ge=1, le=1440)
    # Alias envoyé par tonde-web : prioritaire sur duration_minutes s'il est fourni.
    step_minutes: int | None = Field(default=None, ge=1, le=1440)
    capacity: int = Field(default=1, ge=1, le=100)
    resource_id: str | None = Field(default=None, max_length=36)
    published: bool = True

    _validate_times = field_validator("start_time", "end_time")(_check_hhmm)

    @model_validator(mode="after")
    def _apply_step_minutes(self) -> "SlotGenerateRequest":
        if self.step_minutes is not None:
            self.duration_minutes = self.step_minutes
        return self


MAX_RANGE_DAYS = 31  # borne calendaire d'une génération multi-jours


class SlotGridGenerateRequest(BaseModel):
    """Génération multi-jours / jours ouvrables (Tâche « plage »).

    Route dédiée `POST .../generate-range` : `SlotGenerateRequest` et
    `POST .../generate` restent strictement inchangés pour le mobile.
    Accepte comme le mono-jour unifié `service_id` (ou paramètre de requête),
    `step_minutes` (alias web), `published` et `resource_id` (Tâche 1).
    """

    model_config = ConfigDict(extra="forbid")
    service_id: str | None = Field(default=None, max_length=36)
    date_from: date
    date_to: date
    start_time: str = Field(min_length=5, max_length=5)
    end_time: str = Field(min_length=5, max_length=5)
    duration_minutes: int = Field(default=30, ge=1, le=1440)
    step_minutes: int | None = Field(default=None, ge=1, le=1440)
    capacity: int = Field(default=1, ge=1, le=100)
    resource_id: str | None = Field(default=None, max_length=36)
    published: bool = True
    # 0=lundi … 6=dimanche ; None/absent = tous les jours de la plage.
    weekdays: list[StrictInt] | None = Field(default=None, max_length=7)

    @field_validator("start_time", "end_time")
    @classmethod
    def _validate_hhmm_strict(cls, value: str) -> str:
        # fullmatch : rejette aussi un éventuel '\n' final (contrairement à `$`).
        if not _HHMM_RE.fullmatch(value):
            raise ValueError("Format horaire invalide, utiliser HH:MM (00:00 à 23:59)")
        return value

    @field_validator("weekdays")
    @classmethod
    def _check_weekdays(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        # bool est un sous-type de int en Python : on l'exclut explicitement.
        if not value or any(
            not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6
            for d in value
        ):
            raise ValueError("weekdays doit être une liste non vide d'entiers 0..6 (0=lundi)")
        return sorted(set(value))

    @model_validator(mode="after")
    def _apply_step_minutes(self) -> "SlotGridGenerateRequest":
        if self.step_minutes is not None:
            self.duration_minutes = self.step_minutes
        return self


class SlotUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_time: str | None = Field(default=None, min_length=5, max_length=5)
    end_time: str | None = Field(default=None, min_length=5, max_length=5)
    capacity: int | None = Field(default=None, ge=1, le=100)
    is_active: bool | None = None
    status: str | None = None
    published: bool | None = None
    resource_id: str | None = Field(default=None, max_length=36)

    _validate_times = field_validator("start_time", "end_time")(_check_hhmm)

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = "available" if value == "open" else value
        if normalized not in _SLOT_STATUSES:
            raise ValueError("Statut de créneau invalide")
        return normalized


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
    # Optionnel : pré-rempli depuis `visitor_label` puis depuis le profil User.
    customer_name: str | None = Field(default=None, max_length=200)
    visitor_label: str | None = Field(default=None, max_length=200)
    customer_phone: str | None = Field(default=None, max_length=20)
    customer_email: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=500)
    # Optionnel : le service réel est déduit du créneau ; si fourni, vérifié.
    service_id: str | None = Field(default=None, max_length=36)
    # Utilisé uniquement pour `staff_created` (compte lié connu, sinon null).
    user_id: str | None = Field(default=None, max_length=36)
    # Clé d'idempotence métier (équivalent de `Idempotency-Key` en en-tête).
    client_action_id: str | None = Field(default=None, max_length=64)
    # Réservé au staff : `self_service` ou `staff_created` (forcé côté routeur).
    origin: str | None = Field(default=None, max_length=20)

    @field_validator("customer_name", "visitor_label")
    @classmethod
    def _strip_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("Le nom du visiteur ne peut pas être vide")
        return stripped[:200]

    def effective_customer_name(self) -> str | None:
        return self.customer_name or self.visitor_label


class CancelBookingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=200)


class RescheduleBookingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Accepte `slot_id` (canonique) ou `new_slot_id` (auto-documenté).
    slot_id: str | None = Field(default=None, max_length=36)
    new_slot_id: str | None = Field(default=None, max_length=36)
    reason: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _require_slot(self) -> "RescheduleBookingRequest":
        if not (self.new_slot_id or self.slot_id):
            raise ValueError("slot_id du nouveau créneau requis")
        return self

    def target_slot_id(self) -> str:
        return (self.new_slot_id or self.slot_id) or ""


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
