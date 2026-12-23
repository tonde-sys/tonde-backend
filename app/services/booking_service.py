"""
Service Bookings — Logique métier des réservations (Lot B).

Création atomique avec idempotence et code de référence, annulation en une seule
transaction, transitions staff, rappels et maintenance idempotente (expiration
des `pending` à TTL, rappels avant le rendez-vous, absences automatiques).

Pattern : Router → Service → Model. Isolation multi-tenant par org_id.
"""
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditAction
from app.models.branch import Branch
from app.models.slot import Slot, SlotStatus, Booking, BookingStatus, ACTIVE_BOOKING_STATUSES
from app.models.user import User
from app.schemas.slot import BookingCreateRequest
from app.services.audit_service import AuditService
from app.services.rdv_serializers import branch_timezone_name, slot_local_bounds

PENDING_TTL_MINUTES = 15
MAX_IDEMPOTENCY_KEY_LENGTH = 64


def _now() -> datetime:
    return datetime.now(timezone.utc)


def linked_response_dict(ticket) -> dict:
    """Sérialise un Ticket ORM minimaliste pour une réponse idempotente."""
    status_value = ticket.status.value if hasattr(ticket.status, "value") else str(ticket.status)
    priority_value = ticket.priority.value if hasattr(ticket.priority, "value") else str(ticket.priority)
    return {
        "id": ticket.id,
        "number": ticket.number,
        "status": status_value,
        "priority": priority_value,
        "agency_id": ticket.agency_id,
        "service_id": ticket.service_id,
    }


class BookingService:

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def _new_reference_code(self, org_id: str) -> str:
        for _ in range(5):
            candidate = f"RDV-{secrets.token_hex(4).upper()}"  # 12 caractères
            clash = await self.db.scalar(
                select(Booking.id).where(
                    Booking.org_id == org_id,
                    Booking.reference_code == candidate,
                )
            )
            if clash is None:
                return candidate
        # Repli quasi certain d'être unique (suffixe UUID complet tronqué à 15).
        return f"R-{uuid.uuid4().hex[:14].upper()}"[:16]

    async def create_booking(
        self,
        org_id: str,
        branch_id: str,
        service_id: str | None,
        slot_id: str,
        user_id: str | None,
        data: BookingCreateRequest,
        *,
        idempotency_key: str | None = None,
        origin: str | None = None,
        status_override: BookingStatus | str | None = None,
        skip_published_check: bool = False,
        actor_role: str | None = None,
    ) -> Booking:
        """Réserve atomiquement une place sur un créneau.

        Garanties :
        - `branch_id` et `service_id` du RDV proviennent TOUJOURS du créneau lu
          en base (un `service_id` fourni mais différent → 404, jamais de RDV
          étiqueté à une autre agence) ;
        - incrément de `booked_count` par `UPDATE ... WHERE booked_count < capacity`
          (sûr en concurrence sur PostgreSQL comme SQLite, sans `FOR UPDATE`) ;
        - `idempotency_key` (ou `client_action_id`) : un rejeu avec la même clé
          par le même utilisateur renvoie la réservation existante sans
          consommer de nouvelle place (Tâche 6) ;
        - un seul commit pour booking + créneau + audit.
        """
        from app.core.access import assert_module_enabled_for_org

        origin_value = origin or data.origin or "self_service"
        if origin_value not in ("self_service", "staff_created"):
            origin_value = "self_service"
        await assert_module_enabled_for_org(self.db, org_id, "rdv")
        if origin_value == "self_service":
            await assert_module_enabled_for_org(self.db, org_id, "slots")
        key = (idempotency_key or data.client_action_id or "").strip()[:MAX_IDEMPOTENCY_KEY_LENGTH] or None

        if key and user_id is not None:
            existing = await self.db.scalar(
                select(Booking).where(
                    Booking.org_id == org_id,
                    Booking.user_id == user_id,
                    Booking.idempotency_key == key,
                )
            )
            if existing is not None:
                return existing

        slot = await self.db.scalar(
            select(Slot).where(Slot.id == slot_id, Slot.org_id == org_id)
        )
        if slot is None or slot.branch_id != branch_id or (
            service_id is not None and slot.service_id != service_id
        ):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"},
            )

        resolved_service_id = slot.service_id
        resolved_status: BookingStatus = BookingStatus.PENDING
        if status_override is not None:
            resolved_status = (
                status_override if isinstance(status_override, BookingStatus)
                else BookingStatus(status_override)
            )

        customer_name = data.effective_customer_name()
        customer_phone = data.customer_phone
        customer_email = data.customer_email
        user_obj = await self.db.get(User, user_id) if user_id else None
        if customer_name is None and user_obj is not None:
            customer_name = (user_obj.name or user_obj.phone or "").strip() or None
        if customer_phone is None and user_obj is not None:
            customer_phone = user_obj.phone
        if customer_email is None and user_obj is not None:
            customer_email = user_obj.email
        if not customer_name:
            customer_name = "Visiteur"

        # Tâche 5 : un RDV `staff_created` sans compte lié doit porter une
        # identité de contact minimale contrôlée (nom + téléphone OU e-mail).
        if origin_value == "staff_created" and user_id is None:
            if not data.effective_customer_name() or not (data.customer_phone or data.customer_email):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    {
                        "code": "STAFF_BOOKING_CONTACT_REQUIRED",
                        "message": "Nom et au moins un contact (téléphone ou e-mail) requis pour un RDV créé par le personnel",
                    },
                )

        update_conditions = [
            Slot.id == slot_id,
            Slot.org_id == org_id,
            Slot.booked_count < Slot.capacity,
            Slot.is_active.is_(True),
            Slot.status.in_([SlotStatus.AVAILABLE, SlotStatus.BOOKED]),
        ]
        if origin_value == "self_service" and not skip_published_check:
            update_conditions.append(Slot.published.is_(True))

        result = await self.db.execute(
            update(Slot)
            .where(*update_conditions)
            .values(booked_count=Slot.booked_count + 1, updated_at=_now())
        )
        if result.rowcount != 1:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "SLOT_FULL", "message": "Créneau complet ou indisponible"},
            )

        # Guide §4.5 : un visiteur identifié ne peut pas cumuler deux RDV actifs
        # sur le MÊME service. Vérifié APRES l'UPDATE conditionnel de capacité
        # pour qu'un créneau saturé réponde toujours `SLOT_FULL`, puis rollback
        # complet de l'incrément si la règle §4.5 s'oppose.
        if user_id is not None:
            duplicate = await self.db.scalar(
                select(Booking.id).where(
                    Booking.org_id == org_id,
                    Booking.service_id == resolved_service_id,
                    Booking.user_id == user_id,
                    Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                )
            )
            if duplicate is not None:
                await self.db.rollback()
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    {"code": "BOOKING_ALREADY_ACTIVE", "message": "Vous avez déjà un rendez-vous actif pour ce service"},
                )

        booking = Booking(
            id=str(uuid.uuid4()),
            org_id=org_id,
            branch_id=slot.branch_id,
            service_id=resolved_service_id,
            slot_id=slot_id,
            date=slot.date,
            user_id=user_id,
            customer_name=customer_name,
            customer_phone=customer_phone,
            customer_email=customer_email,
            notes=data.notes,
            status=resolved_status,
            origin=origin_value,
            reference_code=await self._new_reference_code(org_id),
            idempotency_key=key,
            expires_at=(
                _now() + timedelta(minutes=PENDING_TTL_MINUTES)
                if resolved_status == BookingStatus.PENDING else None
            ),
        )
        self.db.add(booking)
        await self.db.execute(
            update(Slot)
            .where(
                Slot.id == slot_id,
                Slot.org_id == org_id,
                Slot.booked_count >= Slot.capacity,
            )
            .values(status=SlotStatus.BOOKED)
        )
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.BOOKING_CREATED,
            actor_id=user_id,
            actor_role=actor_role,
            target_type="booking",
            target_id=booking.id,
            extra={
                "branch_id": booking.branch_id,
                "service_id": booking.service_id,
                "slot_id": slot_id,
                "origin": origin_value,
                "status": resolved_status.value,
                "idempotency_key": key,
            },
            commit=False,
        )
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            if key and user_id is not None:
                replay = await self.db.scalar(
                    select(Booking).where(
                        Booking.org_id == org_id,
                        Booking.user_id == user_id,
                        Booking.idempotency_key == key,
                    )
                )
                if replay is not None:
                    return replay
            raise
        await self.db.refresh(booking)
        return booking

    async def get_booking(
        self,
        org_id: str,
        booking_id: str,
        *,
        user_id: str | None = None,
        staff_bypass: bool = False,
        internal: bool = False,
        branch_id: str | None = None,
    ) -> Booking:
        """Lit un RDV, réservé à son propriétaire sauf accès staff explicite.

        On répond 404 dans les deux cas (ID inexistant OU RDV d'un autre
        client) : un 403 confirmerait l'existence du RDV et permettrait
        d'énumérer les identifiants des clients.
        """
        query = select(Booking).where(Booking.id == booking_id, Booking.org_id == org_id)
        if branch_id is not None:
            query = query.where(Booking.branch_id == branch_id)
        booking = await self.db.scalar(query)
        if booking is None or (
            not (staff_bypass or internal)
            and (user_id is None or booking.user_id != user_id)
        ):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"},
            )
        return booking

    async def list_bookings(
        self,
        org_id: str,
        branch_id: str | None = None,
        status_filter: str | None = None,
        date_filter: str | None = None,
        service_id: str | None = None,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        origin_filter: str | None = None,
    ) -> list[Booking]:
        conditions = [Booking.org_id == org_id]
        if branch_id:
            conditions.append(Booking.branch_id == branch_id)
        if status_filter and status_filter != "all":
            conditions.append(Booking.status == status_filter)
        if date_filter:
            # Filtre sur la DATE DU RENDEZ-VOUS (ce que le dashboard et le staff
            # entendent par `date=`), et non `created_at`.
            try:
                conditions.append(Booking.date == date.fromisoformat(date_filter[:10]))
            except ValueError:
                conditions.append(Booking.created_at >= date_filter)
        if start_date:
            try:
                conditions.append(Booking.date >= date.fromisoformat(start_date[:10]))
            except ValueError:
                pass
        if end_date:
            try:
                conditions.append(Booking.date <= date.fromisoformat(end_date[:10]))
            except ValueError:
                pass
        if service_id:
            conditions.append(Booking.service_id == service_id)
        if origin_filter and origin_filter != "all":
            conditions.append(Booking.origin == origin_filter)
        rows = await self.db.scalars(
            select(Booking).where(*conditions).order_by(Booking.date.desc(), Booking.created_at.desc())
        )
        return list(rows)

    async def list_my_bookings(self, org_id: str | None, user_id: str) -> list[Booking]:
        conditions = [Booking.user_id == user_id]
        if org_id:
            conditions.append(Booking.org_id == org_id)
        rows = await self.db.scalars(
            select(Booking).where(*conditions).order_by(Booking.date.desc(), Booking.created_at.desc())
        )
        return list(rows)

    async def cancel_booking(
        self,
        org_id: str,
        booking_id: str,
        *,
        user_id: str | None = None,
        staff_bypass: bool = False,
        branch_id: str | None = None,
        internal: bool = False,
        reason: str | None = None,
        cancelled_by: str | None = None,
        actor_role: str | None = None,
    ) -> Booking:
        # Fail-closed : un appelant qui omet user_id et staff_bypass n'obtient
        # pas un accès implicite. Les tâches internes passent `internal=True`
        # explicitement (jamais dérivé de l'absence de user_id).
        booking = await self.get_booking(
            org_id,
            booking_id,
            user_id=user_id,
            staff_bypass=staff_bypass,
            branch_id=branch_id,
            internal=internal,
        )
        if booking.status not in ACTIVE_BOOKING_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_CANCELLABLE", "message": "Réservation déjà terminée"},
            )
        now = _now()
        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = now
        booking.cancel_reason = (reason or "cancelled_by_user")[:100]
        booking.cancelled_by = cancelled_by or user_id
        booking.updated_at = now
        await self._release_slot(booking.slot_id)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.BOOKING_CANCELLED,
            actor_id=cancelled_by or user_id,
            actor_role=actor_role,
            target_type="booking",
            target_id=booking.id,
            extra={"reason": booking.cancel_reason, "slot_id": booking.slot_id},
            commit=False,
        )
        # Un SEUL commit pour le statut, la libération du créneau et l'audit.
        await self.db.commit()
        await self.db.refresh(booking)
        return booking

    async def _transition(
        self,
        org_id: str,
        booking_id: str,
        new_status: BookingStatus,
        branch_id: str | None = None,
        *,
        actor_id: str | None = None,
        actor_role: str | None = None,
    ) -> Booking:
        booking = await self.get_booking(
            org_id, booking_id, internal=True, branch_id=branch_id
        )
        if booking.status not in ACTIVE_BOOKING_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_CANCELLABLE", "message": "Réservation déjà terminée"},
            )
        now = _now()
        booking.status = new_status
        booking.updated_at = now
        if new_status == BookingStatus.CONFIRMED:
            booking.expires_at = None
        if new_status in (BookingStatus.COMPLETED, BookingStatus.ABSENT):
            await self._release_slot(booking.slot_id)
        action = AuditAction.BOOKING_CONFIRMED if new_status == BookingStatus.CONFIRMED else AuditAction.BOOKING_STATUS_CHANGED
        await AuditService(self.db).log(
            org_id=org_id,
            action=action,
            actor_id=actor_id,
            actor_role=actor_role,
            target_type="booking",
            target_id=booking.id,
            extra={"status": new_status.value, "slot_id": booking.slot_id},
            commit=False,
        )
        await self.db.commit()
        await self.db.refresh(booking)
        return booking

    async def remind_booking(
        self,
        org_id: str,
        booking_id: str,
        *,
        branch_id: str | None = None,
        actor_id: str | None = None,
    ) -> Booking:
        booking = await self.get_booking(org_id, booking_id, internal=True, branch_id=branch_id)
        if booking.status not in ACTIVE_BOOKING_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_ACTIVE", "message": "Réservation terminée : rappel impossible"},
            )
        booking.reminder_sent_at = _now()
        booking.updated_at = _now()
        await self.db.commit()
        await self.db.refresh(booking)
        return booking

    async def _release_slot(self, slot_id: str) -> None:
        """Rend une place de façon atomique, SANS commit (l'appelant commit)."""
        now = _now()
        await self.db.execute(
            update(Slot)
            .where(Slot.id == slot_id, Slot.booked_count > 0)
            .values(booked_count=Slot.booked_count - 1, updated_at=now)
        )
        await self.db.execute(
            update(Slot)
            .where(
                Slot.id == slot_id,
                Slot.booked_count < Slot.capacity,
                Slot.status == SlotStatus.BOOKED,
            )
            .values(status=SlotStatus.AVAILABLE, updated_at=now)
        )

    async def reschedule_booking(
        self,
        org_id: str,
        booking_id: str,
        new_slot_id: str,
        *,
        user_id: str | None = None,
        staff_bypass: bool = False,
        branch_id: str | None = None,
        reason: str | None = None,
        actor_role: str | None = None,
    ) -> Booking:
        """Déplace atomiquement un RDV actif vers un nouveau créneau du même service.

        Guide §4.3 et cahier des charges UX (« Reprogrammer » garde l'institution
        et le service, ne choisit qu'un nouveau créneau) :
        - on réserve la place sur le NOUVEAU créneau d'abord (UPDATE conditionnel) ;
        - si le nouveau créneau est plein → 409 `SLOT_FULL`, ancien RDV et ancien
          créneau STRICTEMENT inchangés ;
        - seulement ensuite on libère l'ancien créneau et met à jour le RDV,
          le tout dans UNE SEULE transaction (1 commit).
        - Rappel ré-armé (`reminder_sent_at` réinitialisé) pour la nouvelle heure.
        """
        booking = await self.get_booking(
            org_id,
            booking_id,
            user_id=user_id,
            staff_bypass=staff_bypass,
            branch_id=branch_id,
        )
        if booking.slot_id == new_slot_id:
            return booking  # idempotent : même créneau, aucun effet de bord
        if booking.status not in ACTIVE_BOOKING_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_RESCHEDULABLE", "message": "Ce rendez-vous ne peut plus être reprogrammé"},
            )

        new_slot = await self.db.scalar(
            select(Slot).where(Slot.id == new_slot_id, Slot.org_id == org_id)
        )
        if new_slot is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SLOT_NOT_FOUND", "message": "Nouveau créneau introuvable"},
            )
        if new_slot.branch_id != booking.branch_id or new_slot.service_id != booking.service_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "SLOT_MISMATCH", "message": "Le nouveau créneau doit appartenir au même service et à la même agence"},
            )

        if not staff_bypass:
            branch = await self.db.get(Branch, booking.branch_id)
            start_at, _ = slot_local_bounds(new_slot, branch_timezone_name(branch))
            if start_at <= _now():
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    {"code": "SLOT_IN_PAST", "message": "Ce nouveau créneau a déjà commencé"},
                )

        conditions = [
            Slot.id == new_slot_id,
            Slot.org_id == org_id,
            Slot.booked_count < Slot.capacity,
            Slot.is_active.is_(True),
            Slot.status.in_([SlotStatus.AVAILABLE, SlotStatus.BOOKED]),
        ]
        if not staff_bypass:
            conditions.append(Slot.published.is_(True))

        result = await self.db.execute(
            update(Slot)
            .where(*conditions)
            .values(booked_count=Slot.booked_count + 1, updated_at=_now())
        )
        if result.rowcount != 1:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "SLOT_FULL", "message": "Le nouveau créneau est complet ou indisponible"},
            )

        await self.db.execute(
            update(Slot)
            .where(Slot.id == new_slot_id, Slot.org_id == org_id, Slot.booked_count >= Slot.capacity)
            .values(status=SlotStatus.BOOKED)
        )
        old_slot_id = booking.slot_id
        await self._release_slot(old_slot_id)

        now = _now()
        booking.slot_id = new_slot.id
        booking.date = new_slot.date
        booking.updated_at = now
        booking.reminder_sent_at = None  # le nouveau horaire mérite un nouveau rappel
        booking.expires_at = now + timedelta(minutes=PENDING_TTL_MINUTES) if booking.status == BookingStatus.PENDING else None

        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.BOOKING_RESCHEDULED,
            actor_id=user_id,
            actor_role=actor_role,
            target_type="booking",
            target_id=booking.id,
            extra={"old_slot_id": old_slot_id, "new_slot_id": new_slot.id, "reason": reason},
            commit=False,
        )
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "SLOT_FULL", "message": "Conflit lors de la reprogrammation"},
            )
        await self.db.refresh(booking)
        return booking

    async def convert_to_ticket(
        self,
        org_id: str,
        booking_id: str,
        *,
        user_id: str | None = None,
        staff_bypass: bool = False,
        branch_id: str | None = None,
        actor_role: str | None = None,
    ) -> tuple[Booking, dict]:
        """Transforme un RDV confirmé du jour en ticket de file active via `TicketService`.

        - Passe par `TicketService.create_ticket` (jamais d'INSERT direct dans
          `tickets`) → hérite de l'idempotence, de la règle 1 ticket actif par
          utilisateur, de QAPE et de `_announce_queue_change()`.
        - `client_action_id` déterministe `rdv-convert-{booking.id}` : un rejeu
          réseau ou un crash entre la création du ticket et la mise à jour du
          RDV ne crée JAMAIS un second ticket.
        - Le RDV converti passe à `completed` et `linked_ticket_id` est posé ;
          un appel suivant renvoie le même ticket de façon idempotente.
        """
        from zoneinfo import ZoneInfo
        from app.models.ticket import Ticket
        from app.schemas.ticket import CreateTicketRequest
        from app.services.ticket_service import TicketService

        booking = await self.get_booking(
            org_id,
            booking_id,
            user_id=user_id,
            staff_bypass=staff_bypass,
            branch_id=branch_id,
        )

        inactive_statuses = {"cancelled", "expired", "absent", "done"}
        if booking.linked_ticket_id:
            linked = await self.db.get(Ticket, booking.linked_ticket_id)
            if linked is not None:
                st = linked.status.value if hasattr(linked.status, "value") else str(linked.status)
                if st not in inactive_statuses:
                    return booking, linked_response_dict(linked)

        if booking.status != BookingStatus.CONFIRMED:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_CONFIRMED", "message": "Seul un rendez-vous confirmé peut être transformé en ticket"},
            )
        if not booking.user_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_USER_REQUIRED", "message": "Ce rendez-vous n'est pas rattaché à un compte client"},
            )

        branch = await self.db.get(Branch, booking.branch_id)
        tz_name = branch_timezone_name(branch)
        today_local = datetime.now(ZoneInfo(tz_name)).date()
        if booking.date != today_local:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_TODAY", "message": "La conversion en ticket sur place est possible uniquement le jour du rendez-vous"},
            )

        ticket_resp = await TicketService(self.db).create_ticket(
            CreateTicketRequest(
                agency_id=booking.branch_id,
                service_id=booking.service_id,
                priority="standard",
                client_action_id=f"rdv-convert-{booking.id}"[:64],
            ),
            booking.user_id,
            org_id,
        )
        ticket_dict = ticket_resp.model_dump(mode="json") if hasattr(ticket_resp, "model_dump") else dict(ticket_resp)

        booking.linked_ticket_id = ticket_dict["id"]
        booking.status = BookingStatus.COMPLETED
        booking.updated_at = _now()
        await self._release_slot(booking.slot_id)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.BOOKING_CONVERTED,
            actor_id=user_id,
            actor_role=actor_role,
            target_type="booking",
            target_id=booking.id,
            extra={"ticket_id": booking.linked_ticket_id},
            commit=False,
        )
        await self.db.commit()
        await self.db.refresh(booking)
        return booking, ticket_dict

    # ── Maintenance planifiée (Tâche 6 : rappels/absences fiables et idempotents) ──

    async def expire_due_pending(self, now: datetime | None = None, limit: int = 200) -> list[Booking]:
        """Fait expirer les réservations `pending` dont le TTL est écoulé.

        Revendication par `UPDATE ... WHERE status = PENDING` + `rowcount` :
        plusieurs instances du serveur peuvent l'exécuter sans jamais traiter
        deux fois la même réservation. Passe par `cancelled` avec la raison
        `pending_expired` (machine à états du guide §3) et libère le créneau.
        """
        now = now or _now()
        candidates = list((await self.db.scalars(
            select(Booking.id).where(
                Booking.status == BookingStatus.PENDING,
                Booking.expires_at.is_not(None),
                Booking.expires_at <= now,
            ).limit(limit)
        )).all())

        expired: list[Booking] = []
        for booking_id in candidates:
            try:
                result = await self.db.execute(
                    update(Booking)
                    .where(Booking.id == booking_id, Booking.status == BookingStatus.PENDING)
                    .values(
                        status=BookingStatus.CANCELLED,
                        cancelled_at=now,
                        cancel_reason="pending_expired",
                        updated_at=now,
                    )
                )
                if result.rowcount != 1:
                    continue
                booking = await self.db.get(Booking, booking_id)
                if booking is None:
                    continue
                await self._release_slot(booking.slot_id)
                await AuditService(self.db).log(
                    org_id=booking.org_id,
                    action=AuditAction.BOOKING_EXPIRED,
                    target_type="booking",
                    target_id=booking.id,
                    extra={"cancel_reason": "pending_expired"},
                    commit=False,
                )
                await self.db.commit()
                expired.append(booking)
            except Exception:
                await self.db.rollback()
        return expired

    async def send_due_reminders(
        self,
        now: datetime | None = None,
        window_minutes: int = 120,
        limit: int = 200,
    ) -> list[Booking]:
        """Envoie une fois les rappels des RDV confirmés qui commencent bientôt.

        Fenêtre : créneaux débutant entre `now + 5 min` et `now + window_minutes`
        (le plancher de 5 min évite de rappeler un RDV déjà en train de passer).
        La revendication pose `reminder_sent_at` par `UPDATE ... WHERE
        reminder_sent_at IS NULL` AVANT tout envoi : deux instances ne peuvent
        pas envoyer le même rappel deux fois.
        """
        now = now or _now()
        horizon = now + timedelta(minutes=window_minutes)
        floor = now + timedelta(minutes=5)
        candidates = list((await self.db.scalars(
            select(Booking).where(
                Booking.status == BookingStatus.CONFIRMED,
                Booking.reminder_sent_at.is_(None),
                Booking.date >= now.date(),
                Booking.date <= horizon.date(),
            ).limit(limit * 4)
        )).all())
        slots = {
            s.id: s
            for s in (await self.db.scalars(
                select(Slot).where(Slot.id.in_({b.slot_id for b in candidates}))
            )).all()
        } if candidates else {}
        branches = {
            b.id: b
            for b in (await self.db.scalars(
                select(Branch).where(Branch.id.in_({b.branch_id for b in candidates}))
            )).all()
        } if candidates else {}

        due_ids: list[str] = []
        for b in candidates:
            slot = slots.get(b.slot_id)
            if slot is None:
                continue
            start_at, _ = slot_local_bounds(slot, branch_timezone_name(branches.get(b.branch_id)))
            if floor <= start_at <= horizon:
                due_ids.append(b.id)
            if len(due_ids) >= limit:
                break

        claimed: list[Booking] = []
        for booking_id in due_ids:
            result = await self.db.execute(
                update(Booking)
                .where(Booking.id == booking_id, Booking.reminder_sent_at.is_(None))
                .values(reminder_sent_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()
            if result.rowcount == 1:
                booking = await self.db.get(Booking, booking_id)
                if booking is not None:
                    await self.db.refresh(booking)
                    claimed.append(booking)
        return claimed

    async def mark_due_absent(
        self,
        now: datetime | None = None,
        grace_minutes: int = 30,
        limit: int = 200,
    ) -> list[Booking]:
        """Passe en `absent` les RDV confirmés dont l'heure prévue + grâce est dépassée."""
        now = now or _now()
        candidates = list((await self.db.scalars(
            select(Booking).where(
                Booking.status == BookingStatus.CONFIRMED,
                Booking.date >= (now - timedelta(days=2)).date(),
                Booking.date <= now.date(),
            ).limit(limit * 4)
        )).all())
        slots = {
            s.id: s
            for s in (await self.db.scalars(
                select(Slot).where(Slot.id.in_({b.slot_id for b in candidates}))
            )).all()
        } if candidates else {}
        branches = {
            b.id: b
            for b in (await self.db.scalars(
                select(Branch).where(Branch.id.in_({b.branch_id for b in candidates}))
            )).all()
        } if candidates else {}

        due_ids: list[str] = []
        for b in candidates:
            slot = slots.get(b.slot_id)
            if slot is None:
                continue
            start_at, _ = slot_local_bounds(slot, branch_timezone_name(branches.get(b.branch_id)))
            if start_at + timedelta(minutes=grace_minutes) <= now:
                due_ids.append(b.id)
            if len(due_ids) >= limit:
                break

        marked: list[Booking] = []
        for booking_id in due_ids:
            try:
                result = await self.db.execute(
                    update(Booking)
                    .where(Booking.id == booking_id, Booking.status == BookingStatus.CONFIRMED)
                    .values(status=BookingStatus.ABSENT, updated_at=now)
                )
                if result.rowcount != 1:
                    continue
                booking = await self.db.get(Booking, booking_id)
                if booking is None:
                    continue
                await self._release_slot(booking.slot_id)
                await AuditService(self.db).log(
                    org_id=booking.org_id,
                    action=AuditAction.BOOKING_STATUS_CHANGED,
                    target_type="booking",
                    target_id=booking.id,
                    extra={"status": "absent", "reason": "auto_absent_timeout"},
                    commit=False,
                )
                await self.db.commit()
                marked.append(booking)
            except Exception:
                await self.db.rollback()
        return marked
