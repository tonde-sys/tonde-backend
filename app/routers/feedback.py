"""
Router Feedback — retours utilisateurs de l'application mobile et file de support.

  POST /api/v1/feedback          envoyer un avis, un signalement ou une suggestion
  GET  /api/v1/feedback/mine     historique « Mes retours » (contrat mobile figé)
  GET  /api/v1/feedback          file de traitement — SUPER_ADMIN (équipe TONDE)
  PATCH /api/v1/feedback/{id}    changer le statut — SUPER_ADMIN
  GET  /api/v1/feedback/stats    volume et délai de lecture — SUPER_ADMIN

Les routes client exigent une session : un retour anonyme ne peut être ni suivi
ni rattaché à un passage, et le quota horaire se compte par compte, pas par IP.
Les routes d'administration sont réservées à l'équipe TONDE : les messages sont
des données personnelles et ne doivent pas être lisibles par un agent d'agence.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import (
    get_current_admin_agency,
    get_current_super_admin,
    get_current_user,
)
from app.models.feedback import FeedbackCategory, FeedbackStatus
from app.models.user import User, UserRole
from app.schemas.feedback import CreateFeedbackRequest, UpdateFeedbackStatusRequest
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


@router.get("", summary="File de traitement des retours (support TONDE)")
async def list_feedback_for_admin(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: FeedbackStatus | None = Query(None),
    category: FeedbackCategory | None = Query(None),
    org_id: str | None = Query(None),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    admin: User = Depends(get_current_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Retours de toutes les organisations, les plus récents d'abord.

    Filtres combinables : `status`, `category`, `org_id`, `date_from`, `date_to`.
    `org_id` absent signifie « toutes », y compris les retours sans organisation
    (clients inscrits par téléphone). Les autres rôles reçoivent 403 : un agent
    d'agence ne doit pas lire les signalements des autres institutions.
    """
    data = await FeedbackService(db).list_for_admin(
        page=page,
        page_size=page_size,
        status=status,
        category=category,
        org_id=org_id,
        date_from=date_from,
        date_to=date_to,
    )
    return {"success": True, "data": data}


@router.get("/organization", summary="Retours de mon organisation (poste de guichet)")
async def list_feedback_for_organization(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: FeedbackStatus | None = Query(None),
    admin: User = Depends(get_current_admin_agency),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """File de traitement visible par un responsable d'agence ou d'organisation.

    Le périmètre est derivé du jeton, jamais d'un `org_id` envoyé par le client :
    c'est ce qui distingue cette route de la file globale `GET /feedback`.
    `SUPER_ADMIN` n'a pas d'organisation et conserve la vue de toutes les
    institutions sur cette route également.
    """
    org_id = None if admin.role == UserRole.SUPER_ADMIN else admin.org_id
    if org_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ORGANIZATION_REQUIRED",
                "message": "Ce compte n'est rattaché à aucune organisation.",
            },
        )
    data = await FeedbackService(db).list_for_organization(
        org_id, page=page, page_size=page_size, status=status
    )
    return {"success": True, "data": data}


@router.patch("/organization/{feedback_id}", summary="Traiter un retour de mon organisation")
async def update_organization_feedback_status(
    feedback_id: str,
    body: UpdateFeedbackStatusRequest,
    admin: User = Depends(get_current_admin_agency),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Fait avancer un retour de l'organisation de l'acteur.

    La vérification d'appartenance est faite dans le service : un retour d'une
    autre institution répond 404, sans laisser deviner son existence.
    """
    data = await FeedbackService(db).change_status(
        feedback_id, FeedbackStatus(body.status), admin
    )
    return {"success": True, "data": data}


@router.get("/stats", summary="Statistiques de traitement des retours")
async def feedback_stats(
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    org_id: str | None = Query(None),
    admin: User = Depends(get_current_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Volume par catégorie et par statut, et délai médian de lecture.

    `org_id` absent agrège toutes les organisations, comme la liste : le
    SUPER_ADMIN n'a pas d'organisation propre et les retours sans organisation
    doivent rester visibles.
    """
    data = await FeedbackService(db).get_stats(
        date_from=date_from, date_to=date_to, org_id=org_id
    )
    return {"success": True, "data": data}


@router.patch("/{feedback_id}", summary="Changer le statut d'un retour")
async def update_feedback_status(
    feedback_id: str,
    body: UpdateFeedbackStatusRequest,
    admin: User = Depends(get_current_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Fait évoluer le statut selon les transitions autorisées.

    `RECEIVED → READ`, `READ → RESOLVED` et `RECEIVED → RESOLVED` sont permis.
    Toute autre transition répond 409 `FEEDBACK_INVALID_TRANSITION`. Le premier
    passage en READ renseigne `read_at`, que le client voit dans `/mine`.
    """
    data = await FeedbackService(db).change_status(feedback_id, FeedbackStatus(body.status), admin)
    return {"success": True, "data": data}
