"""Explorateur groupé de créneaux publiés (Parcours B1 « Créneaux » du mobile).

Une requête pour les services/agences/institutions actifs (module `slots` non
désactivé) + une seule requête `IN` pour tous les créneaux publiés de la semaine :
aucun N+1, et recherche insensible aux accents sans extension PostgreSQL `unaccent`
(pour fonctionner à l'identique sur SQLite en tests).
"""
from __future__ import annotations

import unicodedata
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.branch import Branch, Service
from app.models.org_module import OrgModule
from app.models.organization import Organization
from app.models.slot import Slot
from app.services.rdv_serializers import (
    branch_timezone_name,
    duration_minutes_of,
    slot_is_reservable,
    slot_local_bounds,
    slot_status_value,
)
from app.services.tickets.time_rules import is_branch_open_now

SECTOR_GROUPS: list[set[str]] = [
    {"bank", "banque", "microfinance", "finance"},
    {"hospital", "sante", "hopital", "clinique", "clinic", "health", "medical"},
    {"university", "universite", "ecole", "education", "campus"},
    {"administration", "public", "gouvernement", "admin"},
]


def _norm(value: str | None) -> str:
    if not value:
        return ""
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch)
    ).lower().strip()


def _sector_matches(sector_filter: str, org_sector: str | None, branch_sector: str | None) -> bool:
    nf = _norm(sector_filter)
    if not nf:
        return True
    allowed = {nf}
    for group in SECTOR_GROUPS:
        if nf in group or any(nf in g for g in group):
            allowed = group
            break
    for raw in (org_sector, branch_sector):
        nr = _norm(raw)
        if nr and (nr in allowed or nf in nr):
            return True
    return False


def _slot_summary(slot: Slot, tz_name: str) -> dict:
    start_at, end_at = slot_local_bounds(slot, tz_name)
    return {
        "slot_id": slot.id,
        "date": slot.date.isoformat(),
        "start_time": slot.start_time,
        "end_time": slot.end_time,
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
        "remaining": max(0, (slot.capacity or 0) - (slot.booked_count or 0)),
        "duration_minutes": duration_minutes_of(slot.start_time, slot.end_time),
    }


async def explore_slots(
    db: AsyncSession,
    *,
    q: str | None = None,
    sector: str | None = None,
    window: str = "all",
    org_ids: list[str] | None = None,
    only_published: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    window = (window or "all").lower()
    if window not in ("all", "today", "tomorrow", "week"):
        window = "all"

    # Modules `slots` explicitement désactivés.
    disabled_orgs = set((await db.scalars(
        select(OrgModule.org_id).where(OrgModule.module_id == "slots", OrgModule.enabled == False)  # noqa: E712
    )).all())

    base = (
        select(Service, Branch, Organization)
        .join(Branch, (Branch.id == Service.branch_id) & (Branch.org_id == Service.org_id))
        .join(Organization, Organization.id == Branch.org_id)
        .where(
            Service.is_active == True,  # noqa: E712
            Branch.is_active == True,  # noqa: E712
            Organization.is_active == True,  # noqa: E712
        )
        .order_by(Organization.name.asc(), Branch.name.asc(), Service.name.asc())
    )
    if org_ids:
        base = base.where(Organization.id.in_(org_ids))

    rows = (await db.execute(base.limit(5000))).all()

    q_norm = _norm(q)
    candidates: list[tuple[Service, Branch, Organization]] = []
    for svc, br, org in rows:
        if org.id in disabled_orgs:
            continue
        if sector and not _sector_matches(sector, org.sector, br.sector):
            continue
        if q_norm:
            haystack = f"{_norm(org.name)} {_norm(br.name)} {_norm(svc.name)} {_norm(br.city)}"
            if not all(token in haystack for token in q_norm.split()):
                continue
        candidates.append((svc, br, org))

    # Bornes de dates couvrant tous les fuseaux des agences candidates.
    utc_now = datetime.now(timezone.utc)
    tz_by_branch = {br.id: branch_timezone_name(br) for _, br, _ in candidates}
    min_date = min(
        (utc_now.astimezone(ZoneInfo(tz_by_branch[br.id])).date() for _, br, _ in candidates),
        default=utc_now.date(),
    )
    max_date = max(
        (utc_now.astimezone(ZoneInfo(tz_by_branch[br.id])).date() for _, br, _ in candidates),
        default=utc_now.date(),
    ) + timedelta(days=7)

    slots_by_service: dict[str, list[Slot]] = {}
    if candidates:
        svc_ids = [svc.id for svc, _, _ in candidates]
        slot_rows = list((await db.scalars(
            select(Slot)
            .where(
                Slot.service_id.in_(svc_ids),
                Slot.date >= min_date,
                Slot.date <= max_date,
                Slot.is_active == True,  # noqa: E712
                Slot.published == True,  # noqa: E712
            )
            .order_by(Slot.date.asc(), Slot.start_time.asc())
        )).all())
        for s in slot_rows:
            st = slot_status_value(s)
            if st in ("closed", "occupied"):
                continue
            slots_by_service.setdefault(s.service_id, []).append(s)

    items: list[dict] = []
    for svc, br, org in candidates:
        tz_name = tz_by_branch[br.id]
        today_local = utc_now.astimezone(ZoneInfo(tz_name)).date()
        tomorrow_local = today_local + timedelta(days=1)
        week_end = today_local + timedelta(days=6)

        today_count = 0
        tomorrow_count = 0
        week_count = 0
        next_avail: Slot | None = None
        published_future_count = 0

        for s in slots_by_service.get(svc.id, []):
            if s.date < today_local:
                continue
            # « Complet » visible seulement pour les créneaux pas encore commencés.
            start_at, _ = slot_local_bounds(s, tz_name)
            if start_at <= utc_now:
                continue
            published_future_count += 1
            if not slot_is_reservable(s, tz_name, utc_now):
                continue
            if s.date == today_local:
                today_count += 1
            if s.date == tomorrow_local:
                tomorrow_count += 1
            if today_local <= s.date <= week_end:
                week_count += 1
            if next_avail is None:
                next_avail = s

        if only_published and published_future_count == 0:
            continue
        if window == "today" and today_count == 0:
            continue
        if window == "tomorrow" and tomorrow_count == 0:
            continue
        if window == "week" and week_count == 0:
            continue

        if today_count > 0:
            badge, badge_label = "open_today", "Créneaux ouverts aujourd'hui"
        elif week_count > 0:
            badge, badge_label = "open_week", "Créneaux ouverts"
        else:
            badge, badge_label = "full_week", "Complet cette semaine"

        items.append({
            "org_id": org.id,
            "organization_name": org.name,
            "sector": br.sector or org.sector,
            "organization_sector": org.sector,
            "branch_id": br.id,
            "branch_name": br.name,
            "address": br.address,
            "city": br.city,
            "latitude": br.latitude,
            "longitude": br.longitude,
            "timezone": tz_name,
            # Champs vitrine pour les cartes par institution et la fiche service :
            # identité visuelle, présentation et horaires du point de service.
            "organization_logo_url": org.logo_url,
            "branch_logo_url": br.logo_url,
            "organization_description": org.description,
            "branch_description": br.description,
            "opens_at": br.opens_at,
            "closes_at": br.closes_at,
            "operating_hours": br.operating_hours,
            "is_open": is_branch_open_now(br),
            "service_id": svc.id,
            "service_name": svc.name,
            "service_description": svc.description,
            "avg_duration_minutes": svc.avg_duration_minutes,
            "requirements": svc.requirements,
            "booking_requires_confirmation": bool(svc.booking_requires_confirmation),
            "today_count": today_count,
            "tomorrow_count": tomorrow_count,
            "week_count": week_count,
            "published_future_count": published_future_count,
            "next_available": _slot_summary(next_avail, tz_name) if next_avail else None,
            "badge": badge,
            "badge_label": badge_label,
            "can_alert": badge == "full_week",
        })

    total = len(items)
    limit = min(max(1, limit), 200)
    page = items[max(0, offset): max(0, offset) + limit]
    return {
        "items": page,
        "total": total,
        "limit": limit,
        "offset": offset,
        "window": window,
        "server_time": utc_now.isoformat(),
    }
