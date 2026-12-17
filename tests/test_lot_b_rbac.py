"""
Tests — Lot B : RBAC par module (modules institution + permissions + CRUD).

Couvre :
  - registre des modules + état activé par institution,
  - activation / désactivation d'un module,
  - CRUD utilisateurs (admin),
  - permissions par module (get / set),
  - suppression d'un utilisateur (cascade des permissions).
"""
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models import Organization, Branch, User, UserRole
from app.models.org_module import OrgModule
from app.models.user_module_permission import UserModulePermission
from app.schemas.rbac import ModuleUpdate, UserCreate, UserPermissionsUpdate, PermissionGrant
from app.services.rbac_service import RbacService


async def _seed(db_session):
    org = Organization(id=str(uuid.uuid4()), name="Org RBAC", slug="org-rbac", sector="bank")
    db_session.add(org)
    agency = Branch(id=str(uuid.uuid4()), org_id=org.id, name="Agence", slug="agence-rbac", sector="bank", city="Gitega")
    db_session.add(agency)
    admin = User(id=str(uuid.uuid4()), org_id=org.id, name="Admin", role=UserRole.ADMIN_ORG)
    db_session.add(admin)
    await db_session.commit()
    return org, agency, admin


async def test_list_modules_par_defaut(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    modules = await svc.list_modules(org.id)
    ids = [m["module_id"] for m in modules]
    assert "slots" in ids and "rdv" in ids
    assert all(m["enabled"] for m in modules)


async def test_set_module_activer_desactiver(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    await svc.set_module(org.id, "rdv", ModuleUpdate(enabled=False))
    modules = await svc.list_modules(org.id)
    rdv = next(m for m in modules if m["module_id"] == "rdv")
    assert rdv["enabled"] is False
    rows = await db_session.scalars(select(OrgModule).where(OrgModule.org_id == org.id))
    assert any(r.module_id == "rdv" and r.enabled is False for r in rows)


async def test_set_module_inconnu(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    with pytest.raises(HTTPException) as exc:
        await svc.set_module(org.id, "inconnu", ModuleUpdate(enabled=True))
    assert exc.value.status_code == 404


async def test_create_and_list_users(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    created = await svc.create_user(org.id, UserCreate(
        name="Secrétaire", email="sec@example.com", role="agent",
    ))
    assert created["role"] == "agent"
    assert created["org_id"] == org.id
    users = await svc.list_users(org.id)
    assert any(u["id"] == created["id"] for u in users)


async def test_create_user_role_invalide(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    with pytest.raises(HTTPException) as exc:
        await svc.create_user(org.id, UserCreate(name="X", role="NOPE"))
    assert exc.value.status_code == 400


async def test_permissions_get_set(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    created = await svc.create_user(org.id, UserCreate(name="Assistant", role="agent"))
    assert await svc.get_permissions(org.id, created["id"]) == []
    grants = await svc.set_permissions(org.id, created["id"], UserPermissionsUpdate(permissions=[
        PermissionGrant(module_id="slots", can_view=True, can_write=True),
    ]))
    assert len(grants) == 1
    assert grants[0]["module_id"] == "slots"
    assert grants[0]["can_view"] is True and grants[0]["can_write"] is True
    again = await svc.get_permissions(org.id, created["id"])
    assert again[0]["module_id"] == "slots"


async def test_permissions_module_inconnu(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    created = await svc.create_user(org.id, UserCreate(name="A", role="agent"))
    with pytest.raises(HTTPException) as exc:
        await svc.set_permissions(org.id, created["id"], UserPermissionsUpdate(permissions=[
            PermissionGrant(module_id="inconnu"),
        ]))
    assert exc.value.status_code == 400


async def test_delete_user_cascade_permissions(db_session):
    org, _, _ = await _seed(db_session)
    svc = RbacService(db_session)
    created = await svc.create_user(org.id, UserCreate(name="A", role="agent"))
    await svc.set_permissions(org.id, created["id"], UserPermissionsUpdate(permissions=[
        PermissionGrant(module_id="rdv", can_view=True),
    ]))
    await svc.delete_user(org.id, created["id"])
    with pytest.raises(HTTPException) as exc:
        await svc.get_user(org.id, created["id"])
    assert exc.value.status_code == 404
    rows = await db_session.scalars(
        select(UserModulePermission).where(UserModulePermission.user_id == created["id"])
    )
    assert list(rows) == []
