"""Schémas des alertes de libération de créneaux (Lot B — « Me prévenir »)."""
from datetime import date as DateType

from pydantic import BaseModel, model_validator


class SlotAlertCreateRequest(BaseModel):
    service_id: str
    org_id: str | None = None
    branch_id: str | None = None
    target_date: DateType | None = None
    date: DateType | None = None  # alias accepté côté client

    @model_validator(mode="after")
    def _resolve_date(self) -> "SlotAlertCreateRequest":
        if self.target_date is not None and self.date is not None and self.target_date != self.date:
            raise ValueError("target_date et date doivent être identiques s'ils sont tous les deux fournis")
        if self.target_date is None:
            self.target_date = self.date
        return self
