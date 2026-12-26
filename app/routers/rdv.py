"""
Router RDV Stats — statistiques des rendez-vous d'une agence.

URL canonique (attendue par tonde-web) :
  GET /api/v1/organizations/{org_id}/branches/{branch_id}/rdv/stats
Alias guide §7 :
  GET /api/v1/organizations/{org_id}/agencies/{agency_id}/rdv/stats
"""
from collections import defaultdict

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access, assert_module_access, forbidden
from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.branch import Service
from app.models.slot import Booking, BookingStatus
from app.models.user import User, UserRole

router = APIRouter()


async def _compute_stats(db: AsyncSession, org_id: str, branch_id: str) -> dict:
    statuses = {
        "confirmed": BookingStatus.CONFIRMED,
        "cancelled": BookingStatus.CANCELLED,
        "completed": BookingStatus.COMPLETED,
        "absent": BookingStatus.ABSENT,
        "pending": BookingStatus.PENDING,
    }
    total = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
            )
        )
        or 0
    )
    counts = {}
    for key, enum_value in statuses.items():
        counts[key] = (
            await db.scalar(
                select(func.count(Booking.id)).where(
                    Booking.org_id == org_id,
                    Booking.branch_id == branch_id,
                    Booking.status == enum_value,
                )
            )
            or 0
        )

    # Détail par service (guide §7 : occupation / absence par service).
    service_rows = (await db.execute(
        select(Booking.service_id, Booking.status, func.count(Booking.id))
        .where(Booking.org_id == org_id, Booking.branch_id == branch_id)
        .group_by(Booking.service_id, Booking.status)
    )).all()
    by_service_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0})
    for sid, st, cnt in service_rows:
        st_val = st.value if hasattr(st, "value") else str(st)
        by_service_counts[sid]["total"] += cnt
        by_service_counts[sid][st_val] = by_service_counts[sid].get(st_val, 0) + cnt
    services = (await db.scalars(
        select(Service).where(Service.branch_id == branch_id, Service.org_id == org_id)
    )).all() if service_rows else []
    names = {s.id: s.name for s in services}
    by_service = [
        {
            "service_id": sid,
            "service_name": names.get(sid, ""),
            **vals,
        }
        for sid, vals in sorted(by_service_counts.items())
    ]

    return {
        "total": total,
        "confirmed": counts["confirmed"],
        "cancelled": counts["cancelled"],
        "completed": counts["completed"],
        "absent": counts["absent"],
        "pending": counts["pending"],
        "completion_rate": round(counts["completed"] / total, 2) if total > 0 else 0.0,
        "absence_rate": round(counts["absent"] / total, 2) if total > 0 else 0.0,
        "by_service": by_service,
    }


async def _stats_guard(db: AsyncSession, user: User, org_id: str, branch_id: str) -> None:
    if user.role == UserRole.CLIENT:
        raise forbidden("Réservé au personnel de l'institution", code="STAFF_ONLY")
    await assert_branch_access(db, user, org_id, branch_id)
    await assert_module_access(db, user, org_id, "rdv", permission="view")


@router.get("/organizations/{org_id}/branches/{branch_id}/rdv/stats", summary="Statistiques RDV d'une agence")
async def rdv_stats(
    org_id: str,
    branch_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    await _stats_guard(db, current_user, org_id, branch_id)
    return {"success": True, "data": await _compute_stats(db, org_id, branch_id)}


@router.get("/organizations/{org_id}/agencies/{agency_id}/rdv/stats", include_in_schema=False)
async def rdv_stats_agency_alias(
    org_id: str,
    agency_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await rdv_stats(org_id, agency_id, db, current_user)
