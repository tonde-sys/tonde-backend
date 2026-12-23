"""
QueueScheduler — tâches de fond du Queue Engine (sans Celery).

Fonctions :
  1. Avertissement « présentez-vous » (ABSENT_WARNING_SECONDS après l'appel)
  2. Passage automatique CALLED → ABSENT (ABSENT_TIMEOUT_SECONDS après l'appel)
  3. Maintenance périodique : expiration des tickets bloqués (WAITING trop ancien,
     ABSENT hors fenêtre de retour, SERVING oublié, INCOMPLETE non résolu) et
     alertes d'attente longue (Rules Engine)

Conçu pour tourner sur PLUSIEURS instances de l'API en parallèle :
  - les échéances vivent dans des ZSET Redis ; ZREM sert de verrou atomique, donc
    une échéance n'est traitée que par UNE instance ;
  - la maintenance est protégée par un marqueur SET NX : une seule instance par intervalle.

Au démarrage : les files Redis et les échéances sont reconstruites depuis PostgreSQL
(Redis est un accélérateur, la base est la vérité).
"""
import asyncio
import logging
import time
from typing import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import (
    DEADLINE_ABSENT,
    DEADLINE_WARNING,
    claim_due_deadlines,
    mark_once,
)
from app.services.eta_service import EtaEstimator
from app.services.outbox import OutboxService
from app.services.qape_recovery import claim_expired, reconcile_one
import uuid
from app.services.ticket_service import TicketService

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AsyncSession]


class QueueScheduler:
    """Boucle de fond : traite les échéances toutes les SCHEDULER_INTERVAL_SECONDS secondes."""

    def __init__(self, session_factory: SessionFactory = AsyncSessionLocal) -> None:
        self._session_factory = session_factory
        self._task: asyncio.Task | None = None
        self._stopping = False
        self.last_run_at: float | None = None
        self.last_error: str | None = None
        # Instant de démarrage de la boucle (après le warm-up). Sert de référence
        # à la sonde de santé tant que `last_run_at` est encore vide : sans lui,
        # une instance qui vient de démarrer paraîtrait « scheduler mort ».
        self.started_at: float | None = None

    # ── Cycle de vie ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Reconstruit l'état depuis la base, puis lance la boucle de fond."""
        await self.warm_up()
        self._stopping = False
        self.started_at = time.time()
        self._task = asyncio.create_task(self._loop(), name="queue-scheduler")
        logger.info(
            f"Scheduler démarré (échéances toutes les {settings.SCHEDULER_INTERVAL_SECONDS}s, "
            f"absent après {settings.ABSENT_TIMEOUT_SECONDS}s)"
        )

    async def stop(self) -> None:
        """Arrête la boucle proprement."""
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Scheduler arrêté")

    @property
    def is_running(self) -> bool:
        """True si la boucle de fond tourne."""
        return self._task is not None and not self._task.done()

    async def warm_up(self) -> dict[str, int]:
        """
        Reconstruit les files Redis et les échéances depuis PostgreSQL.

        Ne lève jamais : un échec ici ne doit pas empêcher l'API de démarrer
        (l'auto-réparation par ticket prend le relais).
        """
        try:
            async with self._session_factory() as session:
                service = TicketService(session)
                queued = await service.rebuild_queue()
                deadlines = await service.rebuild_deadlines()
            logger.info(f"Warm-up : {queued} ticket(s) remis en file, {deadlines} échéance(s) reprogrammée(s)")
            return {"queued": queued, "deadlines": deadlines}
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Warm-up du Queue Engine échoué (non bloquant) : {exc}")
            return {"queued": 0, "deadlines": 0}

    # ── Boucle ────────────────────────────────────────────────────────────────

    async def _loop(self) -> None:
        """Exécute run_once() en continu ; une erreur n'arrête jamais la boucle."""
        while not self._stopping:
            try:
                await self.run_once()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                logger.error(f"Scheduler : erreur d'itération (la boucle continue) : {exc}", exc_info=True)
            await asyncio.sleep(settings.SCHEDULER_INTERVAL_SECONDS)

    async def run_once(self, now_ts: float | None = None) -> dict[str, int]:
        """
        Traite UNE itération : avertissements, absences automatiques, maintenance.

        Args:
            now_ts: Instant de référence (timestamp UNIX) — injectable pour les tests

        Returns:
            Compteurs : warnings, absent, expired, alerts
        """
        now_ts = now_ts if now_ts is not None else time.time()
        self.last_run_at = now_ts
        stats = {"warnings": 0, "absent": 0, "expired": 0, "alerts": 0,
                 "eta_milestones": 0, "forecasts": 0, "repaired": 0, "published": 0}

        # PostgreSQL leasing (SKIP LOCKED) works even when Redis is unavailable.
        # Separate sessions ensure a claim is durable before any Redis call.
        try:
            owner = str(uuid.uuid4())
            async with self._session_factory() as claim_session:
                claims = await claim_expired(claim_session, owner=owner, limit=20)
            for operation_id, epoch in claims:
                try:
                    async with self._session_factory() as recovery_session:
                        await reconcile_one(recovery_session, operation_id, owner, epoch)
                except Exception:
                    logger.exception('QAPE recovery failed operation=%s', operation_id)
        except Exception:
            logger.exception('QAPE recovery scan failed (check migration 017)')

        # Maintenance RDV (Lot B, Tâche 6) : expiration des `pending` à TTL,
        # rappels et absences automatiques. Placée AVANT les échéances Redis et
        # hors de `mark_once` : elle s'appuie sur des `UPDATE ... WHERE` avec
        # rowcount (sûrs en multi-instances) et continue même si Redis est down.
        try:
            from app.services.booking_notifications import run_booking_maintenance

            async with self._session_factory() as rdv_session:
                rdv_stats = await run_booking_maintenance(rdv_session)
                stats.update(rdv_stats)
        except Exception as exc:  # noqa: BLE001 — une passe RDV n'arrête jamais le scheduler
            logger.error(f"Scheduler : maintenance RDV échouée : {exc}", exc_info=True)

        for org_id, ticket_id in await claim_due_deadlines(DEADLINE_WARNING, now_ts):
            if await self._safely(org_id, ticket_id, "avertissement", "send_absent_warning"):
                stats["warnings"] += 1

        for org_id, ticket_id in await claim_due_deadlines(DEADLINE_ABSENT, now_ts):
            if await self._safely(org_id, ticket_id, "absence automatique", "auto_mark_absent"):
                stats["absent"] += 1

        # Maintenance : une seule instance par intervalle (marqueur SET NX)
        if await mark_once("maintenance", max(1, settings.MAINTENANCE_INTERVAL_SECONDS - 1)):
            try:
                async with self._session_factory() as session:
                    service = TicketService(session)
                    expired = await service.expire_stale_tickets()
                    stats["expired"] = sum(expired.values())
                    stats["alerts"] = await service.alert_long_waits()
                    stats["eta_milestones"] = await service.alert_eta_milestones()
                    # Auto-réparation des files (constat P1-11) : tout ticket WAITING
                    # absent du ZSET y est réinséré avec son score d'origine.
                    # PostgreSQL reste la source de vérité ; ZADD NX ne touche
                    # jamais un score déjà présent. Le périmètre est restreint aux
                    # agences ouvertes pour éviter un scan complet de `tickets`.
                    stats["repaired"] = await service.repair_open_branches()
                    if stats["repaired"]:
                        logger.warning(
                            f"Scheduler : {stats['repaired']} ticket(s) WAITING absents "
                            f"de la file Redis ont été réinsérés"
                        )
                    # Rejeu des événements temps réel dont la diffusion a échoué
                    # au moment du commit (migration 014). C'est la moitié
                    # « garantie » de l'Outbox : sans ce passage, une ligne en
                    # attente le resterait indéfiniment.
                    stats["published"] = await OutboxService(session).dispatch()
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Scheduler : maintenance échouée : {exc}", exc_info=True)

        # Persistance des prévisions ETA (lot 4) : écriture séparée de la lecture.
        # Après la maintenance, pour ne jamais retarder les transitions métier
        # (absence, expiration) si un calcul de prévision s'allonge.
        if await mark_once("forecasts", max(1, settings.MAINTENANCE_INTERVAL_SECONDS - 1)):
            try:
                async with self._session_factory() as forecast_session:
                    stats["forecasts"] = await EtaEstimator(forecast_session).persist_due_forecasts()
            except Exception as exc:  # noqa: BLE001 — une prévision n'est jamais critique
                logger.warning(f"Scheduler : persistance des prévisions échouée : {exc}")

        return stats

    async def _safely(self, org_id: str, ticket_id: str, label: str, method: str) -> bool:
        """
        Applique une action planifiée sur un ticket dans sa propre session.

        Un ticket en erreur est journalisé puis ignoré : il ne doit jamais empêcher
        le traitement des suivants. Retourne True si l'action a eu un effet.
        """
        try:
            async with self._session_factory() as session:
                return bool(await getattr(TicketService(session), method)(org_id, ticket_id))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Scheduler : {label} échouée pour ticket={ticket_id} : {exc}")
            return False
