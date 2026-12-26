"""
Service SlotRuleService — Règles de génération de créneaux (Lot B, Tâche 3).

Distingue strictement :
- les RÈGLES (`slot_rules`) : calendrier d'exception (fériés, fermetures,
  horaires spéciaux, absences de ressources) ;
- les CRÉNEAUX MATÉRIALISÉS (`slots`) : seules disponibilités réservables par
  le visiteur.

Un par défaut `self.db.commit()` par méthode publique de mutation, audit en
même transaction (`commit=False`). Aucune notification ne part de ce service
(fermer un créneau ne libère pas de place).
"""
from datetime import date, datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditAction
from app.models.branch import Branch, Service
from app.models.slot import ACTIVE_BOOKING_STATUSES, Booking, Slot, SlotRule, SlotStatus
from app.schemas.slot_rule import (
    SlotRuleCreateRequest,
    SlotRuleUpdateRequest,
    validate_rule_fields,
)
from app.services.audit_service import AuditService


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


class SlotRuleService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ── Vérifications internes ───────────────────────────────────────────────

    async def _verify_branch(self, org_id: str, branch_id: str) -> Branch:
        branch = await self.db.scalar(
            select(Branch).where(Branch.id == branch_id, Branch.org_id == org_id)
        )
        if branch is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "BRANCH_NOT_FOUND", "message": "Agence introuvable"},
            )
        return branch

    async def _verify_service_scope(
        self, org_id: str, branch_id: str, service_id: str | None
    ) -> None:
        if not service_id:
            return
        service = await self.db.scalar(
            select(Service.id).where(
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

    async def _get_rule(self, org_id: str, branch_id: str, rule_id: str) -> SlotRule:
        rule = await self.db.scalar(
            select(SlotRule).where(
                SlotRule.id == rule_id,
                SlotRule.org_id == org_id,
                SlotRule.branch_id == branch_id,
            )
        )
        if rule is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SLOT_RULE_NOT_FOUND", "message": "Règle introuvable"},
            )
        return rule

    # ── Prédicats purs de filtrage ───────────────────────────────────────────

    @staticmethod
    def applies_to_day(
        rule: SlotRule,
        day: date,
        service_id: str,
        resource_id: str | None,
    ) -> bool:
        if not rule.is_active:
            return False
        if not (rule.start_date <= day <= rule.end_date):
            return False
        if rule.weekdays is not None and day.weekday() not in rule.weekdays:
            return False
        if rule.service_id is not None and rule.service_id != service_id:
            return False
        # Absence d'un professionnel : ne concerne que les créneaux qui lui sont
        # assignés (les créneaux collectifs sans ressource ne sont pas bloqués).
        if rule.rule_type == "absence":
            return bool(resource_id and rule.resource_id == resource_id)
        # Pour les autres règles, un `resource_id` non NULL restreint la règle à
        # cette ressource ; NULL s'applique à toutes les ressources.
        if rule.resource_id is not None:
            return resource_id == rule.resource_id
        return True

    @staticmethod
    def pair_blocked_by(rule: SlotRule, pair_start: str, pair_end: str) -> bool:
        """Vrai si la règle (déjà applicable au jour) exclut la plage."""
        p_start, p_end = _minutes(pair_start), _minutes(pair_end)
        if rule.rule_type == "holiday":
            return True
        if rule.rule_type == "special_hours":
            # Pour `special_hours`, False = hors fenêtre ouverte.
            return _minutes(rule.start_time) <= p_start and p_end <= _minutes(rule.end_time)  # type: ignore[arg-type]
        # `closure` / `absence`
        if rule.start_time is None or rule.end_time is None:
            return True
        return _overlaps(p_start, p_end, _minutes(rule.start_time), _minutes(rule.end_time))

    @classmethod
    def filter_pairs(
        cls,
        rules: list[SlotRule],
        day: date,
        service_id: str,
        resource_id: str | None,
        pairs: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        applicable = [
            r for r in rules
            if cls.applies_to_day(r, day, service_id, resource_id)
        ]
        special_windows = [r for r in applicable if r.rule_type == "special_hours"]
        blockers = [r for r in applicable if r.rule_type != "special_hours"]

        kept: list[tuple[str, str]] = []
        for start, end in pairs:
            if any(cls.pair_blocked_by(r, start, end) for r in blockers):
                continue
            # Si des horaires spéciaux s'appliquent, le créneau doit tenir dans
            # AU MOINS une fenêtre d'ouverture spéciale du jour.
            if special_windows and not any(
                cls.pair_blocked_by(w, start, end) for w in special_windows
            ):
                continue
            kept.append((start, end))
        return kept

    # ── Lecture ──────────────────────────────────────────────────────────────

    async def list_rules(
        self,
        org_id: str,
        branch_id: str,
        *,
        rule_type: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        include_inactive: bool = True,
    ) -> list[SlotRule]:
        await self._verify_branch(org_id, branch_id)
        conditions = [SlotRule.org_id == org_id, SlotRule.branch_id == branch_id]
        if rule_type:
            conditions.append(SlotRule.rule_type == rule_type)
        if not include_inactive:
            conditions.append(SlotRule.is_active == True)  # noqa: E712
        if start_date is not None:
            conditions.append(SlotRule.end_date >= start_date)
        if end_date is not None:
            conditions.append(SlotRule.start_date <= end_date)
        rows = await self.db.scalars(
            select(SlotRule).where(*conditions).order_by(SlotRule.start_date, SlotRule.created_at)
        )
        return list(rows)

    async def rules_for_date(
        self, org_id: str, branch_id: str, service_id: str, day: date
    ) -> list[SlotRule]:
        rows = await self.db.scalars(
            select(SlotRule).where(
                SlotRule.org_id == org_id,
                SlotRule.branch_id == branch_id,
                SlotRule.is_active == True,  # noqa: E712
                SlotRule.start_date <= day,
                SlotRule.end_date >= day,
                or_(SlotRule.service_id.is_(None), SlotRule.service_id == service_id),
            )
        )
        return list(rows)

    async def active_rules_for_range(
        self, org_id: str, branch_id: str, start_date: date, end_date: date
    ) -> list[SlotRule]:
        """Règles actives de l'agence recouvrant [start_date, end_date] en 1 requête.

        Le filtrage fin par jour / service / ressource est ensuite effectué en
        mémoire par `filter_pairs` (aucune requête N+1 par jour de la plage).
        """
        rows = await self.db.scalars(
            select(SlotRule).where(
                SlotRule.org_id == org_id,
                SlotRule.branch_id == branch_id,
                SlotRule.is_active == True,  # noqa: E712
                SlotRule.start_date <= end_date,
                SlotRule.end_date >= start_date,
            )
        )
        return list(rows)

    async def filter_pairs_for_date(
        self,
        org_id: str,
        branch_id: str,
        service_id: str,
        resource_id: str | None,
        day: date,
        pairs: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        if not pairs:
            return []
        rules = await self.rules_for_date(org_id, branch_id, service_id, day)
        return self.filter_pairs(rules, day, service_id, resource_id, pairs)

    # ── Fermeture sûre des créneaux déjà matérialisés ────────────────────────

    async def _close_unbooked_materialized(self, rule: SlotRule) -> int:
        """Ferme les créneaux déjà matérialisés, sans réservation active, exclus par la règle.

        Les créneaux ayant des réservations actives (`pending`/`confirmed`) ne
        sont JAMAIS touchés : les RDV existants restent consultables et valides.
        """
        if not rule.is_active:
            return 0

        candidates = list((await self.db.scalars(
            select(Slot).where(
                Slot.org_id == rule.org_id,
                Slot.branch_id == rule.branch_id,
                Slot.date >= rule.start_date,
                Slot.date <= rule.end_date,
                Slot.status != SlotStatus.CLOSED,
            )
        )).all())
        if rule.service_id is not None:
            candidates = [s for s in candidates if s.service_id == rule.service_id]
        if not candidates:
            return 0

        booked_ids = set((await self.db.scalars(
            select(Booking.slot_id).where(
                Booking.slot_id.in_([s.id for s in candidates]),
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            ).distinct()
        )).all())

        # Toutes les règles actives de l'agence sur la période : la décision de
        # fermer un créneau repose sur la combinaison des règles (ex. deux
        # fenêtres `special_hours` matin/après-midi cumulables).
        active_rules = list((await self.db.scalars(
            select(SlotRule).where(
                SlotRule.org_id == rule.org_id,
                SlotRule.branch_id == rule.branch_id,
                SlotRule.is_active == True,  # noqa: E712
                SlotRule.start_date <= rule.end_date,
                SlotRule.end_date >= rule.start_date,
            )
        )).all())

        now = datetime.now(timezone.utc)
        closed = 0
        for slot in candidates:
            if slot.id in booked_ids or slot.booked_count > 0:
                continue
            allowed = self.filter_pairs(
                active_rules,
                slot.date,
                slot.service_id,
                slot.resource_id,
                [(slot.start_time, slot.end_time)],
            )
            if not allowed:
                slot.is_active = False
                slot.published = False
                slot.status = SlotStatus.CLOSED
                slot.updated_at = now
                closed += 1
        return closed

    # ── Écriture (un seul commit par méthode) ────────────────────────────────

    async def create_rule(
        self,
        org_id: str,
        branch_id: str,
        data: SlotRuleCreateRequest,
        *,
        actor_id: str | None = None,
    ) -> tuple[SlotRule, int]:
        await self._verify_branch(org_id, branch_id)
        await self._verify_service_scope(org_id, branch_id, data.service_id)

        rule = SlotRule(
            org_id=org_id,
            branch_id=branch_id,
            service_id=data.service_id,
            resource_id=data.resource_id,
            rule_type=data.rule_type,
            start_date=data.start_date,
            end_date=data.end_date or data.start_date,
            weekdays=data.weekdays,
            start_time=data.start_time,
            end_time=data.end_time,
            label=data.label,
            is_active=True,
            created_by=actor_id,
        )
        self.db.add(rule)
        closed_count = await self._close_unbooked_materialized(rule)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_UPDATED,
            actor_id=actor_id,
            target_type="slot_rule",
            target_id=rule.id,
            extra={
                "event": "slot_rule_created",
                "rule_type": rule.rule_type,
                "branch_id": branch_id,
                "start_date": rule.start_date.isoformat(),
                "end_date": rule.end_date.isoformat(),
                "closed_unbooked_slots": closed_count,
            },
            commit=False,
        )
        await self.db.commit()
        await self.db.refresh(rule)
        return rule, closed_count

    async def update_rule(
        self,
        org_id: str,
        branch_id: str,
        rule_id: str,
        data: SlotRuleUpdateRequest,
        *,
        actor_id: str | None = None,
    ) -> tuple[SlotRule, int]:
        rule = await self._get_rule(org_id, branch_id, rule_id)
        changes = data.model_dump(exclude_unset=True)

        merged_start_date = changes.get("start_date", rule.start_date)
        merged_end_date = changes.get("end_date", rule.end_date) or merged_start_date
        # Si start_date change sans end_date explicite, conserver l'amplitude.
        if "start_date" in changes and "end_date" not in changes and rule.end_date >= rule.start_date:
            span = rule.end_date - rule.start_date
            merged_end_date = max(merged_start_date, changes["start_date"] + span)
        merged_start_time = changes.get("start_time", rule.start_time)
        merged_end_time = changes.get("end_time", rule.end_time)
        merged_service_id = changes.get("service_id", rule.service_id)
        merged_resource_id = changes.get("resource_id", rule.resource_id)

        try:
            validate_rule_fields(
                rule_type=rule.rule_type,
                start_date=merged_start_date,
                end_date=merged_end_date,
                start_time=merged_start_time,
                end_time=merged_end_time,
                resource_id=merged_resource_id,
            )
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "INVALID_SLOT_RULE", "message": str(exc)},
            ) from exc

        await self._verify_service_scope(org_id, branch_id, merged_service_id)
        if rule.rule_type == "holiday":
            merged_start_time = None
            merged_end_time = None

        rule.start_date = merged_start_date
        rule.end_date = merged_end_date
        rule.start_time = merged_start_time
        rule.end_time = merged_end_time
        rule.service_id = merged_service_id
        rule.resource_id = merged_resource_id
        if "weekdays" in changes:
            rule.weekdays = changes["weekdays"]
        if "label" in changes:
            label = changes["label"]
            rule.label = (label.strip() or None) if isinstance(label, str) else None
        if "is_active" in changes and changes["is_active"] is not None:
            rule.is_active = changes["is_active"]
        rule.updated_at = datetime.now(timezone.utc)

        closed_count = await self._close_unbooked_materialized(rule)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_UPDATED,
            actor_id=actor_id,
            target_type="slot_rule",
            target_id=rule.id,
            extra={
                "event": "slot_rule_updated",
                "changes": {k: (v.isoformat() if isinstance(v, date) else v) for k, v in changes.items()},
                "closed_unbooked_slots": closed_count,
            },
            commit=False,
        )
        await self.db.commit()
        await self.db.refresh(rule)
        return rule, closed_count

    async def delete_rule(
        self,
        org_id: str,
        branch_id: str,
        rule_id: str,
        *,
        actor_id: str | None = None,
    ) -> dict:
        rule = await self._get_rule(org_id, branch_id, rule_id)
        payload = {"deleted": True, "rule_id": rule.id, "rule_type": rule.rule_type}
        await self.db.delete(rule)
        await AuditService(self.db).log(
            org_id=org_id,
            action=AuditAction.SLOT_UPDATED,
            actor_id=actor_id,
            target_type="slot_rule",
            target_id=rule_id,
            extra={"event": "slot_rule_deleted", "branch_id": branch_id},
            commit=False,
        )
        await self.db.commit()
        return payload
