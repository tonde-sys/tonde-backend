"""
Service Feedback — envoi et consultation des retours utilisateurs.

Trois règles portent tout le reste :

1. **Quota horaire par utilisateur, pas par IP.** Un cybercafé de Bujumbura fait
   sortir des dizaines de clients derrière la même adresse : une limite par IP
   punirait des gens qui n'ont rien fait. Cinq retours par heure et par compte
   suffisent largement à un usage honnête, et bloquent un envoi en boucle.

2. **Un seul retour par ticket et par catégorie.** Sans cela, un utilisateur
   mécontent peut noyer le support en renvoyant cinquante fois le même
   signalement sur le même passage. La règle est portée par le service et non
   par un index unique : `ticket_id` est nullable, et un index unique partiel
   PostgreSQL ne protégerait que les lignes non nulles — donc pas les retours
   sur l'application elle-même, qui sont justement ceux qu'on veut pouvoir
   répéter au fil des versions.

3. **Aucune confiance dans les identifiants envoyés.** `ticket_id` doit
   appartenir à l'appelant, `org_id` doit exister. Un client modifié ne doit pas
   pouvoir rattacher son retour au passage de quelqu'un d'autre.
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.audit_log import AuditAction
from app.models.feedback import Feedback, FeedbackCategory, FeedbackStatus
from app.models.organization import Organization
from app.models.ticket import Ticket
from app.models.user import User, UserRole
from app.schemas.feedback import CreateFeedbackRequest
from app.services import email_gateway
from app.services.audit_service import AuditService

logger = logging.getLogger(__name__)

# Cinq retours par heure et par compte : voir la règle 1 du docstring.
HOURLY_QUOTA = 5
QUOTA_WINDOW = timedelta(hours=1)

# Transitions autorisées — source unique pour la file de traitement (Lot 2).
# Un état terminal (RESOLVED) ne peut plus bouger : rouvrir un dossier classé
# par erreur se fait en créant un nouveau retour, pas en réécrivant l'histoire.
ALLOWED_STATUS_TRANSITIONS: dict[FeedbackStatus, set[FeedbackStatus]] = {
    FeedbackStatus.RECEIVED: {FeedbackStatus.READ, FeedbackStatus.RESOLVED},
    FeedbackStatus.READ: {FeedbackStatus.RESOLVED},
    FeedbackStatus.RESOLVED: set(),
}


def _as_utc(value: datetime | None) -> datetime | None:
    """
    Normalise un datetime reçu en query string.

    Pydantic accepte `?date_from=2026-12-01T00:00:00` sans offset et produit un
    datetime naïf. Comparer cela à `created_at` (timezone-aware) lève un
    TypeError sous asyncpg — un 500 pour une saisie pourtant raisonnable. On
    interprète l'absence d'offset comme UTC, comme le reste de l'application.
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _serialize(feedback: Feedback) -> dict:
    """Forme publique d'un retour.

    `status` est traduit en clair pour que l'application n'ait pas à connaître
    le vocabulaire interne du support : le client lit « reçu », « lu » ou
    « traité », jamais `RECEIVED`.
    """
    return {
        "id": feedback.id,
        "category": feedback.category.value,
        "rating": feedback.rating,
        "message": feedback.message,
        "status": feedback.status.value,
        "org_id": feedback.org_id,
        "ticket_id": feedback.ticket_id,
        "app_version": feedback.app_version,
        "created_at": feedback.created_at,
        "read_at": feedback.read_at,
    }


class FeedbackService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, user: User, payload: CreateFeedbackRequest) -> dict:
        """Enregistre un retour. Lève une HTTPException explicite en cas de refus."""
        await self._enforce_hourly_quota(user.id)
        await self._reject_duplicate(user.id, payload)

        if payload.ticket_id is not None:
            await self._assert_ticket_belongs_to(user.id, payload.ticket_id)
        if payload.org_id is not None:
            await self._assert_organization_exists(payload.org_id)

        feedback = Feedback(
            user_id=user.id,
            org_id=payload.org_id,
            ticket_id=payload.ticket_id,
            category=FeedbackCategory(payload.category),
            rating=payload.rating,
            message=payload.message,
            app_version=payload.app_version,
            platform=payload.platform,
            device_model=payload.device_model,
            locale=payload.locale,
            status=FeedbackStatus.RECEIVED,
        )
        self.db.add(feedback)
        await self.db.commit()
        await self.db.refresh(feedback)

        logger.info(
            "Retour enregistré : %s (utilisateur=%s, ticket=%s)",
            feedback.category.value, user.id, feedback.ticket_id,
        )
        # Après le commit, jamais avant : si l'e-mail échoue, le retour est
        # quand même en base. L'inverse perdrait le message pour une boîte
        # SMTP momentanément fermée.
        await self._notify_support(feedback, user)
        return _serialize(feedback)

    async def list_for_user(
        self, user_id: str, page: int = 1, page_size: int = 20
    ) -> dict:
        """Historique « Mes retours », les plus récents d'abord."""
        page_size = min(max(1, page_size), 100)
        total = (
            await self.db.execute(
                select(func.count(Feedback.id)).where(Feedback.user_id == user_id)
            )
        ).scalar() or 0

        rows = (
            await self.db.execute(
                select(Feedback)
                .where(Feedback.user_id == user_id)
                .order_by(Feedback.created_at.desc())
                .limit(page_size)
                .offset((page - 1) * page_size)
            )
        ).scalars().all()

        return {
            "items": [_serialize(f) for f in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_next": page * page_size < total,
        }

    # ── File de traitement (SUPER_ADMIN) ─────────────────────────────────────

    async def list_for_admin(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        status: FeedbackStatus | None = None,
        category: FeedbackCategory | None = None,
        org_id: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> dict:
        """
        Liste paginée des retours de toutes les organisations, pour le support.

        Les filtres se combinent en `AND`. `org_id=None` signifie « toutes » :
        le SUPER_ADMIN n'a pas d'organisation propre, et les retours sans
        organisation (client OTP) doivent rester visibles — sinon ils disparaî-
        raient de la file alors même qu'ils arrivent par l'application.
        """
        page_size = min(max(1, page_size), 100)
        filters = []
        if status is not None:
            filters.append(Feedback.status == status)
        if category is not None:
            filters.append(Feedback.category == category)
        if org_id is not None:
            filters.append(Feedback.org_id == org_id)
        if date_from is not None:
            filters.append(Feedback.created_at >= _as_utc(date_from))
        if date_to is not None:
            filters.append(Feedback.created_at <= _as_utc(date_to))

        total = (
            await self.db.execute(
                select(func.count(Feedback.id)).where(*filters)
            )
        ).scalar() or 0
        rows = (
            await self.db.execute(
                select(Feedback)
                .where(*filters)
                .order_by(Feedback.created_at.desc())
                .limit(page_size)
                .offset((page - 1) * page_size)
            )
        ).scalars().all()

        return {
            "items": [_serialize(f) for f in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_next": page * page_size < total,
        }

    async def list_for_organization(
        self,
        org_id: str | None,
        *,
        page: int = 1,
        page_size: int = 20,
        status: FeedbackStatus | None = None,
    ) -> dict:
        """Vue du poste de guichet : retours de l'organisation de l'acteur seulement.

        La route globale `/feedback` reste réservée à l'équipe TONDE. Le desktop
        est un acteur d'organisation : lui donner la vue globale exposerait les
        messages personnels des clients des autres institutions. Ici `org_id`
        vient toujours du jeton (jamais d'un paramètre de requête), donc un
        responsable d'agence ne peut pas élargir son périmètre.

        `counts` est calculé sur TOUS les statuts de l'organisation, pas sur la
        page courante : les onglets « Reçus / Lus / Traités » doivent rester
        justes même quand un filtre est actif.
        """
        data = await self.list_for_admin(
            page=page, page_size=page_size, status=status, org_id=org_id
        )
        filters = [] if org_id is None else [Feedback.org_id == org_id]
        counts = {value.value: 0 for value in FeedbackStatus}
        for value, count in (
            await self.db.execute(
                select(Feedback.status, func.count(Feedback.id))
                .where(*filters)
                .group_by(Feedback.status)
            )
        ).all():
            counts[value.value] = count
        data["counts"] = counts
        return data

    async def change_status(
        self,
        feedback_id: str,
        new_status: FeedbackStatus,
        actor: User,
    ) -> dict:
        """
        Fait évoluer le statut d'un retour et trace la transition.

        `read_at` est posé au premier passage en READ et n'est jamais réécrit :
        il mesure le délai de prise en charge, pas la date du dernier clic d'un
        agent. Une transition interdite répond 409 avec un code métier — une
        exception SQL ou un 500 obligerait le support à deviner la règle.
        """
        # Verrou de ligne : sans lui, deux agents cliquant simultanément sur
        # « lu » liraient read_at=None et écriraient chacun leur date. La
        # deuxième écraserait la première, faussant le délai médian des stats.
        feedback = (
            await self.db.scalars(
                select(Feedback)
                .where(Feedback.id == feedback_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if feedback is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "FEEDBACK_NOT_FOUND", "message": "Retour introuvable."},
            )

        # Un responsable d'agence ou d'organisation ne traite que les retours de
        # sa propre institution. On répond 404 (et non 403) pour ne pas révéler
        # l'existence d'un retour chez un autre tenant.
        if actor.role != UserRole.SUPER_ADMIN:
            if not actor.org_id or feedback.org_id != actor.org_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"code": "FEEDBACK_NOT_FOUND", "message": "Retour introuvable."},
                )

        previous = feedback.status

        # Un second clic sur « lu » n'est pas une transition : ni read_at ni
        # journal d'audit ne doivent être réécrits, sinon un acteur pourrait
        # saturer le journal et l'action FEEDBACK_STATUS_CHANGED perdrait son sens.
        if previous == new_status == FeedbackStatus.READ:
            return _serialize(feedback)

        if new_status not in ALLOWED_STATUS_TRANSITIONS.get(previous, set()):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "FEEDBACK_INVALID_TRANSITION",
                    "message": (
                        f"Transition interdite : {previous.value} → {new_status.value}."
                    ),
                },
            )

        if new_status == FeedbackStatus.READ and feedback.read_at is None:
            feedback.read_at = datetime.now(timezone.utc)
        feedback.status = new_status

        try:
            await self.db.flush()
            # Même transaction que le statut : si l'audit échoue, on annule
            # tout. On ne garde que le nécessaire — ni IP ni user-agent, qui
            # sont des données personnelles sans valeur pour le suivi du retour.
            await AuditService(self.db).log(
                org_id=feedback.org_id,
                action=AuditAction.FEEDBACK_STATUS_CHANGED,
                actor_id=actor.id,
                actor_role=actor.role.value,
                target_type="feedback",
                target_id=feedback.id,
                extra={"from": previous.value, "to": new_status.value},
                commit=False,
            )
            await self.db.commit()
        except Exception:
            # `get_db` rollback aussi, mais le service est appelé directement
            # par des tests et des tâches : ne pas dépendre de l'appelant.
            await self.db.rollback()
            raise
        await self.db.refresh(feedback)
        return _serialize(feedback)

    async def get_stats(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        org_id: str | None = None,
    ) -> dict:
        """Volume par catégorie/statut et délai médian entre création et lecture.

        La médiane (plutôt que la moyenne) résiste aux retours restés des jours
        sans réponse : un seul cas extrême ne doit pas masquer le traitement
        quotidien de l'équipe. Les retours non lus sont exclus du délai.

        Les volumes sont calculés par `GROUP BY` SQL : charger 100 000 objets
        ORM pour compter trois catégories consommerait plus de 100 Mo et
        ralentirait l'écran de support à chaque rafraîchissement.
        """
        filters = []
        if date_from is not None:
            filters.append(Feedback.created_at >= _as_utc(date_from))
        if date_to is not None:
            filters.append(Feedback.created_at <= _as_utc(date_to))
        if org_id is not None:
            filters.append(Feedback.org_id == org_id)

        total = (
            await self.db.execute(select(func.count(Feedback.id)).where(*filters))
        ).scalar() or 0

        by_category = {c.value: 0 for c in FeedbackCategory}
        for category, count in (
            await self.db.execute(
                select(Feedback.category, func.count(Feedback.id))
                .where(*filters)
                .group_by(Feedback.category)
            )
        ).all():
            by_category[category.value] = count

        by_status = {s.value: 0 for s in FeedbackStatus}
        for status, count in (
            await self.db.execute(
                select(Feedback.status, func.count(Feedback.id))
                .where(*filters)
                .group_by(Feedback.status)
            )
        ).all():
            by_status[status.value] = count

        # Seuls les délais sont chargés, jamais les messages (données sensibles).
        delay_rows = (
            await self.db.execute(
                select(Feedback.read_at, Feedback.created_at)
                .where(*filters, Feedback.read_at.is_not(None))
            )
        ).all()
        delays = sorted(
            (read_at - created_at).total_seconds() / 3600
            for read_at, created_at in delay_rows
            if read_at >= created_at
        )
        if len(delays) != len(delay_rows):
            # Données héritées incohérentes : on les exclut du délai plutôt que
            # de produire une médiane négative, mais on le signale.
            logger.warning(
                "Retours avec read_at antérieur à created_at exclus des statistiques"
            )

        median = None
        if delays:
            mid = len(delays) // 2
            median = (
                delays[mid]
                if len(delays) % 2 == 1
                else (delays[mid - 1] + delays[mid]) / 2
            )

        return {
            "total": total,
            "by_category": by_category,
            "by_status": by_status,
            "median_read_delay_hours": median,
        }

    # ── Règles internes ───────────────────────────────────────────────────────

    async def _notify_support(self, feedback: Feedback, user: User) -> None:
        """Prévient la boîte support par e-mail.

        Best-effort assumé : le retour est déjà commité. Un SMTP en panne ne
        doit pas transformer un envoi réussi en erreur 500 — le client croirait
        avoir perdu son message et le renverrait, consommant son quota.

        Sans SMTP configuré (cas du développement), on journalise : l'email
        serait de toute façon simulé par `email_gateway`.
        """
        if not email_gateway.is_configured():
            logger.info(
                "Retour %s conservé en base — SMTP non configuré, aucun e-mail envoyé",
                feedback.id,
            )
            return

        labels = {
            FeedbackCategory.REVIEW: "Avis",
            FeedbackCategory.BUG: "Problème",
            FeedbackCategory.SUGGESTION: "Suggestion",
        }
        label = labels.get(feedback.category, feedback.category.value)
        lines = [
            f"Nouveau retour depuis l'application TONDE",
            "",
            f"Catégorie   : {label}",
            f"Note        : {feedback.rating if feedback.rating is not None else 'non notée'}",
            f"Reçu le     : {feedback.created_at:%d/%m/%Y à %H:%M} (UTC)",
            "",
            "Message",
            "-------",
            feedback.message,
            "",
            "Client",
            "------",
            f"Nom         : {user.name or 'non renseigné'}",
            f"Téléphone   : {user.phone or 'non renseigné'}",
            f"E-mail      : {user.email or 'non renseigné'}",
            f"Compte      : {user.id}",
            "",
            "Contexte technique",
            "------------------",
            f"Organisation: {feedback.org_id or '—'}",
            f"Ticket      : {feedback.ticket_id or '—'}",
            f"Version app : {feedback.app_version or '—'}",
            f"Plateforme  : {feedback.platform or '—'}",
            f"Appareil    : {feedback.device_model or '—'}",
            f"Langue      : {feedback.locale or '—'}",
        ]

        try:
            await email_gateway.send_email(
                to=settings.FEEDBACK_INBOX,
                subject=f"[TONDE] {label} — {user.name or user.phone or 'client'}",
                body="\n".join(lines),
                # Répondre depuis la boîte support écrit directement au client :
                # c'est la première chose que fait quelqu'un qui traite un avis.
                reply_to=user.email,
            )
        except Exception:  # noqa: BLE001 — un retour ne doit jamais faire échouer l'envoi
            logger.exception(
                "Échec de l'e-mail de notification pour le retour %s", feedback.id
            )

    async def _enforce_hourly_quota(self, user_id: str) -> None:
        since = datetime.now(timezone.utc) - QUOTA_WINDOW
        recent = (
            await self.db.execute(
                select(func.count(Feedback.id)).where(
                    Feedback.user_id == user_id,
                    Feedback.created_at >= since,
                )
            )
        ).scalar() or 0

        if recent >= HOURLY_QUOTA:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "FEEDBACK_RATE_LIMITED",
                    "message": (
                        f"Vous avez envoyé {HOURLY_QUOTA} retours dans la dernière heure. "
                        "Réessayez plus tard."
                    ),
                },
            )

    async def _reject_duplicate(
        self, user_id: str, payload: CreateFeedbackRequest
    ) -> None:
        if payload.ticket_id is None:
            return
        existing = (
            await self.db.execute(
                select(Feedback.id).where(
                    Feedback.user_id == user_id,
                    Feedback.ticket_id == payload.ticket_id,
                    Feedback.category == FeedbackCategory(payload.category),
                )
            )
        ).first()
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "FEEDBACK_ALREADY_SENT",
                    "message": "Vous avez déjà envoyé un retour de ce type pour ce ticket.",
                },
            )

    async def _assert_ticket_belongs_to(self, user_id: str, ticket_id: str) -> None:
        owner = (
            await self.db.execute(
                select(Ticket.user_id).where(Ticket.id == ticket_id)
            )
        ).scalar_one_or_none()

        # Même réponse que le ticket n'existe pas : un client ne doit pas
        # pouvoir sonder l'existence des tickets des autres.
        if owner is None or owner != user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "TICKET_NOT_FOUND", "message": "Ticket introuvable"},
            )

    async def _assert_organization_exists(self, org_id: str) -> None:
        exists = (
            await self.db.execute(
                select(Organization.id).where(Organization.id == org_id)
            )
        ).scalar_one_or_none()
        if exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "ORGANIZATION_NOT_FOUND",
                    "message": "Organisation introuvable",
                },
            )
