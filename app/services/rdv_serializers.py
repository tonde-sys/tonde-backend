"""
Sérialisation unifiée des créneaux et réservations (Lot B).

Produit un DTO « superset » lisible à la fois par :
- tonde-web (`branch_id`, `date`, `start_time`, `end_time`, `status` à 4 valeurs,
  `booked_count`, `customer_name`, `updated_at`…) ;
- le mobile (`agency_id`, `start_at` ISO avec offset de l'agence,
  `duration_minutes`, `remaining`, `available`, `slot_start_at`,
  `visitor_label`, `reference_code`…).

Les datetimes `start_at` / `end_at` portent l'offset horaire de l'agence
(`branches.timezone` ou repli `Africa/Bujumbura`) pour lever toute ambiguïté
fuseau côté application mobile.
"""
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.branch import Branch, Service
from app.models.organization import Organization
from app.models.slot import Booking, Slot, SlotStatus

DEFAULT_TIMEZONE = "Africa/Bujumbura"


def safe_tz_name(raw: str | None) -> str:
    candidate = (raw or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        ZoneInfo(candidate)
        return candidate
    except (ZoneInfoNotFoundError, ValueError):
        return DEFAULT_TIMEZONE


def branch_timezone_name(branch: Branch | None) -> str:
    return safe_tz_name(branch.timezone if branch is not None else None)


def slot_local_bounds(slot: Slot, tz_name: str = DEFAULT_TIMEZONE) -> tuple[datetime, datetime]:
    tz = ZoneInfo(safe_tz_name(tz_name))
    sh, sm = (int(x) for x in slot.start_time.split(":")[:2])
    eh, em = (int(x) for x in slot.end_time.split(":")[:2])
    start = datetime.combine(slot.date, time(sh, sm), tzinfo=tz)
    end = datetime.combine(slot.date, time(eh, em), tzinfo=tz)
    if end <= start:
        # Créneau traversant minuit (ex. 22:00 → 02:00).
        from datetime import timedelta
        end += timedelta(days=1)
    return start, end


def duration_minutes_of(start_time: str, end_time: str) -> int:
    sh, sm = (int(x) for x in start_time.split(":")[:2])
    eh, em = (int(x) for x in end_time.split(":")[:2])
    span = (eh * 60 + em) - (sh * 60 + sm)
    return span if span > 0 else span + 24 * 60


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def slot_status_value(slot: Slot) -> str:
    return slot.status.value if isinstance(slot.status, SlotStatus) else str(slot.status)


def slot_remaining(slot: Slot) -> int:
    return max(0, (slot.capacity or 0) - (slot.booked_count or 0))


def slot_is_reservable(slot: Slot, tz_name: str = DEFAULT_TIMEZONE, now: datetime | None = None) -> bool:
    if not slot.is_active or not slot.published:
        return False
    if slot_status_value(slot) != SlotStatus.AVAILABLE.value:
        return False
    remaining = slot_remaining(slot)
    if remaining <= 0:
        return False
    start_at, _ = slot_local_bounds(slot, tz_name)
    now = now or datetime.now(timezone.utc)
    return start_at > now


def slot_to_dict(
    slot: Slot,
    *,
    service_name: str | None = None,
    branch_name: str | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> dict:
    tz_name = safe_tz_name(timezone_name)
    start_at, end_at = slot_local_bounds(slot, tz_name)
    remaining = slot_remaining(slot)
    available = slot_is_reservable(slot, tz_name, now)
    status_value = slot_status_value(slot)
    return {
        # Contrat web
        "id": slot.id,
        "org_id": slot.org_id,
        "branch_id": slot.branch_id,
        "service_id": slot.service_id,
        "date": slot.date.isoformat() if slot.date else None,
        "start_time": slot.start_time,
        "end_time": slot.end_time,
        "status": status_value,
        "capacity": slot.capacity,
        "booked_count": slot.booked_count,
        "is_active": slot.is_active,
        "created_at": _iso(slot.created_at),
        "updated_at": _iso(slot.updated_at),
        # Extensions B-06 / Tâche 1
        "published": slot.published,
        "resource_id": slot.resource_id,
        # Contrat mobile / superset
        "agency_id": slot.branch_id,
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
        "duration_minutes": duration_minutes_of(slot.start_time, slot.end_time),
        "remaining": remaining,
        "available": available,
        "visitor_status": "open" if status_value in ("available", "booked") else "closed",
        "service_name": service_name,
        "branch_name": branch_name,
        "timezone": tz_name,
    }


def booking_to_dict(
    booking: Booking,
    *,
    slot: Slot | None = None,
    branch: Branch | None = None,
    service_name: str | None = None,
    organization_name: str | None = None,
    requirements: str | None = None,
) -> dict:
    tz_name = branch_timezone_name(branch)
    if slot is not None:
        start_at, end_at = slot_local_bounds(slot, tz_name)
        slot_start_iso = start_at.isoformat()
        slot_end_iso = end_at.isoformat()
        slot_duration = duration_minutes_of(slot.start_time, slot.end_time)
        start_time, end_time = slot.start_time, slot.end_time
        booked_count = slot.booked_count
    else:
        slot_start_iso = slot_end_iso = None
        slot_duration = None
        start_time = end_time = None
        booked_count = None

    status_value = booking.status.value if hasattr(booking.status, "value") else str(booking.status)
    customer_name = booking.customer_name
    return {
        "id": booking.id,
        "org_id": booking.org_id,
        "branch_id": booking.branch_id,
        "service_id": booking.service_id,
        "slot_id": booking.slot_id,
        "date": booking.date.isoformat() if booking.date else None,
        "user_id": booking.user_id,
        "customer_name": customer_name,
        "customer_phone": booking.customer_phone,
        "customer_email": booking.customer_email,
        "status": status_value,
        "notes": booking.notes,
        "created_at": _iso(booking.created_at),
        "updated_at": _iso(booking.updated_at),
        # Extensions RDV / mobile / UX
        "agency_id": booking.branch_id,
        "visitor_label": customer_name,
        "slot_start_at": slot_start_iso,
        "slot_end_at": slot_end_iso,
        "slot_duration_minutes": slot_duration,
        "start_at": slot_start_iso,
        "end_at": slot_end_iso,
        "start_time": start_time,
        "end_time": end_time,
        "slot_booked_count": booked_count,
        "reference_code": booking.reference_code,
        "origin": booking.origin,
        "expires_at": _iso(booking.expires_at),
        "cancelled_at": _iso(booking.cancelled_at),
        "cancelled_by": booking.cancelled_by,
        "cancel_reason": booking.cancel_reason,
        "reminder_sent_at": _iso(booking.reminder_sent_at),
        "linked_ticket_id": booking.linked_ticket_id,
        "branch_name": branch.name if branch else None,
        "branch_address": branch.address if branch else None,
        "branch_city": branch.city if branch else None,
        "branch_latitude": branch.latitude if branch else None,
        "branch_longitude": branch.longitude if branch else None,
        "organization_name": organization_name,
        "service_name": service_name,
        "requirements": requirements,
        "timezone": tz_name,
    }


async def serialize_slots(db: AsyncSession, slots: list[Slot]) -> list[dict]:
    if not slots:
        return []
    branches = {
        b.id: b
        for b in (await db.scalars(select(Branch).where(Branch.id.in_({s.branch_id for s in slots})))).all()
    }
    services = {
        s.id: s
        for s in (await db.scalars(select(Service).where(Service.id.in_({s.service_id for s in slots})))).all()
    }
    now = datetime.now(timezone.utc)
    return [
        slot_to_dict(
            s,
            service_name=services[s.service_id].name if s.service_id in services else None,
            branch_name=branches[s.branch_id].name if s.branch_id in branches else None,
            timezone_name=branch_timezone_name(branches.get(s.branch_id)),
            now=now,
        )
        for s in slots
    ]


async def serialize_bookings(db: AsyncSession, bookings: list[Booking]) -> list[dict]:
    if not bookings:
        return []
    slots = {
        s.id: s
        for s in (await db.scalars(select(Slot).where(Slot.id.in_({b.slot_id for b in bookings})))).all()
    }
    branches = {
        b.id: b
        for b in (await db.scalars(select(Branch).where(Branch.id.in_({b.branch_id for b in bookings})))).all()
    }
    services = {
        s.id: s
        for s in (await db.scalars(select(Service).where(Service.id.in_({b.service_id for b in bookings})))).all()
    }
    org_ids = {b.org_id for b in bookings}
    orgs = {
        o.id: o.name
        for o in (await db.scalars(select(Organization).where(Organization.id.in_(org_ids)))).all()
    } if org_ids else {}
    return [
        booking_to_dict(
            b,
            slot=slots.get(b.slot_id),
            branch=branches.get(b.branch_id),
            service_name=services[b.service_id].name if b.service_id in services else None,
            organization_name=orgs.get(b.org_id),
            requirements=services[b.service_id].requirements if b.service_id in services else None,
        )
        for b in bookings
    ]


async def serialize_booking(db: AsyncSession, booking: Booking) -> dict:
    rows = await serialize_bookings(db, [booking])
    return rows[0]


def parse_date_range(month: str | None, start_date: date | None, end_date: date | None, today: date) -> tuple[date, date]:
    from datetime import timedelta
    if start_date or end_date:
        start = start_date or today
        end = end_date or (start + timedelta(days=30))
    elif month:
        parts = month.split("-")
        year, mon = int(parts[0]), int(parts[1])
        start = date(year, mon, 1)
        end = date(year + 1, 1, 1) - timedelta(days=1) if mon == 12 else date(year, mon + 1, 1) - timedelta(days=1)
    else:
        start = today
        end = today + timedelta(days=30)
    if end < start:
        start, end = end, start
    if (end - start).days > 92:
        end = start + timedelta(days=92)
    return start, end
