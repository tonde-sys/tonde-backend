"""
Router RDV Stats — /api/v1/organizations/{org_id}/branches/{branch_id}/rdv/stats

Statistiques des rendez-vous pour une agence.
Sécurité : staff via get_current_supervisor + assert_branch_access.
"""
from fastapi import APIRouter, Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access
from app.core.database import get_db
from app.core.deps import get_current_supervisor
from app.models.user import User
from app.models.slot import Booking, BookingStatus

router = APIRouter()


@router.get("/stats", summary="Statistiques RDV d'une agence")
async def rdv_stats(
    org_id: str,
    branch_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)

    total = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
            )
        )
        or 0
    )
    confirmed = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
                Booking.status == BookingStatus.CONFIRMED,
            )
        )
        or 0
    )
    cancelled = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
                Booking.status == BookingStatus.CANCELLED,
            )
        )
        or 0
    )
    completed = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
                Booking.status == BookingStatus.COMPLETED,
            )
        )
        or 0
    )
    absent = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
                Booking.status == BookingStatus.ABSENT,
            )
        )
        or 0
    )
    pending = (
        await db.scalar(
            select(func.count(Booking.id)).where(
                Booking.org_id == org_id,
                Booking.branch_id == branch_id,
                Booking.status == BookingStatus.PENDING,
            )
        )
        or 0
    )

    return {
        "success": True,
        "data": {
            "total": total,
            "confirmed": confirmed,
            "cancelled": cancelled,
            "completed": completed,
            "absent": absent,
            "pending": pending,
            "completion_rate": round(completed / total, 2) if total > 0 else 0.0,
        },
    }
