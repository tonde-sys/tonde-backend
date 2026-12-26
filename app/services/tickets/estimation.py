"""Prévision d'attente (ETA) — extrait de `app/services/ticket_service.py` (B-04, lot 11).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié.
"""
import logging

from sqlalchemy import func, select

from app.models.branch import Service
from app.models.eta import EtaServiceProfile
from app.models.ticket import Ticket, TicketStatus
from app.services.eta_service import EtaEstimator, ServiceQueueEstimate

logger = logging.getLogger(__name__)


class TicketEstimationMixin:
    """Estimation d'attente par service et durées moyennes observées."""

    # ══ ETA ════════════════════════════════════════════════════════════════════

    async def estimate_service_queues(
        self, services: list[Service], *, include_ticket_details: bool = True
    ) -> dict[str, ServiceQueueEstimate]:
        """Retourne les ETA groupées, avec état indisponible explicite."""
        return await EtaEstimator(self.db).estimate_many(
            services, include_ticket_details=include_ticket_details
        )

    async def estimate_ticket_wait_minutes(
        self,
        ticket: Ticket,
        service: Service | None,
        *,
        persist_forecast: bool = False,
        return_estimate: bool = False,
    ) -> int | None | ServiceQueueEstimate:
        """Prévoit l'attente restante à partir de l'état opérationnel courant.

        Une absence de capacité opérationnelle ou une erreur temporaire de calcul
        renvoie `None` : la position seule ne décrit pas la capacité disponible.

        Le calcul reste toujours en mémoire ici. `persist_forecast` n'est plus
        utilisé par le chemin de lecture : la persistance est une écriture
        séparée, déclenchée par les mutations de file (`_publish_queue_snapshot`).
        `return_estimate` permet au reader de récupérer les métadonnées de la
        prévision calculée sans relire une ligne `EtaPrediction` périmée.
        """
        if ticket.status != TicketStatus.WAITING or service is None:
            return ticket.estimated_wait_minutes or 0
        try:
            estimate = (await EtaEstimator(self.db).estimate_many(
                [service], persist_forecasts=persist_forecast
            )).get(service.id)
            if estimate is not None:
                if return_estimate:
                    return estimate
                return estimate.ticket_minutes.get(ticket.id)
        except Exception as exc:  # noqa: BLE001 — ETA ne doit jamais casser le ticket
            logger.warning(
                f"ETA dynamique indisponible pour {ticket.number} ({exc}); aucune prévision n'est publiée"
            )
            return None

    async def _avg_service_seconds(self, service_id: str | None, default_minutes: int) -> int:
        """Lit l'EWMA persisté; tant que le seuil n'est pas atteint, utilise la config."""
        if not service_id:
            return max(0, default_minutes) * 60
        service = (await self.db.execute(
            select(Service).where(Service.id == service_id)
        )).scalar_one_or_none()
        if service is None:
            return max(0, default_minutes) * 60
        from app.models.eta import EtaServiceProfile
        profile = (await self.db.execute(
            select(EtaServiceProfile).where(
                EtaServiceProfile.org_id == service.org_id,
                EtaServiceProfile.service_id == service_id,
            )
        )).scalar_one_or_none()
        if profile and profile.sample_count >= service.eta_min_service_samples:
            return max(0, int(round(profile.ewma_seconds)))
        return max(0, service.avg_duration_minutes) * 60

    async def avg_service_seconds_batch(self, services: list[Service]) -> dict[str, int]:
        """
        Variante GROUPÉE de `_avg_service_seconds` : une requête pour N services.

        `_avg_service_seconds` interroge la base une fois par service. Sur l'écran
        de salle — appelé toutes les 7 s par chaque poste de l'agence — cela fait
        N requêtes par appel et par poste. La fenêtre glissante est reconstruite
        avec `row_number()` (SQLite ≥ 3.25 et PostgreSQL savent le faire), ce qui
        ramène le coût à une seule requête quel que soit le nombre de services.

        Args:
            services: Services à évaluer (chacun fournit sa durée par défaut)

        Returns:
            dict service_id → durée moyenne en secondes
        """
        if not services:
            return {}

        ids = [service.id for service in services]
        org_ids = {service.org_id for service in services if service.org_id}
        profiles = (await self.db.execute(
            select(EtaServiceProfile).where(
                EtaServiceProfile.org_id.in_(org_ids),
                EtaServiceProfile.service_id.in_(ids),
            )
        )).scalars().all() if org_ids else []
        by_id = {profile.service_id: profile for profile in profiles}
        return {
            service.id: max(0, int(round(by_id[service.id].ewma_seconds)))
            if service.id in by_id and by_id[service.id].sample_count >= service.eta_min_service_samples
            else max(0, service.avg_duration_minutes) * 60
            for service in services
        }

    # ══ Repli base (Redis indisponible) ══════════════════════════════════════

    async def _count_waiting_in_db(self, service_id: str) -> int:
        """Nombre de tickets WAITING d'un service, lu en base (repli quand Redis est absent)."""
        try:
            return (await self.db.execute(
                select(func.count(Ticket.id)).where(
                    Ticket.service_id == service_id,
                    Ticket.status == TicketStatus.WAITING,
                )
            )).scalar() or 0
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Comptage d'attente en base impossible (service={service_id}): {exc}")
            return 0
