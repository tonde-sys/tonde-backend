"""
Messages de l'agence à la salle d'attente (`broadcast_message`).

L'événement existait dans le contrat WebSocket mais aucune route ne le
publiait : une agence ne pouvait pas prévenir ses clients d'une coupure de
réseau, d'un guichet fermé ou d'une fermeture anticipée.

Un message est :
  - PUBLIÉ en direct à tous les mobiles qui suivent un ticket de l'agence ;
  - CONSERVÉ dans Redis le temps de sa validité, pour qu'un mobile qui se
    (re)connecte le reçoive dans son snapshot — sinon un client arrivé cinq
    minutes après l'annonce ne la verrait jamais.

Un seul message par agence : le suivant remplace le précédent. Le retrait est
lui aussi diffusé (`message: null`), pour que les écrans l'effacent.
"""
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access
from app.core.redis import get_redis
from app.models.audit_log import AuditAction
from app.models.user import User
from app.services.audit_service import AuditService
from app.websocket.events import EventType
from app.websocket.publisher import publish_event

logger = logging.getLogger(__name__)

BROADCAST_LEVELS = ("info", "warning", "urgent")
MAX_MESSAGE_LENGTH = 280
DEFAULT_TTL_MINUTES = 60
MAX_TTL_MINUTES = 12 * 60


def _key(agency_id: str) -> str:
    return f"tonde:broadcast:{agency_id}"


async def current_broadcast(agency_id: str) -> dict | None:
    """Message en cours de l'agence, ou None. Ne lève jamais (Redis en panne → None)."""
    try:
        raw = await (await get_redis()).get(_key(agency_id))
    except Exception as exc:  # noqa: BLE001 — l'affichage ne casse pas le suivi
        logger.warning(f"Message d'agence illisible ({agency_id}) : {exc}")
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class BroadcastService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def publish(
        self,
        actor: User,
        org_id: str,
        branch_id: str,
        message: str,
        level: str = "info",
        ttl_minutes: int = DEFAULT_TTL_MINUTES,
    ) -> dict:
        """Publie (ou remplace) le message de l'agence et le diffuse en direct."""
        branch = await assert_branch_access(self.db, actor, org_id, branch_id)
        now = datetime.now(timezone.utc)
        payload = {
            "id": str(uuid.uuid4()),
            "agency_id": branch.id,
            "message": message,
            "level": level,
            "sent_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat(),
        }
        await (await get_redis()).set(
            _key(branch.id), json.dumps(payload), ex=ttl_minutes * 60
        )
        await AuditService(self.db).log(
            org_id=branch.org_id, action=AuditAction.BROADCAST_SENT,
            actor_id=actor.id, actor_role=actor.role.value,
            target_type="branch", target_id=branch.id,
            extra={"level": level, "ttl_minutes": ttl_minutes, "length": len(message)},
        )
        await publish_event(branch.org_id, {"type": EventType.BROADCAST_MESSAGE.value, **payload})
        return payload

    async def clear(self, actor: User, org_id: str, branch_id: str) -> dict:
        """Retire le message en cours ; les écrans l'effacent aussitôt."""
        branch = await assert_branch_access(self.db, actor, org_id, branch_id)
        await (await get_redis()).delete(_key(branch.id))
        await publish_event(branch.org_id, {
            "type": EventType.BROADCAST_MESSAGE.value,
            "agency_id": branch.id,
            "message": None,
        })
        return {"success": True}

    async def get(self, actor: User, org_id: str, branch_id: str) -> dict | None:
        branch = await assert_branch_access(self.db, actor, org_id, branch_id)
        return await current_broadcast(branch.id)
