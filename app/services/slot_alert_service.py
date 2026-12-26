"""Service des alertes de libération de créneaux (« Me prévenir si un créneau se libère »).

Règles :
- Abonnement idempotent par `(user_id, service_id, target_date)` : réactive la
  ligne existante au lieu de créer des doublons.
- `target_date = NULL` signifie « n'importe quel jour ouvert à venir ».
- Anti-spam : à la première libération notifiée, l'alerte est consommée de façon
  atomique (`UPDATE ... WHERE active = True` + `rowcount == 1`) — sûre même si
  deux instances du backend traitent deux libérations en parallèle.
- Toutes les notifications partent APRÈS le commit métier, sans jamais faire
  échouer l'annulation / la création de créneau qui a déclenché l'alerte.
"""
from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_module_enabled_for_org
from app.models.branch import Branch, Service
from app.models.notification import Notification, NotificationChannel, NotificationStatus
from app.models.organization import Organization
from app.models.slot import Slot, SlotAlert, SlotStatus
from app.models.user import User
from app.services.notification_service import NotificationService
from app.services.rdv_serializers import branch_timezone_name, slot_is_reservable

logger = logging.getLogger(__name__)

MAX_ALERT_RECIPIENTS = 200
SOON_WINDOW_DAYS = 7


def _err(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _has_reservable_slot(
    db: AsyncSession,
    service_id: str,
    branch_id: str,
    tz_name: str,
    target_date: date | None,
    now: datetime,
) -> bool:
    """Vrai s'il existe au moins un créneau réservable correspondant à l'alerte."""
    tz = ZoneInfo(tz_name)
    today_local = now.astimezone(tz).date()
    conditions = [
        Slot.service_id == service_id,
        Slot.branch_id == branch_id,
        Slot.is_active == True,  # noqa: E712
        Slot.published == True,  # noqa: E712
        Slot.status == SlotStatus.AVAILABLE,
        Slot.date >= today_local,
        Slot.date <= (target_date if target_date is not None else today_local + timedelta(days=SOON_WINDOW_DAYS - 1)),
    ]
    if target_date is not None:
        conditions.append(Slot.date == target_date)
    rows = list((await db.scalars(select(Slot).where(*conditions).limit(200))).all())
    return any(slot_is_reservable(s, tz_name, now) for s in rows)


async def subscribe_alert(
    db: AsyncSession,
    *,
    user_id: str,
    service_id: str,
    target_date: date | None = None,
    org_id: str | None = None,
    branch_id: str | None = None,
) -> tuple[dict, bool]:
    """Crée ou réactive une alerte. Renvoie `(alert_dict, available_now)`."""
    svc = await db.get(Service, service_id)
    if svc is None or not svc.is_active or svc.org_id is None:
        raise _err(status.HTTP_404_NOT_FOUND, "SERVICE_NOT_FOUND", "Service introuvable")
    if (org_id is not None and svc.org_id != org_id) or (branch_id is not None and svc.branch_id != branch_id):
        raise _err(status.HTTP_404_NOT_FOUND, "SERVICE_NOT_FOUND", "Service introuvable dans cette agence")

    branch = await db.get(Branch, svc.branch_id)
    if branch is None or not branch.is_active or branch.org_id != svc.org_id:
        raise _err(status.HTTP_404_NOT_FOUND, "BRANCH_NOT_FOUND", "Agence introuvable")
    org = await db.get(Organization, svc.org_id)
    if org is None or not org.is_active:
        raise _err(status.HTTP_404_NOT_FOUND, "ORG_NOT_FOUND", "Institution introuvable")

    await assert_module_enabled_for_org(db, svc.org_id, "slots")

    tz_name = branch_timezone_name(branch)
    now = _utcnow()
    if target_date is not None and target_date < now.astimezone(ZoneInfo(tz_name)).date():
        raise _err(status.HTTP_400_BAD_REQUEST, "PAST_DATE", "La date de l'alerte est déjà passée")

    existing = await db.scalar(
        select(SlotAlert).where(
            SlotAlert.user_id == user_id,
            SlotAlert.service_id == service_id,
            SlotAlert.target_date.is_(None) if target_date is None else SlotAlert.target_date == target_date,
        )
    )
    is_new = existing is None
    if existing is None:
        existing = SlotAlert(
            id=str(uuid.uuid4()),
            org_id=svc.org_id,
            branch_id=svc.branch_id,
            service_id=service_id,
            user_id=user_id,
            target_date=target_date,
            active=True,
        )
        db.add(existing)
    else:
        existing.active = True
        existing.notified_at = None
        existing.updated_at = now

    await db.commit()

    available_now = await _has_reservable_slot(db, service_id, svc.branch_id, tz_name, target_date, now)
    return {
        "id": existing.id,
        "org_id": existing.org_id,
        "branch_id": existing.branch_id,
        "service_id": existing.service_id,
        "user_id": existing.user_id,
        "target_date": existing.target_date.isoformat() if existing.target_date else None,
        "active": existing.active,
        "notified_at": existing.notified_at.isoformat() if existing.notified_at else None,
        "service_name": svc.name,
        "branch_name": branch.name,
        "organization_name": org.name,
        "created_at": existing.created_at.isoformat() if existing.created_at else None,
    }, available_now


async def list_user_alerts(
    db: AsyncSession,
    *,
    user_id: str,
    org_id: str | None = None,
    active_only: bool = False,
) -> list[dict]:
    conditions = [SlotAlert.user_id == user_id]
    if org_id is not None:
        conditions.append(SlotAlert.org_id == org_id)
    if active_only:
        conditions.append(SlotAlert.active == True)  # noqa: E712

    rows = list((await db.scalars(
        select(SlotAlert).where(*conditions).order_by(SlotAlert.created_at.desc()).limit(200)
    )).all())
    if not rows:
        return []

    service_ids = {r.service_id for r in rows}
    branch_ids = {r.branch_id for r in rows}
    org_ids = {r.org_id for r in rows}
    services = {s.id: s for s in (await db.scalars(select(Service).where(Service.id.in_(service_ids)))).all()}
    branches = {b.id: b for b in (await db.scalars(select(Branch).where(Branch.id.in_(branch_ids)))).all()}
    orgs = {o.id: o for o in (await db.scalars(select(Organization).where(Organization.id.in_(org_ids)))).all()}

    out = []
    for r in rows:
        s = services.get(r.service_id)
        b = branches.get(r.branch_id)
        o = orgs.get(r.org_id)
        out.append({
            "id": r.id,
            "org_id": r.org_id,
            "branch_id": r.branch_id,
            "service_id": r.service_id,
            "user_id": r.user_id,
            "target_date": r.target_date.isoformat() if r.target_date else None,
            "active": r.active,
            "notified_at": r.notified_at.isoformat() if r.notified_at else None,
            "service_name": s.name if s else None,
            "branch_name": b.name if b else None,
            "organization_name": o.name if o else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return out


async def unsubscribe_alert(db: AsyncSession, *, user_id: str, alert_id: str) -> dict:
    alert = await db.scalar(select(SlotAlert).where(SlotAlert.id == alert_id))
    if alert is None or alert.user_id != user_id:
        raise _err(status.HTTP_404_NOT_FOUND, "SLOT_ALERT_NOT_FOUND", "Alerte introuvable")
    if alert.active:
        alert.active = False
        alert.updated_at = _utcnow()
        await db.commit()
    return {"id": alert.id, "active": False}


async def notify_matching_slot_alerts(
    db: AsyncSession,
    slot_id: str,
    *,
    exclude_user_id: str | None = None,
    max_users: int = MAX_ALERT_RECIPIENTS,
) -> int:
    """Notifie (cloche + push) les abonnés d'un service qu'un créneau s'est libéré.

    Exécuté hors transaction métier. Chaque alerte est réclamée atomiquement
    (`UPDATE ... WHERE active = True`) puis désactivée : une alerte ne prévient
    qu'une fois et ne peut pas être envoyée en double par deux instances.
    Renvoie le nombre d'utilisateurs notifiés.
    """
    slot = await db.scalar(
        select(Slot).where(Slot.id == slot_id).execution_options(populate_existing=True)
    )
    if slot is None or slot.service_id is None:
        return 0
    branch = await db.get(Branch, slot.branch_id)
    if branch is None or not branch.is_active:
        return 0
    org = await db.get(Organization, slot.org_id)
    if org is None or not org.is_active:
        return 0

    tz_name = branch_timezone_name(branch)
    if not slot_is_reservable(slot, tz_name, _utcnow()):
        return 0
    # Vérifie que le module est actif (une exception 403 est interceptée par le wrapper).
    await assert_module_enabled_for_org(db, slot.org_id, "slots")

    target_filter = or_(SlotAlert.target_date.is_(None), SlotAlert.target_date == slot.date)
    conditions = [
        SlotAlert.service_id == slot.service_id,
        SlotAlert.org_id == slot.org_id,
        SlotAlert.active == True,  # noqa: E712
        target_filter,
    ]
    if exclude_user_id is not None:
        conditions.append(SlotAlert.user_id != exclude_user_id)

    candidates = list((await db.scalars(
        select(SlotAlert)
        .where(*conditions)
        .order_by(SlotAlert.target_date.is_(None), SlotAlert.created_at.asc())
        .limit(max_users * 4)
    )).all())

    service = await db.get(Service, slot.service_id)
    service_name = service.name if service else ""
    svc_notifier = NotificationService(db)

    seen_users: set[str] = set()
    notified_count = 0
    for alert in candidates:
        if notified_count >= max_users:
            break
        if alert.user_id in seen_users:
            continue

        # Réclamation atomique de TOUTES les alertes correspondantes de cet
        # utilisateur : une seule notification au lieu d'une par ligne d'abonnement,
        # et une seule instance gagne le `rowcount >= 1`.
        now = _utcnow()
        claim = await db.execute(
            update(SlotAlert)
            .where(
                SlotAlert.user_id == alert.user_id,
                SlotAlert.service_id == slot.service_id,
                SlotAlert.active == True,  # noqa: E712
                or_(SlotAlert.target_date.is_(None), SlotAlert.target_date == slot.date),
            )
            .values(active=False, notified_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount < 1:
            await db.rollback()
            continue
        seen_users.add(alert.user_id)
        await db.commit()

        try:
            user = await db.get(User, alert.user_id)
            if user is None or not getattr(user, "is_active", True):
                continue
            when_label = f"{slot.date.isoformat()} à {slot.start_time}"
            title = "Créneau disponible"
            body = (
                f"Un créneau s'est libéré pour {service_name or 'ce service'} "
                f"chez {branch.name} le {when_label}. Réservez vite votre rendez-vous."
            )
            db.add(Notification(
                id=str(uuid.uuid4()),
                org_id=slot.org_id,
                user_id=user.id,
                ticket_id=None,
                channel=NotificationChannel.IN_APP,
                title=title,
                body=body,
                status=NotificationStatus.SENT,
                is_read=False,
                sent_at=now,
            ))
            await db.flush()
            if await svc_notifier._has_push_target(user):
                await svc_notifier._send_fcm(
                    slot.org_id,
                    user,
                    None,
                    title=title,
                    body=body,
                    data={
                        "type": "slot_available",
                        "slot_id": str(slot.id),
                        "service_id": str(slot.service_id),
                        "branch_id": str(slot.branch_id),
                        "org_id": str(slot.org_id),
                    },
                )
            await db.commit()
            notified_count += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Envoi alerte créneau %s à user=%s échoué : %s", slot.id, alert.user_id, exc)
            await db.rollback()

    return notified_count


async def safe_notify_slot_alerts(
    db: AsyncSession,
    slot_ids: list[str | None] | tuple[str | None, ...],
    *,
    exclude_user_id: str | None = None,
) -> int:
    """Enveloppe sans échec autour de `notify_matching_slot_alerts` (post-commit)."""
    total = 0
    seen: set[str] = set()
    for sid in slot_ids:
        if not sid or sid in seen:
            continue
        seen.add(sid)
        try:
            total += await notify_matching_slot_alerts(db, sid, exclude_user_id=exclude_user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Alerte libération créneau %s non délivrée : %s", sid, exc)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
    return total
