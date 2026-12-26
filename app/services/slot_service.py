"""
Service Slots — Logique métier des créneaux (Lot B).

Création, génération, modification, suppression sûre, disponibilité (jour et
plage/mois pour B-06) et listing visiteur. Aucune logique dans les routeurs.
Isolation multi-tenant par org_id + branch_id.
"""
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditAction
from app.models.branch import Branch, Service
from app.models.slot import ACTIVE_BOOKING_STATUSES, Booking, Slot, SlotStatus
from app.schemas.slot import (
    MAX_RANGE_DAYS,
    SlotGenerateRequest,
    SlotGridGenerateRequest,
    SlotUpdateRequest,
)
from app.services.audit_service import AuditService
from app.services.rdv_serializers import (
    branch_timezone_name,
    parse_date_range,
    safe_tz_name,
    serialize_slots,
    slot_is_reservable,
    slot_local_bounds,
    slot_remaining,
    slot_status_value,
    slot_to_dict,
)

logger = logging.getLogger(__name__)

# Garde-fou : une requête ne peut pas créer des milliers de créneaux et
# verrouiller la table (500 ≈ 8 h à 1 minute, largement au-delà du besoin).
MAX_SLOTS_PER_REQUEST = 500
MAX_SLOTS_PER_RANGE = 1000  # borne globale d'une génération multi-jours


def _minutes(hhmm: str) -> int:
    """Convertit 'HH:MM' en minutes depuis minuit (format validé par Pydantic)."""
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _hour_label(minutes: int) -> str:
    minutes %= 24 * 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _pairs(start_time: str, end_time: str, duration_minutes: int) -> list[tuple[str, str]]:
    """Découpe une plage horaire en créneaux consécutifs.

    On refuse une durée qui ne divise pas exactement la plage : tronquer
    créerait une grille silencieusement incomplète (le client croirait que
    09:00→10:00 avec 40 min couvre toute l'heure). Helper partagé par les
    générations mono-jour et multi-jours pour garantir les mêmes règles.
    """
    start, end = _minutes(start_time), _minutes(end_time)
    span = end - start
    if span <= 0 or span % duration_minutes != 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "INVALID_SLOT_RANGE", "message": "Plage horaire ou durée invalide"},
        )
    count = span // duration_minutes
    if count > MAX_SLOTS_PER_REQUEST:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "TOO_MANY_SLOTS", "message": "Trop de créneaux demandés"},
        )
    return [
        (_hour_label(start + i * duration_minutes),
         _hour_label(start + (i + 1) * duration_minutes))
        for i in range(count)
    ]


def _grid(data: SlotGenerateRequest) -> list[tuple[str, str]]:
    """Découpe la plage d'une génération mono-jour, en refusant le passé."""
    if data.date < date.today():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "PAST_DATE", "message": "Impossible de générer des créneaux dans le passé"},
        )
    return _pairs(data.start_time, data.end_time, data.duration_minutes)


def _validate_range(data: SlotGridGenerateRequest) -> tuple[list[date], list[tuple[str, str]]]:
    """Valide toute la plage AVANT la première écriture, puis retourne dates et créneaux."""
    if data.date_to < data.date_from:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "INVALID_DATE_RANGE", "message": "date_to doit être >= date_from"},
        )
    if (data.date_to - data.date_from).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "RANGE_TOO_LONG", "message": "Plage limitée à 31 jours"},
        )
    if data.date_from < date.today():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "PAST_DATE", "message": "Impossible de générer des créneaux dans le passé"},
        )
    pairs = _pairs(data.start_time, data.end_time, data.duration_minutes)
    span = (data.date_to - data.date_from).days
    dates = [
        data.date_from + timedelta(days=i)
        for i in range(span + 1)
        if data.weekdays is None or (data.date_from + timedelta(days=i)).weekday() in data.weekdays
    ]
    if len(pairs) * len(dates) > MAX_SLOTS_PER_RANGE:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "TOO_MANY_SLOTS", "message": "Trop de créneaux demandés"},
        )
    return dates, pairs


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


class SlotService:

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ── Vérifications internes ───────────────────────────────────────────────

    async def _verify_service(self, org_id: str, branch_id: str, service_id: str) -> Service:
        service = await self.db.scalar(
            select(Service).where(
                Service.id == service_id,
                Service.org_id == org_id,
                Service.branch_id == branch_id,
            )
        )
        if service is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SERVICE_NOT_FOUND", "message": "Service introuvable dans cette agence"},
            )
        return service

    async def _get_branch(self, org_id: str, branch_id: str) -> Branch:
        branch = await self.db.scalar(
            select(Branch).where(Branch.id == branch_id, Branch.org_id == org_id)
        )
        if branch is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "BRANCH_NOT_FOUND", "message": "Agence introuvable"},
            )
        return branch

    # ── Lecture ──────────────────────────────────────────────────────────────

    async def list_by_date(
        self,
        org_id: str,
        branch_id: str,
        service_id: str | None,
        target_date: date,
        *,
        include_unpublished: bool = True,
        status_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Slot]:
        conditions = [Slot.org_id == org_id, Slot.branch_id == branch_id]
        if service_id:
            conditions.append(Slot.service_id == service_id)
        if start_date or end_date:
            conditions.append(Slot.date >= (start_date or target_date))
            conditions.append(Slot.date <= (end_date or target_date))
        else:
            conditions.append(Slot.date == target_date)
        if include_unpublished:
            # Le staff voit aussi les créneaux désactivés/brouillons pour pouvoir
            # les réactiver depuis le dashboard.
            pass
        else:
            conditions += [Slot.is_active == True, Slot.published == True]  # noqa: E712
        if status_filter and status_filter != "all":
            normalized = "available" if status_filter == "open" else status_filter
            if normalized in {s.value for s in SlotStatus}:
                conditions.append(Slot.status == SlotStatus(normalized))
        rows = await self.db.scalars(select(Slot).where(*conditions).order_by(Slot.date, Slot.start_time))
        return list(rows)

    async def get_slot(self, org_id: str, slot_id: str, *, branch_id: str | None = None) -> Slot:
        query = select(Slot).where(Slot.id == slot_id, Slot.org_id == org_id)
        if branch_id is not None:
            query = query.where(Slot.branch_id == branch_id)
        slot = await self.db.scalar(query)
        if slot is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"},
            )
        return slot

    # ── Écriture staff ───────────────────────────────────────────────────────

    async def create_slot(
        self,
        org_id: str,
        branch_id: str,
        service_id: str,
        data: SlotGenerateRequest,
        *,
        actor_id: str | None = None,
    ) -> Slot:
        await self._verify_service(org_id, branch_id, service_id)
        start_min, end_min = _minutes(data.start_time), _minutes(data.end_time)
        if end_min <= start_min:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "INVALID_SLOT_RANGE", "message": "Plage horaire invalide"},
            )
        existing = (await self.db.scalars(
            select(Slot).where(
                Slot.org_id == org_id,
                Slot.branch_id == branch_id,
                Slot.service_id == service_id,
                Slot.date == data.date,
                Slot.is_active == True,  # noqa: E712
            )
        )).all()
        for other in existing:
            if _overlaps(start_min, end_min, _minutes(other.start_time), _minutes(other.end_time)):
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    {"code": "SLOT_OVERLAP", "message": "Un créneau chevauche déjà cette plage"},
                )

        slot = Slot(
            id=str(uuid.uuid4()),
            org_id=org_id,
            branch_id=branch_id,
            service_id=service_id,
            date=data.date,
            start_time=data.start_time,
            end_time=data.end_time,
            capacity=data.capacity,
            booked_count=0,
            status=SlotStatus.AVAILABLE,
            is_active=True,
            published=data.published,
            resource_id=data.resource_id,
        )
        self.db.add(slot)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_CREATED,
            actor_id=actor_id,
            target_type="slot",
            target_id=slot.id,
            extra={"branch_id": branch_id, "service_id": service_id, "date": data.date.isoformat()},
            commit=False,
        )
        await self.db.commit()
        await self.db.refresh(slot)
        return slot

    async def generate_slots(
        self,
        org_id: str,
        branch_id: str,
        service_id: str | None,
        data: SlotGenerateRequest,
        *,
        actor_id: str | None = None,
    ) -> list[Slot]:
        """Crée la grille de créneaux pour une date, de façon idempotente.

        Tout est validé avant la première écriture, puis les créneaux manquants
        sont ajoutés dans UNE transaction : une panne ne laisse pas une grille
        à moitié générée.
        """
        if not service_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "SERVICE_REQUIRED", "message": "service_id est requis"},
            )
        pairs = _grid(data)  # lève INVALID_SLOT_RANGE avant toute écriture
        await self._verify_service(org_id, branch_id, service_id)

        # Tâche 3 : les règles actives (fériés, fermetures, horaires spéciaux,
        # absences de ressources) excluent les créneaux à générer. Couche de
        # génération uniquement : les routes visiteurs restent inchangées.
        from app.services.slot_rule_service import SlotRuleService
        allowed_pairs = await SlotRuleService(self.db).filter_pairs_for_date(
            org_id, branch_id, service_id, data.resource_id, data.date, pairs
        )

        existing = (await self.db.scalars(
            select(Slot).where(
                Slot.org_id == org_id,
                Slot.branch_id == branch_id,
                Slot.service_id == service_id,
                Slot.date == data.date,
            )
        )).all()
        known = {(s.start_time, s.end_time): s for s in existing}
        active_ranges = [
            (_minutes(s.start_time), _minutes(s.end_time))
            for s in existing if s.is_active
        ]

        for start, end in allowed_pairs:
            if (start, end) in known:
                continue
            cs, ce = _minutes(start), _minutes(end)
            # Ne pas empiler une nouvelle grille sur des créneaux existants
            # non alignés sur le même pas (évite la double réservation).
            if any(_overlaps(cs, ce, es, ee) for es, ee in active_ranges):
                continue
            slot = Slot(
                org_id=org_id,
                branch_id=branch_id,
                service_id=service_id,
                date=data.date,
                start_time=start,
                end_time=end,
                capacity=data.capacity,
                booked_count=0,
                status=SlotStatus.AVAILABLE,
                is_active=True,
                published=data.published,
                resource_id=data.resource_id,
            )
            self.db.add(slot)
            known[(start, end)] = slot
            active_ranges.append((cs, ce))

        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_CREATED,
            actor_id=actor_id,
            target_type="branch",
            target_id=branch_id,
            extra={
                "branch_id": branch_id,
                "service_id": service_id,
                "date": data.date.isoformat(),
                "excluded_by_rules": len(pairs) - len(allowed_pairs),
            },
            commit=False,
        )
        await self.db.commit()
        for pair in allowed_pairs:
            await self.db.refresh(known[pair])
        return [known[pair] for pair in allowed_pairs if known[pair].is_active]

    async def generate_slots_range(
        self,
        org_id: str,
        branch_id: str,
        service_id: str,
        data: SlotGridGenerateRequest,
        *,
        actor_id: str | None = None,
    ) -> list[Slot]:
        """Génère la grille sur une plage de dates, en UNE transaction.

        - Tout est validé avant la 1re écriture (`_validate_range`).
        - Une seule requête pour les règles actives (Tâche 3) et une seule
          pour les créneaux existants (aucun N+1 par jour).
        - Filtre Tâche 3 : fériés, fermetures, horaires spéciaux et absences
          de ressources excluent les créneaux à générer (jamais les RDV déjà
          réservés).
        - Un seul commit ; relecture idempotente uniquement sur conflit
          concurrent `uq_slots_grid` ; toute autre panne DB est relancée.
        - Retourne la grille cible complète (créée + déjà présente autorisée),
          triée par `(date, start_time)` : une relance renvoie les mêmes IDs.
        """
        from app.services.slot_rule_service import SlotRuleService

        dates, pairs = _validate_range(data)
        await self._verify_service(org_id, branch_id, service_id)
        if not dates:
            return []

        rule_svc = SlotRuleService(self.db)
        active_rules = await rule_svc.active_rules_for_range(
            org_id, branch_id, dates[0], dates[-1]
        )
        allowed_by_day: dict[date, list[tuple[str, str]]] = {
            d: rule_svc.filter_pairs(active_rules, d, service_id, data.resource_id, pairs)
            for d in dates
        }

        existing = list((await self.db.scalars(
            select(Slot).where(
                Slot.org_id == org_id,
                Slot.branch_id == branch_id,
                Slot.service_id == service_id,
                Slot.date.in_(dates),
            )
        )).all())
        # `uq_slots_grid` porte sur (org, branch, service, date, start_time) :
        # la clé de déduplication doit suivre exactement cette contrainte.
        known: dict[tuple[date, str], Slot] = {(s.date, s.start_time): s for s in existing}
        active_ranges: dict[date, list[tuple[int, int]]] = {}
        for s in existing:
            if s.is_active:
                active_ranges.setdefault(s.date, []).append((_minutes(s.start_time), _minutes(s.end_time)))

        result: dict[tuple[date, str], Slot] = {}
        created_count = 0
        for target in dates:
            day_ranges = active_ranges.setdefault(target, [])
            for start, end in allowed_by_day[target]:
                key = (target, start)
                if key in result:
                    continue
                if key in known:
                    result[key] = known[key]
                    continue
                cs, ce = _minutes(start), _minutes(end)
                # Ne pas empiler une nouvelle grille sur des créneaux actifs
                # non alignés sur le même pas (évite la double réservation).
                if any(_overlaps(cs, ce, es, ee) for es, ee in day_ranges):
                    continue
                slot = Slot(
                    id=str(uuid.uuid4()),
                    org_id=org_id,
                    branch_id=branch_id,
                    service_id=service_id,
                    date=target,
                    start_time=start,
                    end_time=end,
                    capacity=data.capacity,
                    booked_count=0,
                    status=SlotStatus.AVAILABLE,
                    is_active=True,
                    published=data.published,
                    resource_id=data.resource_id,
                )
                self.db.add(slot)
                known[key] = slot
                result[key] = slot
                day_ranges.append((cs, ce))
                created_count += 1

        sorted_slots = sorted(result.values(), key=lambda s: (s.date, s.start_time))
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_CREATED,
            actor_id=actor_id,
            target_type="branch",
            target_id=branch_id,
            extra={
                "branch_id": branch_id,
                "service_id": service_id,
                "date_from": data.date_from.isoformat(),
                "date_to": data.date_to.isoformat(),
                "created_count": created_count,
                "returned_count": len(sorted_slots),
            },
            commit=False,
        )
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            # Seul un conflit concurrent sur uq_slots_grid est idempotent :
            # toute autre panne DB (disque plein, timeout, FK…) doit remonter,
            # jamais être maquillée en 201 avec une liste vide.
            if "uq_slots_grid" not in str(exc.orig):
                raise
            logger.warning(
                "Conflit concurrent sur uq_slots_grid (org=%s, branch=%s, service=%s) : relecture idempotente",
                org_id, branch_id, service_id,
            )
            existing = list((await self.db.scalars(
                select(Slot).where(
                    Slot.org_id == org_id,
                    Slot.branch_id == branch_id,
                    Slot.service_id == service_id,
                    Slot.date.in_(dates),
                )
            )).all())
            return sorted(existing, key=lambda s: (s.date, s.start_time))
        except Exception:
            await self.db.rollback()
            raise

        refreshed: list[Slot] = []
        for slot in sorted_slots:
            await self.db.refresh(slot)
            if slot.is_active:
                refreshed.append(slot)
        return refreshed

    async def update_slot(
        self,
        org_id: str,
        slot_id: str,
        data: SlotUpdateRequest,
        *,
        branch_id: str | None = None,
        actor_id: str | None = None,
    ) -> Slot:
        slot = await self.get_slot(org_id, slot_id, branch_id=branch_id)
        changes = data.model_dump(exclude_unset=True)

        new_start = changes.get("start_time", slot.start_time)
        new_end = changes.get("end_time", slot.end_time)
        if _minutes(new_end) <= _minutes(new_start):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "INVALID_SLOT_RANGE", "message": "Plage horaire invalide"},
            )
        new_capacity = changes.get("capacity", slot.capacity)
        if new_capacity < slot.booked_count:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "CAPACITY_BELOW_BOOKED", "message": "Capacité inférieure aux places déjà réservées"},
            )
        if (new_start, new_end) != (slot.start_time, slot.end_time):
            others = (await self.db.scalars(
                select(Slot).where(
                    Slot.org_id == org_id,
                    Slot.branch_id == slot.branch_id,
                    Slot.service_id == slot.service_id,
                    Slot.date == slot.date,
                    Slot.id != slot.id,
                    Slot.is_active == True,  # noqa: E712
                )
            )).all()
            for other in others:
                if _overlaps(_minutes(new_start), _minutes(new_end), _minutes(other.start_time), _minutes(other.end_time)):
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        {"code": "SLOT_OVERLAP", "message": "Un créneau chevauche déjà cette plage"},
                    )

        raw_status = changes.pop("status", None)
        for field, value in changes.items():
            setattr(slot, field, value)
        if raw_status is not None:
            slot.status = SlotStatus(raw_status)
        # Cohérence capacité/statut sans écraser une fermeture explicite.
        if slot.status == SlotStatus.BOOKED and slot.booked_count < slot.capacity and raw_status != SlotStatus.BOOKED.value:
            slot.status = SlotStatus.AVAILABLE
        elif slot.status == SlotStatus.AVAILABLE and slot.booked_count >= slot.capacity:
            slot.status = SlotStatus.BOOKED

        slot.updated_at = datetime.now(timezone.utc)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_UPDATED,
            actor_id=actor_id,
            target_type="slot",
            target_id=slot.id,
            extra={"changes": changes, "status": raw_status},
            commit=False,
        )
        await self.db.commit()
        await self.db.refresh(slot)
        return slot

    async def delete_slot(
        self,
        org_id: str,
        slot_id: str,
        *,
        branch_id: str | None = None,
        actor_id: str | None = None,
    ) -> dict:
        """Supprime un créneau sans jamais effacer l'historique des réservations.

        - Réservations actives → 409 `SLOT_HAS_ACTIVE_BOOKINGS` (refus net).
        - Réservations passées/terminées liées → fermeture douce (on conserve
          les lignes `bookings`, le FK `ondelete=CASCADE` ne les emporte pas).
        - Aucune réservation → suppression physique.
        """
        slot = await self.get_slot(org_id, slot_id, branch_id=branch_id)
        active_count = await self.db.scalar(
            select(func.count(Booking.id)).where(
                Booking.slot_id == slot.id,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            )
        ) or 0
        if active_count > 0:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "SLOT_HAS_ACTIVE_BOOKINGS", "message": "Des réservations actives utilisent ce créneau"},
            )
        total_count = await self.db.scalar(
            select(func.count(Booking.id)).where(Booking.slot_id == slot.id)
        ) or 0

        if total_count > 0:
            slot.is_active = False
            slot.published = False
            slot.status = SlotStatus.CLOSED
            slot.updated_at = datetime.now(timezone.utc)
            outcome = {"deleted": False, "soft_closed": True}
        else:
            await self.db.delete(slot)
            outcome = {"deleted": True, "soft_closed": False}

        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_DELETED,
            actor_id=actor_id,
            target_type="slot",
            target_id=slot_id,
            extra=outcome,
            commit=False,
        )
        await self.db.commit()
        return outcome

    # ── Disponibilité & vues visiteur ────────────────────────────────────────

    async def get_availability(self, org_id: str, slot_id: str, *, branch_id: str | None = None) -> dict:
        slot = await self.get_slot(org_id, slot_id, branch_id=branch_id)
        branch = await self.db.get(Branch, slot.branch_id)
        tz_name = branch_timezone_name(branch)
        remaining = slot_remaining(slot)
        return {
            "slot_id": slot.id,
            "branch_id": slot.branch_id,
            "service_id": slot.service_id,
            "date": slot.date.isoformat(),
            "start_time": slot.start_time,
            "end_time": slot.end_time,
            "start_at": slot_local_bounds(slot, tz_name)[0].isoformat(),
            "status": slot_status_value(slot),
            "capacity": slot.capacity,
            "booked_count": slot.booked_count,
            "remaining": remaining,
            "is_available": slot_is_reservable(slot, tz_name),
            "published": slot.published,
            "resource_id": slot.resource_id,
        }

    async def list_availability_rows(
        self,
        org_id: str,
        branch_id: str,
        service_id: str | None = None,
        target_date: date | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[dict]:
        """Lignes de disponibilité au format attendu par tonde-web (`available` entier)."""
        branch = await self._get_branch(org_id, branch_id)
        tz_name = branch_timezone_name(branch)
        day = target_date or datetime.now(ZoneInfo(tz_name)).date()
        conditions = [Slot.org_id == org_id, Slot.branch_id == branch_id, Slot.is_active == True]  # noqa: E712
        if service_id:
            conditions.append(Slot.service_id == service_id)
        if start_date or end_date:
            conditions += [Slot.date >= (start_date or day), Slot.date <= (end_date or day)]
        else:
            conditions.append(Slot.date == day)
        slots = list((await self.db.scalars(
            select(Slot).where(*conditions).order_by(Slot.date, Slot.start_time)
        )).all())
        service_ids = {s.service_id for s in slots}
        services = {
            s.id: s.name
            for s in (await self.db.scalars(select(Service).where(Service.id.in_(service_ids)))).all()
        } if service_ids else {}
        return [
            {
                "slot_id": s.id,
                "service_id": s.service_id,
                "service_name": services.get(s.service_id, ""),
                "date": s.date.isoformat(),
                "start_time": s.start_time,
                "end_time": s.end_time,
                "capacity": s.capacity,
                "booked_count": s.booked_count,
                "available": slot_remaining(s),
                "status": slot_status_value(s),
            }
            for s in slots
        ]

    async def list_for_visitor(
        self,
        org_id: str,
        branch_id: str,
        service_id: str | None = None,
        target_date: date | None = None,
    ) -> list[dict]:
        """Créneaux publiés d'un jour pour le visiteur (ouverts ET complets).

        Les créneaux pleins restent visibles avec `available=False` et
        `remaining=0` pour que l'interface affiche « Complet » au lieu d'un
        trou muet. Les créneaux fermés ou non publiés sont exclus, ainsi que
        les créneaux déjà commencés pour aujourd'hui.
        """
        from app.core.access import assert_module_enabled_for_org

        await assert_module_enabled_for_org(self.db, org_id, "slots")
        branch = await self._get_branch(org_id, branch_id)
        tz_name = branch_timezone_name(branch)
        now = datetime.now(timezone.utc)
        day = target_date or datetime.now(ZoneInfo(tz_name)).date()
        if service_id:
            await self._verify_service(org_id, branch_id, service_id)

        conditions = [
            Slot.org_id == org_id,
            Slot.branch_id == branch_id,
            Slot.date == day,
            Slot.is_active == True,  # noqa: E712
            Slot.published == True,  # noqa: E712
        ]
        if service_id:
            conditions.append(Slot.service_id == service_id)
        rows = list((await self.db.scalars(
            select(Slot).where(*conditions).order_by(Slot.start_time)
        )).all())

        visible: list[Slot] = []
        for s in rows:
            status_value = slot_status_value(s)
            if status_value in (SlotStatus.CLOSED.value, SlotStatus.OCCUPIED.value):
                continue
            start_at, _ = slot_local_bounds(s, tz_name)
            if start_at <= now:
                continue
            visible.append(s)

        serialized = await serialize_slots(self.db, visible)
        # `serialize_slots` calcule `available` avec la même référence temporelle.
        return serialized

    async def available_dates(
        self,
        org_id: str,
        branch_id: str,
        service_id: str | None = None,
        *,
        month: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict:
        """Jours avec au moins un créneau réservable sur un mois ou une plage (B-06).

        Ne renvoie JAMAIS `null` : un mois vide produit des listes vides et un
        dict de compteurs vide, ce qui permet au client de distinguer « aucun
        jour ouvert » de « information inconnue ».
        """
        from app.core.access import assert_module_enabled_for_org

        await assert_module_enabled_for_org(self.db, org_id, "slots")
        branch = await self._get_branch(org_id, branch_id)
        tz_name = safe_tz_name(branch_timezone_name(branch))
        today_local = datetime.now(ZoneInfo(tz_name)).date()
        start, end = parse_date_range(month, start_date, end_date, today_local)
        if service_id:
            await self._verify_service(org_id, branch_id, service_id)

        conditions = [
            Slot.org_id == org_id,
            Slot.branch_id == branch_id,
            Slot.date >= start,
            Slot.date <= end,
            Slot.is_active == True,  # noqa: E712
            Slot.published == True,  # noqa: E712
        ]
        if service_id:
            conditions.append(Slot.service_id == service_id)
        rows = list((await self.db.scalars(select(Slot).where(*conditions))).all())

        now = datetime.now(timezone.utc)
        counts: dict[str, int] = {}
        for s in rows:
            if slot_status_value(s) != SlotStatus.AVAILABLE.value:
                continue
            if not slot_is_reservable(s, tz_name, now):
                continue
            key = s.date.isoformat()
            counts[key] = counts.get(key, 0) + 1

        dates = sorted(counts.keys())
        return {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "month": month,
            "available_dates": dates,
            "dates": dates,
            "counts": {k: counts[k] for k in dates},
        }
