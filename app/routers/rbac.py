"""
Router RBAC — /api/v1/organizations/{org_id}/...

Modules institution + permissions + gestion des utilisateurs.
Droits : administration (rôles org-wide : ADMIN_ORG, SUPER_ADMIN).
Aucune logique métier ici : tout délègue à RbacService.
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import ORG_WIDE_ROLES
from app.core.database import get_db
from app.core.deps import get_current_admin_org, get_current_user
from app.models.user import User, UserRole
from app.schemas.rbac import (
    ModuleUpdate, UserCreate, UserUpdate, UserPermissionsUpdate,
)
from app.services.rbac_service import RbacService

router = APIRouter()


def _require_admin(current_user: User, org_id: str) -> None:
    if current_user.role not in ORG_WIDE_ROLES:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Administrateur requis"},
        )
    if current_user.org_id != org_id and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Hors périmètre de l'organisation"},
        )


# ── Modules institution ───────────────────────────────────────────────────

@router.get("/{org_id}/modules", summary="Registre des modules + état activé")
async def list_modules(
    org_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    modules = await svc.list_modules(org_id)
    return {"success": True, "data": {"modules": modules}}


@router.patch("/{org_id}/modules/{module_id}", summary="Activer/désactiver un module")
async def set_module(
    org_id: str,
    module_id: str,
    body: ModuleUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    data = await svc.set_module(org_id, module_id, body)
    return {"success": True, "data": data}


# ── Utilisateurs ───────────────────────────────────────────────────────────

@router.get("/{org_id}/users", summary="Lister les utilisateurs de l'institution")
async def list_users(
    org_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    users = await svc.list_users(org_id)
    return {"success": True, "data": users}


@router.post("/{org_id}/users", status_code=status.HTTP_201_CREATED, summary="Créer un utilisateur")
async def create_user(
    org_id: str,
    body: UserCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    user = await svc.create_user(org_id, body)
    return {"success": True, "data": user, "message": "Utilisateur créé"}


@router.get("/{org_id}/users/me/permissions", summary="Mes permissions par module")
async def my_permissions(
    org_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    if current_user.org_id != org_id and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Hors périmètre de l'organisation"},
        )
    svc = RbacService(db)
    permissions = await svc.get_permissions(org_id, current_user.id)
    return {"success": True, "data": {"user_id": current_user.id, "permissions": permissions}}


@router.get("/{org_id}/users/{user_id}", summary="Détail d'un utilisateur")
async def get_user(
    org_id: str,
    user_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    user = await svc.get_user(org_id, user_id)
    return {"success": True, "data": user}


@router.patch("/{org_id}/users/{user_id}", summary="Modifier un utilisateur")
async def update_user(
    org_id: str,
    user_id: str,
    body: UserUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    user = await svc.update_user(org_id, user_id, body)
    return {"success": True, "data": user}


@router.delete("/{org_id}/users/{user_id}", summary="Supprimer un utilisateur")
async def delete_user(
    org_id: str,
    user_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    await svc.delete_user(org_id, user_id)
    return {"success": True, "message": "Utilisateur supprimé"}


# ── Permissions par module ─────────────────────────────────────────────────

@router.get("/{org_id}/users/{user_id}/permissions", summary="Permissions d'un utilisateur")
async def get_permissions(
    org_id: str,
    user_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    permissions = await svc.get_permissions(org_id, user_id)
    return {"success": True, "data": {"user_id": user_id, "permissions": permissions}}


@router.put("/{org_id}/users/{user_id}/permissions", summary="Affecter les droits par module")
async def set_permissions(
    org_id: str,
    user_id: str,
    body: UserPermissionsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_admin_org),
) -> dict:
    _require_admin(current_user, org_id)
    svc = RbacService(db)
    permissions = await svc.set_permissions(org_id, user_id, body)
    return {"success": True, "data": {"user_id": user_id, "permissions": permissions}}
