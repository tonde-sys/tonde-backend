"""
Schémas Pydantic v2 — RBAC par module.

Modules institution (registre), permissions utilisateur par module, et
CRUD utilisateurs. Le registre est la source des modules connus du
dashboard : chaque module peut être activé/désactivé par institution.
"""
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

# ── Registre des modules connus du dashboard ───────────────────────────────
# Ordre = ordre d'affichage dans le nav. `default_enabled` = état par défaut
# lorsqu'une institution n'a pas encore configuré le module.
MODULE_REGISTRY = [
    {"id": "dashboard", "label": "Tableau de bord", "description": "Aperçu de l'institution", "default_enabled": True},
    {"id": "queue", "label": "Files d'attente", "description": "Files, tickets, appel", "default_enabled": True},
    {"id": "broadcast", "label": "Message salle", "description": "Diffusion de messages à la salle", "default_enabled": True},
    {"id": "locations", "label": "Agences", "description": "Agences et services", "default_enabled": True},
    {"id": "agents", "label": "Agents", "description": "Membres du personnel", "default_enabled": True},
    {"id": "analytics", "label": "Statistiques", "description": "Statistiques de file", "default_enabled": True},
    {"id": "settings", "label": "Paramètres", "description": "Configuration institution", "default_enabled": True},
    {"id": "slots", "label": "Créneaux", "description": "Gestion des créneaux RDV", "default_enabled": True},
    {"id": "rdv", "label": "Rendez-vous", "description": "Réservations et stats RDV", "default_enabled": True},
]
MODULE_IDS = [m["id"] for m in MODULE_REGISTRY]


class ModuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class PermissionGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module_id: str
    can_view: bool = False
    can_create: bool = False
    can_write: bool = False
    can_admin: bool = False


class UserPermissionsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permissions: list[PermissionGrant] = Field(default_factory=list)


class UserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    email: str | None = None
    phone: str | None = None
    role: str = Field(min_length=1, max_length=40)


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    email: str | None = None
    phone: str | None = None
    role: str | None = Field(default=None, min_length=1, max_length=40)
