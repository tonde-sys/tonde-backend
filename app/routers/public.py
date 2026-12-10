"""
Router Public — endpoints sans authentification pour la salle d'attente.

  GET /api/v1/branches/{branch_id}/display       écran TV / QR d'agence
  WS  /api/v1/branches/{branch_id}/display/ws    push écran TV

Aucune donnée personnelle n'est exposée. Limité en débit par IP.
"""
import json

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal, get_db
from app.core.middlewares import check_ws_rate_limit, limiter
from app.schemas.organization import PublicOrganizationResponse
from app.services.public_service import PublicQueueService
from app.websocket.queue_ws import ws_manager

router = APIRouter()


@router.get(
    "/public/organizations",
    summary="Organisations actives (public — mobile)",
    response_model=dict[str, bool | list[PublicOrganizationResponse]],
)
@limiter.limit("60/minute")
async def list_public_organizations(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Organisations actives, sans authentification.

    Sous `/public/` et non à la racine : `/organizations` est déjà pris par le
    router d'administration, qui répond 403 à un client. Deux routes de même
    chemin ne peuvent pas coexister, et la première déclarée gagne — la version
    publique serait silencieusement inatteignable.

    Aucune donnée personnelle : ni code d'invitation, ni statistique d'usage.
    Seul le bloc `support` (téléphone, WhatsApp, e-mail, horaires) est exposé :
    l'institution le publie volontairement pour que le client puisse la joindre
    (L6). Ce contrat est vérifié par `PublicOrganizationResponse`.
    """
    return {"success": True, "data": await PublicQueueService(db).list_organizations()}


@router.get(
    "/public/organizations/{org_id}/branches",
    summary="Agences actives d'une organisation (public — mobile)",
)
@limiter.limit("60/minute")
async def list_public_branches(
    request: Request,
    org_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Agences actives d'une organisation, avec le nombre de personnes en attente.

    Même raison d'être que la route ci-dessus : `/{org_id}/branches` exige un
    rôle administrateur, donc l'écran « choisir une agence » du mobile restait
    vide pour un client.

    `waiting_count` est un agrégat lu en base — aucune donnée de ticket, aucun
    numéro, aucune position ne sort ici.
    """
    return {"success": True, "data": await PublicQueueService(db).list_branches(org_id)}


@router.get("/branches/{branch_id}/display", summary="Écran de salle d'attente (public)")
@limiter.limit("120/minute")
async def branch_display(
    request: Request,
    branch_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    État public d'une agence : numéro en cours à chaque guichet ouvert, et pour chaque
    service le nombre de personnes en attente et l'attente estimée.

    Sert l'écran TV de la salle (mis à jour en direct par WebSocket) et le scan du QR de
    l'agence (le client voit les services disponibles avant de prendre un ticket).
    """
    return {"success": True, "data": await PublicQueueService(db).get_branch_display(branch_id)}


@router.websocket("/branches/{branch_id}/display/ws")
async def branch_display_websocket(websocket: WebSocket, branch_id: str) -> None:
    """
    Flux push public pour l'écran de salle d'une agence.

    Envoie un snapshot à la connexion, puis les événements publics de salle et
    les invalidations de file. Après une invalidation, le client recharge
    `GET /branches/{branch_id}/display` pour obtenir l'état agrégé à jour.
    """
    if not await check_ws_rate_limit(websocket):
        await websocket.close(code=4029, reason="Trop de connexions")
        return

    if not await ws_manager.connect_display(websocket, branch_id):
        await websocket.close(code=4029, reason="Limite d’écrans atteinte")
        return

    async def send_snapshot() -> None:
        async with AsyncSessionLocal() as session:
            snapshot = await PublicQueueService(session).get_branch_display(branch_id)
        await websocket.send_text(json.dumps({
            "type": "display_snapshot",
            "data": snapshot,
        }, default=str))

    try:
        await websocket.send_text('{"type": "connected", "message": "Écran connecté"}')
        await send_snapshot()

        while True:
            data = (await websocket.receive_text()).strip()
            if data == "ping":
                await websocket.send_text('{"type": "pong"}')
            elif data == "sync":
                await send_snapshot()

    except HTTPException as exc:
        if exc.status_code == 404:
            await websocket.close(code=4004, reason="Agence introuvable")
            return
        raise
    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.disconnect_display(branch_id, websocket)
