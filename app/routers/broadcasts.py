"""
Messages d'agence à la salle d'attente.

    POST   /organizations/{org_id}/branches/{branch_id}/broadcast   publier / remplacer
    GET    /organizations/{org_id}/branches/{branch_id}/broadcast   message en cours
    DELETE /organizations/{org_id}/branches/{branch_id}/broadcast   retirer

Réservé au superviseur et au-dessus, dans le périmètre de ses agences
(`assert_branch_access`) : un message touche tous les clients de la salle.
"""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_supervisor
from app.core.middlewares import limiter
from app.models.user import User
from app.services.broadcast_service import (
    BROADCAST_LEVELS, DEFAULT_TTL_MINUTES, MAX_MESSAGE_LENGTH, MAX_TTL_MINUTES,
    BroadcastService,
)

router = APIRouter()


class BroadcastRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_LENGTH)
    level: str = "info"
    ttl_minutes: int = Field(default=DEFAULT_TTL_MINUTES, ge=5, le=MAX_TTL_MINUTES)

    @field_validator("message")
    @classmethod
    def strip_message(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("Le message est vide")
        return value

    @field_validator("level")
    @classmethod
    def validate_level(cls, value: str) -> str:
        if value not in BROADCAST_LEVELS:
            raise ValueError(f"Niveau inconnu : {value}")
        return value


@router.post("/{org_id}/branches/{branch_id}/broadcast", summary="Diffuser un message à la salle d'attente")
@limiter.limit("10/minute")
async def publish_broadcast(
    request: Request,
    org_id: str,
    branch_id: str,
    body: BroadcastRequest,
    current_user: User = Depends(get_current_supervisor),
    db: AsyncSession = Depends(get_db),
):
    return await BroadcastService(db).publish(
        current_user, org_id, branch_id, body.message, body.level, body.ttl_minutes
    )


@router.get("/{org_id}/branches/{branch_id}/broadcast", summary="Message en cours de l'agence")
async def get_broadcast(
    org_id: str,
    branch_id: str,
    current_user: User = Depends(get_current_supervisor),
    db: AsyncSession = Depends(get_db),
):
    return {"data": await BroadcastService(db).get(current_user, org_id, branch_id)}


@router.delete("/{org_id}/branches/{branch_id}/broadcast", summary="Retirer le message de l'agence")
async def clear_broadcast(
    org_id: str,
    branch_id: str,
    current_user: User = Depends(get_current_supervisor),
    db: AsyncSession = Depends(get_db),
):
    return await BroadcastService(db).clear(current_user, org_id, branch_id)
