"""
Service Rbac — Logique métier du RBAC par module.

Gestion :
  - modules activés par institution (org_modules),
  - permissions utilisateur par module (user_module_permissions),
  - CRUD utilisateurs (admin principal crée secrétaires/assistants),
  - affectation des droits (rôle + permissions par module).

Pattern : Router → Service → Model. Isolation multi-tenant par org_id.
"""
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.org_module import OrgModule
from app.models.user import User, UserRole
from app.models.user_module_permission import UserModulePermission
from app.schemas.rbac import (
    MODULE_REGISTRY, MODULE_IDS,
    ModuleUpdate, UserCreate, UserUpdate, UserPermissionsUpdate,
)


class RbacService:

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ── Modules institution ─────────────────────────────────────────────────

    async def list_modules(self, org_id: str) -> list[dict]:
        rows = await self.db.scalars(select(OrgModule).where(OrgModule.org_id == org_id))
        by_id = {r.module_id: r.enabled for r in rows}
        return [
            {
                "module_id": m["id"],
                "enabled": by_id.get(m["id"], m["default_enabled"]),
            }
            for m in MODULE_REGISTRY
        ]

    async def set_module(self, org_id: str, module_id: str, data: ModuleUpdate) -> dict:
        if module_id not in MODULE_IDS:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Module inconnu")
        row = await self.db.scalar(
            select(OrgModule).where(
                OrgModule.org_id == org_id, OrgModule.module_id == module_id
            )
        )
        if row is None:
            row = OrgModule(
                id=str(uuid.uuid4()), org_id=org_id, module_id=module_id,
                enabled=data.enabled,
            )
            self.db.add(row)
        else:
            row.enabled = data.enabled
            row.updated_at = datetime.now(timezone.utc)
        await self.db.commit()
        return {"module_id": module_id, "enabled": data.enabled}

    # ── Utilisateurs ───────────────────────────────────────────────────────

    async def list_users(self, org_id: str) -> list[dict]:
        rows = await self.db.scalars(
            select(User).where(User.org_id == org_id).order_by(User.created_at)
        )
        return [self._to_dict(u) for u in rows]

    async def get_user(self, org_id: str, user_id: str) -> dict:
        u = await self.db.scalar(
            select(User).where(User.id == user_id, User.org_id == org_id)
        )
        if u is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable")
        return self._to_dict(u)

    async def create_user(self, org_id: str, data: UserCreate) -> dict:
        role = self._parse_role(data.role)
        user = User(
            id=str(uuid.uuid4()),
            org_id=org_id,
            name=data.name,
            email=data.email,
            phone=data.phone,
            role=role,
        )
        self.db.add(user)
        await self.db.commit()
        await self.db.refresh(user)
        return self._to_dict(user)

    async def update_user(self, org_id: str, user_id: str, data: UserUpdate) -> dict:
        u = await self.db.scalar(
            select(User).where(User.id == user_id, User.org_id == org_id)
        )
        if u is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable")
        changes = data.model_dump(exclude_unset=True)
        if changes.get("role") is not None:
            changes["role"] = self._parse_role(changes["role"])
        for field, value in changes.items():
            setattr(u, field, value)
        await self.db.commit()
        await self.db.refresh(u)
        return self._to_dict(u)

    async def delete_user(self, org_id: str, user_id: str) -> None:
        u = await self.db.scalar(
            select(User).where(User.id == user_id, User.org_id == org_id)
        )
        if u is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable")
        await self.db.execute(
            delete(UserModulePermission).where(UserModulePermission.user_id == user_id)
        )
        await self.db.delete(u)
        await self.db.commit()

    # ── Permissions par module ────────────────────────────────────────────

    async def get_permissions(self, org_id: str, user_id: str) -> list[dict]:
        u = await self.db.scalar(
            select(User).where(User.id == user_id, User.org_id == org_id)
        )
        if u is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable")
        rows = await self.db.scalars(
            select(UserModulePermission).where(
                UserModulePermission.user_id == user_id,
                UserModulePermission.org_id == org_id,
            )
        )
        by_id = {r.module_id: r for r in rows}
        grants: list[dict] = []
        for m in MODULE_REGISTRY:
            r = by_id.get(m["id"])
            if r is not None:
                grants.append({
                    "module_id": m["id"],
                    "can_view": r.can_view,
                    "can_create": r.can_create,
                    "can_write": r.can_write,
                    "can_admin": r.can_admin,
                })
        return grants

    async def set_permissions(
        self, org_id: str, user_id: str, data: UserPermissionsUpdate
    ) -> list[dict]:
        u = await self.db.scalar(
            select(User).where(User.id == user_id, User.org_id == org_id)
        )
        if u is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Utilisateur introuvable")
        await self.db.execute(
            delete(UserModulePermission).where(
                UserModulePermission.user_id == user_id,
                UserModulePermission.org_id == org_id,
            )
        )
        for grant in data.permissions:
            if grant.module_id not in MODULE_IDS:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Module inconnu : {grant.module_id}",
                )
            self.db.add(UserModulePermission(
                id=str(uuid.uuid4()),
                user_id=user_id,
                org_id=org_id,
                module_id=grant.module_id,
                can_view=grant.can_view,
                can_create=grant.can_create,
                can_write=grant.can_write,
                can_admin=grant.can_admin,
            ))
        await self.db.commit()
        return await self.get_permissions(org_id, user_id)

    # ── Helpers ───────────────────────────────────────────────────────────

    def _parse_role(self, role: str) -> UserRole:
        try:
            return UserRole(role)
        except ValueError:
            valid = ", ".join(r.value for r in UserRole)
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Rôle invalide. Valeurs acceptées : {valid}",
            )

    def _to_dict(self, u: User) -> dict:
        return {
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "phone": u.phone,
            "role": u.role.value if hasattr(u.role, "value") else str(u.role),
            "org_id": u.org_id,
            "created_at": u.created_at,
        }
