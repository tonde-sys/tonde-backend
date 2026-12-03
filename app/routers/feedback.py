"""
Router Feedback — retours utilisateurs de l'application mobile.

  POST  /api/v1/feedback        envoyer un avis, un signalement ou une suggestion
  GET   /api/v1/feedback/mine   historique « Mes retours »
  GET   /api/v1/feedback        file de traitement du support (staff)
  PATCH /api/v1/feedback/{id}   marquer un retour lu ou traité (staff)

Les deux routes client exigent une session : un retour anonyme ne peut être ni
suivi ni rattaché à un passage, et le quota horaire se compte par compte, pas
par IP.

Les deux routes staff existent parce que les retours n'étaient consultables que
par e-mail : un message envoyé quand la boîte SMTP était mal configurée
n'existait plus nulle part, alors qu'il était bien en base. Une file de
traitement rend le statut utile — « reçu » ne veut dire quelque chose que si
quelqu'un peut le faire passer à « traité ».
"""
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_agent, get_current_user
from app.models.user import User
from app.schemas.feedback import CreateFeedbackRequest
from app.services.feedback_service import FeedbackService

router = APIRouter()


@router.post("", status_code=201, summary="Envoyer un retour")
async def create_feedback(
    body: CreateFeedbackRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Enregistre un avis, un signalement de bug ou une suggestion.

    Refus possibles, tous porteurs d'un code métier pour que l'application
    affiche un message utile plutôt qu'un échec générique :

    - `FEEDBACK_RATE_LIMITED` (429) : cinq retours déjà envoyés dans l'heure
    - `FEEDBACK_ALREADY_SENT` (409) : même catégorie déjà signalée sur ce ticket
    - `TICKET_NOT_FOUND` (404) : ticket inexistant ou appartenant à quelqu'un d'autre
    - `ORGANIZATION_NOT_FOUND` (404) : organisation inexistante
    """
    data = await FeedbackService(db).create(current_user, body)
    return {"success": True, "data": data}


@router.get("/mine", summary="Mes retours")
async def list_my_feedback(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Historique paginé des retours envoyés par l'utilisateur connecté."""
    data = await FeedbackService(db).list_for_user(current_user.id, page, page_size)
    return {"success": True, "data": data}


class UpdateFeedbackStatusRequest(BaseModel):
    """Nouveau statut d'un retour. Le vocabulaire est celui du support."""

    status: str


@router.get("", summary="Retours à traiter (staff)")
async def list_feedback_for_staff(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: str | None = Query(
        None, alias="status", description="received, read ou resolved"
    ),
    current_user: User = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    File de traitement : les retours visibles par l'agent connecté.

    Un agent de guichet ne voit que son organisation ; un administrateur voit
    aussi les retours sur l'application elle-même (ceux sans organisation).
    Le bloc `counts` donne le nombre par statut, pour afficher le badge « non
    lus » sans requête supplémentaire.
    """
    data = await FeedbackService(db).list_for_staff(
        current_user, page, page_size, status_filter
    )
    return {"success": True, "data": data}


@router.patch("/{feedback_id}", summary="Marquer un retour lu ou traité")
async def update_feedback_status(
    feedback_id: str,
    body: UpdateFeedbackStatusRequest,
    current_user: User = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Fait avancer un retour dans la file de traitement.

    404 si le retour n'existe pas ou appartient à une autre organisation —
    même réponse dans les deux cas, pour ne pas laisser sonder les identifiants.
    """
    data = await FeedbackService(db).set_status(current_user, feedback_id, body.status)
    return {"success": True, "data": data}
