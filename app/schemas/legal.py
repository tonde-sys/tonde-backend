"""Schémas de l'éditeur de pages légales (`/legal/admin`)."""
from datetime import datetime

from pydantic import BaseModel, Field


class LegalPageUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=200_000)
    # Optionnel : si fourni, le serveur refuse d'écraser une version plus
    # récente (deux onglets ouverts sur la même page).
    # 0 = page jamais enregistrée (texte par défaut).
    revision: int | None = Field(default=None, ge=0)


class LegalPageOut(BaseModel):
    slug: str
    title: str
    body: str
    published_body: str | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None
    revision: int
    is_published: bool
    is_custom: bool


class LegalPageSummary(BaseModel):
    slug: str
    title: str
    is_published: bool
    is_custom: bool
    published_at: datetime | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None
