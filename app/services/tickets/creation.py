"""Création de tickets — extrait de `app/services/ticket_service.py` (B-04, lot 7).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié. Les appels aux helpers Redis, QAPE et services sont routés via
la façade `app.services.ticket_service` pour rester compatible avec les tests
qui patchent `app.services.ticket_service.<nom>`.
"""
import logging
import uuid
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

# Résolution via la façade pour rester compatible avec les tests qui patchent
# `app.services.ticket_service.<nom>` (la façade réexporte ces noms).
import app.services.ticket_service as _facade
from app.core.access import assert_branch_access
from app.models.audit_log import AuditAction
from app.models.branch import Branch
from app.models.queue_log import QueueLogAction
from app.models.qape import AbuseEvent, AbusePolicy
from app.models.qape_operation import OperationState, QapeCreateOperation
from app.models.ticket import (
    PAPER_CLAIMABLE_STATUSES,
    PRIORITY_SCORES,
    Ticket,
    TicketPriority,
    TicketSource,
    TicketStatus,
    is_paper_claimable,
)
from app.models.user import User, UserRole
from app.core.config import settings
from app.schemas.ticket import CreateTicketRequest, TicketResponse
from app.services.qape_data import EventRepository
from app.services.qape_fencing import lock_for_creation_commit, lock_for_creation_commit_or_recovery
from app.services.qape_idempotency import CANONICALIZATION_VERSION, payload_hash
from app.services.qape_engine import Decision, DecisionCode
from app.services.tickets.time_rules import BURUNDI_TZ, as_utc, is_branch_open_now
from app.websocket.publisher import counter_activity_event

logger = logging.getLogger(__name__)


class TicketCreationMixin:
    """Création des tickets (mobile, QAPE, papier) et quota journalier."""

    async def create_ticket(
        self, data: CreateTicketRequest, user_id: str, org_id: str | None
    ) -> TicketResponse:
        """
        Crée un ticket et l'insère dans la file d'attente Redis.

        Idempotent : si `client_action_id` est fourni et qu'un ticket existe déjà
        pour (user, client_action_id), ce ticket est retourné sans en créer un second.

        Priorité : un client ne s'attribue jamais une priorité. Le ticket est créé en
        « standard » ; la priorité demandée est conservée dans `requested_priority` et
        un agent l'approuve ou la rejette (decide_priority).

        Args:
            data: Données de création (agency_id, service_id, priority, client_action_id)
            user_id: ID de l'utilisateur connecté
            org_id: ID de l'organisation (isolation multi-tenant)
                    Peut être None pour les clients OTP sans affiliation

        Returns:
            TicketResponse avec numéro, position, ETA et QR token

        Raises:
            HTTPException 400: Agence fermée, hors horaires, ou service inactif
            HTTPException 404: Agence ou service introuvable
            HTTPException 409: Ticket actif déjà existant, quota journalier atteint, ou
                               création déjà en cours pour cet utilisateur (double envoi)
            HTTPException 503: File d'attente indisponible (le ticket est annulé proprement)
        """
        # Existing durable intentions take precedence over policy activation,
        # service availability and the historical path. A disabled policy must
        # never turn a prior REVIEW_REQUIRED/DENIED into a new legacy creation.
        prior_operation = None
        if data.client_action_id:
            prior_operation = (await self.db.scalars(select(QapeCreateOperation).where(
                QapeCreateOperation.user_id == user_id,
                QapeCreateOperation.operation_type == 'CREATE_TICKET',
                QapeCreateOperation.client_action_id == data.client_action_id))).first()
        if prior_operation is not None:
            return await self._create_qape_ticket(data, user_id, prior_operation.org_id,
                                                   None, prior_operation=prior_operation)

        # QAPE is opt-in by effective policy. Never fall back to legacy creation
        # after a QAPE decision or infrastructure failure.
        branch = await self._get_agency_for_creation(data.agency_id, org_id)
        ticket_org = org_id or branch.org_id
        service_row = await self._get_service(data.service_id, data.agency_id, ticket_org)
        policy = await _facade.QapeDecisionEngine(self.db).effective_policy(ticket_org, service_row.id) if ticket_org else None
        if policy is not None:
            return await self._create_qape_ticket(data, user_id, ticket_org, policy)

        # Verrou court par utilisateur : deux requêtes simultanées (double tap,
        # retry réseau) ne peuvent pas passer toutes deux le contrôle
        # « 1 seul ticket actif » avant que l'une ait créé son ticket.
        #
        # Depuis la migration 012, cet invariant est garanti par un index unique
        # partiel : le verrou n'est plus qu'une OPTIMISATION (moins de conflits
        # à gérer, message plus précis). Une panne Redis ne doit donc plus
        # interrompre la création — c'est précisément ce qui rendait la prise de
        # ticket dépendante de Redis alors que la base suffit.
        locked = True
        try:
            locked = await _facade.acquire_ticket_creation_lock(user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Verrou de création indisponible (Redis) pour user={user_id}, "
                f"on s'appuie sur l'index unique : {exc}"
            )

        if not locked:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_CREATION_IN_PROGRESS",
                    "message": (
                        "Une création de ticket est déjà en cours pour votre compte. "
                        "Patientez un instant puis consultez votre ticket."
                    ),
                },
            )
        try:
            return await self._create_ticket(data, user_id, org_id)
        finally:
            # La libération ne doit jamais masquer le résultat (ou l'erreur) de la création.
            try:
                await _facade.release_ticket_creation_lock(user_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Verrou de création non libéré pour user={user_id}: {exc}")

    async def _replay_qape_committed(self, operation: QapeCreateOperation) -> TicketResponse:
        """Rehydrate only the immutable QR credential; never recalculate status/ETA."""
        ticket = await self.db.get(Ticket, operation.ticket_id) if operation.ticket_id else None
        if ticket is None or ticket.user_id != operation.user_id or not operation.response_snapshot:
            raise HTTPException(503, detail={'code': 'QAPE_REPLAY_RECOVERY_REQUIRED'})
        return TicketResponse.model_validate({**operation.response_snapshot, 'qr_token': ticket.qr_token})

    async def _create_qape_ticket(self, data, user_id, org_id, policy,
                                  prior_operation=None) -> TicketResponse:
        """Durable intent first, Redis reservation second, one fenced creation commit.

        A replay of a nonterminal operation never starts a second independent
        attempt. Unknown Lua/commit outcomes are not interpreted as denials.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        key = data.client_action_id
        if not key:
            raise HTTPException(400, detail={"code": "IDEMPOTENCY_KEY_REQUIRED"})
        digest = payload_hash(data.agency_id, data.service_id, data.priority)
        if prior_operation is not None:
            if (prior_operation.payload_hash != digest or
                prior_operation.canonicalization_version != CANONICALIZATION_VERSION):
                raise HTTPException(409, detail={'code': 'IDEMPOTENCY_PAYLOAD_CONFLICT'})
            if prior_operation.state == OperationState.COMMITTED.value and prior_operation.response_snapshot:
                return await self._replay_qape_committed(prior_operation)
            # Retain the exact original decision when a policy was disabled.
            # No automatic re-evaluation until a compatible active policy exists.
            policy = await self.db.get(AbusePolicy, prior_operation.policy_id) if prior_operation.policy_id else None
            if policy is None or not policy.enabled:
                raise HTTPException(prior_operation.response_status or 409,
                    detail=prior_operation.response_snapshot or {
                        'code': prior_operation.decision_code or 'QAPE_POLICY_INACTIVE',
                        'operation_id': prior_operation.id})
        # Pre-existing offline keys have no operation/snapshot: compare the
        # immutable creation attributes and return the legacy ticket, not a new
        # QAPE reservation. No synthetic audit decision is invented.
        existing_operation = (await self.db.scalars(select(QapeCreateOperation.id).where(
            QapeCreateOperation.user_id == user_id,
            QapeCreateOperation.operation_type == 'CREATE_TICKET',
            QapeCreateOperation.client_action_id == key))).first()
        old_ticket = None if existing_operation else await self._find_by_client_action(user_id, key)
        if old_ticket is not None:
            requested = old_ticket.requested_priority.value if old_ticket.requested_priority else 'standard'
            if (old_ticket.agency_id, old_ticket.service_id, requested) != (data.agency_id, data.service_id, data.priority):
                raise HTTPException(409, detail={"code": "IDEMPOTENCY_PAYLOAD_CONFLICT"})
            return await self._build_response(old_ticket)

        values = dict(user_id=user_id, operation_type='CREATE_TICKET', client_action_id=key,
                      payload_hash=digest, canonicalization_version=CANONICALIZATION_VERSION,
                      org_id=org_id, agency_id=data.agency_id, service_id=data.service_id,
                      state=OperationState.PENDING.value, policy_version=policy.version,
                      policy_id=policy.id, attempt_generation=0, lease_generation=0)
        dialect = self.db.bind.dialect.name
        insert_op = pg_insert if dialect == 'postgresql' else sqlite_insert
        await self.db.execute(insert_op(QapeCreateOperation).values(**values).on_conflict_do_nothing(
            index_elements=['user_id', 'operation_type', 'client_action_id']))
        await self.db.commit()  # durable intent BEFORE contacting Redis
        op = (await self.db.scalars(select(QapeCreateOperation).where(
            QapeCreateOperation.user_id == user_id,
            QapeCreateOperation.operation_type == 'CREATE_TICKET',
            QapeCreateOperation.client_action_id == key).with_for_update()
            .execution_options(populate_existing=True))).one()
        # A prior nonlocking lookup can be stale after another worker commits.
        # Refresh the identity-mapped row under the SQL lock before any retry.
        if op.payload_hash != digest or op.canonicalization_version != CANONICALIZATION_VERSION:
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_PAYLOAD_CONFLICT"})
        if op.state == OperationState.COMMITTED.value and op.response_snapshot:
            return await self._replay_qape_committed(op)
        if op.state in (OperationState.PENDING.value, OperationState.DENIED.value) and op.policy_id != policy.id:
            raise HTTPException(409, detail={'code': 'QAPE_POLICY_CHANGED', 'operation_id': op.id})
        if (op.state == OperationState.DENIED.value and op.retry_after is not None and
            as_utc(op.retry_after) <= datetime.now(timezone.utc) and
            op.decision_code in {'RATE_LIMITED', 'ACTIVE_RESTRICTION',
                                 'DAILY_QUOTA_REACHED', 'REDIS_UNAVAILABLE'}):
            # A new attempt of the SAME intent, with a NEW Redis reservation;
            # the old denial consumed neither bucket nor window.
            op.attempt_generation += 1
            op.lease_owner = None
            op.lease_expires_at = None
            op.transition(OperationState.PENDING)
            op.response_status = None
            op.response_snapshot = None
            op.retry_after = None
            await self.db.flush()
        if op.state != OperationState.PENDING.value or op.lease_owner is not None:
            raise HTTPException(op.response_status or 409, detail=op.response_snapshot or
                                {"code": op.decision_code or "QAPE_OPERATION_PENDING", "operation_id": op.id})

        engine = _facade.QapeDecisionEngine(self.db)
        initial = await engine.preflight(policy=policy, org_id=org_id,
                                         service_id=data.service_id, user_id=user_id)
        if initial.code != DecisionCode.ALLOW:
            op.transition(OperationState.REVIEW_REQUIRED if initial.code == DecisionCode.REVIEW_REQUIRED
                          else OperationState.DENIED)
            op.decision_code = initial.reason_codes[0]
            op.retry_after = initial.retry_after
            op.response_status = 202 if initial.code == DecisionCode.REVIEW_REQUIRED else 429
            op.response_snapshot = {'code': op.decision_code, 'operation_id': op.id,
                                    'reason_codes': list(initial.reason_codes)}
            await engine.record(op, initial)
            await self.db.commit()
            raise HTTPException(op.response_status, detail=op.response_snapshot)

        owner = str(uuid.uuid4())
        op.lease_owner = owner
        op.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        op.reservation_id = str(uuid.uuid4())
        op.reservation_deadline = datetime.now(timezone.utc) + timedelta(hours=24)
        limits = policy.config['limits']
        op.reservation_capacity = limits['bucket_capacity']
        reservation_id, generation, epoch, op_id = op.reservation_id, op.attempt_generation, op.lease_generation, op.id
        await self.db.commit()  # reservation identity durable BEFORE sending Lua

        try:
            decision = await engine.admit(policy=policy, org_id=org_id,
                service_id=data.service_id, user_id=user_id,
                reservation_id=reservation_id, attempt_generation=generation)
        except Exception as exc:
            # An EVAL acknowledgement may have been lost: the engine retried
            # the SAME reservation; unresolved outcomes require recovery.
            logger.error('QAPE Redis outcome unknown operation=%s', op_id, exc_info=True)
            op = await lock_for_creation_commit_or_recovery(self.db, op_id, owner, epoch)
            op.transition(OperationState.RECOVERY_REQUIRED)
            op.decision_code = 'REDIS_OUTCOME_UNKNOWN'
            op.response_status = 503
            op.response_snapshot = {'code': 'RECOVERY_REQUIRED', 'operation_id': op_id}
            await self.db.commit()
            raise HTTPException(503, detail=op.response_snapshot) from exc
        op = await lock_for_creation_commit_or_recovery(self.db, op_id, owner, epoch)
        if decision.code != DecisionCode.ALLOW:
            op.transition(OperationState.REVIEW_REQUIRED if decision.code == DecisionCode.REVIEW_REQUIRED
                          else OperationState.DENIED)
            op.decision_code = decision.reason_codes[0]
            op.retry_after = decision.retry_after
            if op.decision_code == 'REDIS_UNAVAILABLE':
                # PING failed before any Lua invocation. No reservation exists.
                op.reservation_id = None
            op.response_status = (202 if decision.code == DecisionCode.REVIEW_REQUIRED else
                                  503 if op.decision_code == 'REDIS_UNAVAILABLE' else 429)
            op.response_snapshot = {'code': (decision.code.value if decision.code == DecisionCode.REVIEW_REQUIRED
                                             else op.decision_code), 'operation_id': op_id,
                                    'reason_codes': list(decision.reason_codes)}
            if decision.retry_after:
                op.response_snapshot['retry_after_seconds'] = max(0, (
                    decision.retry_after - datetime.now(timezone.utc)).total_seconds())
            await engine.record(op, decision)
            await self.db.commit()
            raise HTTPException(op.response_status, detail=op.response_snapshot)
        op.transition(OperationState.RESERVED)
        if 'REDIS_UNAVAILABLE_BYPASS' in decision.reason_codes:
            op.reservation_id = None  # no Lua call; durable proof of bypass
            op.decision_code = 'REDIS_UNAVAILABLE_BYPASS'
        await self.db.commit()
        try:
            return await self._create_ticket(data, user_id, org_id, qape_operation=(op_id, owner, epoch, policy.id))
        except HTTPException as exc:
            # Preserve the first business refusal for replay. Compensation is
            # deferred until the worker fences all writers and verifies the DB.
            await self.db.rollback()
            op = await lock_for_creation_commit_or_recovery(self.db, op_id, owner, epoch)
            if (op.state == OperationState.RECOVERY_REQUIRED.value and
                op.decision_code == 'DAILY_QUOTA_REACHED' and
                op.response_status == 429):
                # The final quota refusal and audit were already committed.
                # Replay the durable response; do not overwrite it or reimburse
                # until the recovery worker has fenced every potential writer.
                snapshot = op.response_snapshot
                await self.db.rollback()
                raise HTTPException(429, detail=snapshot)
            op.transition(OperationState.DENIED if op.reservation_id is None
                          else OperationState.RECOVERY_REQUIRED)
            detail = exc.detail if isinstance(exc.detail, dict) else {'code': 'BUSINESS_DENIED'}
            op.decision_code = detail.get('code', 'BUSINESS_DENIED')
            op.response_status = exc.status_code
            op.response_snapshot = detail
            await self.db.commit()
            raise
        except Exception:
            # Unknown commit acknowledgement: no reimbursement on Python error.
            logger.exception('QAPE creation outcome uncertain operation=%s', op_id)
            raise

    async def _create_ticket(
        self, data: CreateTicketRequest, user_id: str | None, org_id: str | None,
        qape_operation: tuple[str, str, int, str] | None = None,
        issued_by: User | None = None,
    ) -> TicketResponse:
        """
        Logique de création (appelée sous verrou par create_ticket).

        `user_id=None` + `issued_by` : ticket PAPIER émis par le staff pour un
        client sans téléphone (voir `issue_paper_ticket`). Il n'a pas de
        propriétaire, donc pas de contrôle « un seul ticket actif » — l'index
        unique partiel ignore les NULL — jusqu'à ce qu'un client le rattache.
        """
        # ── Idempotence : même action déjà traitée → on renvoie son résultat ──
        if data.client_action_id and qape_operation is None:
            replay = await self._find_by_client_action(user_id, data.client_action_id)
            if replay is not None:
                logger.info(f"Création rejouée (idempotence): {replay.number} | user={user_id}")
                return await self._build_response(replay)

        # Récupérer la branch — si org_id est None, on cherche globalement
        # puis on utilise son org_id pour le reste
        branch = await self._get_agency_for_creation(data.agency_id, org_id)

        # Si le client n'a pas d'org, on utilise l'org de la branch
        ticket_org_id = org_id if org_id else branch.org_id

        if not is_branch_open_now(branch):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "BRANCH_CLOSED", "message": "Cette branch est fermée en ce moment"},
            )

        # Vérifier que le service existe dans cette agence et qu'il est actif
        service = await self._get_service(data.service_id, data.agency_id, ticket_org_id)
        if not service.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "SERVICE_INACTIVE", "message": "Ce service n'est pas disponible"},
            )

        # Règle DÉCISION 1 : 1 seul ticket actif par utilisateur sur toute la plateforme.
        # Un ticket papier n'a pas de propriétaire : `Ticket.user_id == None`
        # deviendrait `IS NULL` et trouverait n'importe quel autre ticket papier.
        existing = await self._get_active_ticket(user_id) if user_id is not None else None
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_ALREADY_ACTIVE",
                    "message": (
                        f"Vous avez déjà un ticket actif ({existing.number} — "
                        f"statut : {existing.status.value}). "
                        "Attendez qu'il soit terminé ou annulez-le avant d'en prendre un nouveau."
                    ),
                    "active_ticket_id": existing.id,
                    "active_ticket_number": existing.number,
                },
            )

        # Quota journalier de la branch (Branch.max_daily_tickets)
        await self._enforce_daily_limit(branch)

        # Calculer le prochain numéro de séquence (réinitialisé chaque jour)
        sequence = await self._get_next_sequence(data.agency_id, service.ticket_prefix)
        ticket_number = f"{service.ticket_prefix}-{sequence:03d}"

        # Priorité : le ticket démarre TOUJOURS en standard ; la demande attend un agent
        requested = TicketPriority(data.priority)
        requested_priority = requested if requested != TicketPriority.STANDARD else None

        ticket = Ticket(
            number=ticket_number,
            prefix=service.ticket_prefix,
            sequence=sequence,
            # Ordre de passage monotone, attribué par la base (migration 013).
            # C'est lui, et non l'horloge, qui départage deux tickets de même
            # priorité : deux créations dans la même milliseconde ne peuvent
            # plus être ordonnées par le hasard d'un UUID.
            queue_sequence=await self._next_queue_sequence(),
            user_id=user_id,
            source=(TicketSource.PAPER if issued_by is not None else TicketSource.APP).value,
            org_id=ticket_org_id,
            agency_id=data.agency_id,
            service_id=data.service_id,
            priority=TicketPriority.STANDARD,
            requested_priority=requested_priority,
            client_action_id=data.client_action_id,
            status=TicketStatus.WAITING,
        )
        if qape_operation is not None:
            op_id, owner, epoch, policy_id = qape_operation
            operation = await lock_for_creation_commit(self.db, operation_id=op_id,
                owner=owner, lease_generation=epoch)
            # Serialize quota decisions for this policy across concurrent users.
            policy_row = (await self.db.scalars(select(AbusePolicy).where(
                AbusePolicy.id == policy_id).with_for_update())).one()
            if (policy_row.org_id != ticket_org_id or operation.policy_id != policy_row.id or
                operation.policy_version != policy_row.version):
                raise HTTPException(409, detail={'code': 'QAPE_POLICY_CHANGED'})
            maximum = policy_row.config['limits']['max_tickets_per_day']
            tz = ZoneInfo(policy_row.config['counting']['timezone'])
            local_now = datetime.now(tz)
            start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            end = (local_now.replace(hour=0, minute=0, second=0, microsecond=0)
                   + timedelta(days=1)).astimezone(timezone.utc)
            count = await EventRepository(self.db).count_created(
                ticket_org_id, data.service_id, start, end, user_id=user_id)
            if count >= maximum:
                # The final serialized quota check is authoritative. Persist the
                # refusal and its audit in ONE transaction while both locks are
                # held, before any ticket/event/outbox insertion. Redis is not
                # reimbursed here: the fenced recovery worker proves absence of
                # a ticket before its idempotent compensation.
                refusal = Decision(DecisionCode.TEMPORARY_BLOCK,
                                   ('DAILY_QUOTA_REACHED',), end)
                operation.transition(OperationState.RECOVERY_REQUIRED)
                operation.decision_code = 'DAILY_QUOTA_REACHED'
                operation.retry_after = end
                operation.response_status = 429
                operation.response_snapshot = {
                    'code': 'DAILY_QUOTA_REACHED', 'operation_id': operation.id,
                    'reason_codes': ['DAILY_QUOTA_REACHED']}
                await _facade.QapeDecisionEngine(self.db).record(operation, refusal)
                await self.db.commit()
                raise HTTPException(429, detail=operation.response_snapshot)
        self.db.add(ticket)
        try:
            await self.db.flush()   # obtenir ticket.id et created_at avant commit
            if qape_operation is not None:
                operation.ticket_id = ticket.id
                operation.transition(OperationState.COMMITTED)
                reasons = (('REDIS_UNAVAILABLE_BYPASS',)
                           if operation.decision_code == 'REDIS_UNAVAILABLE_BYPASS' else ())
                await _facade.QapeDecisionEngine(self.db).record(operation, Decision(DecisionCode.ALLOW, reasons))
                self.db.add(AbuseEvent(org_id=ticket.org_id, service_id=ticket.service_id,
                    user_id=ticket.user_id, ticket_id=ticket.id,
                    request_id=operation.id, event_type='TICKET_CREATED',
                    provenance='LIVE', decision='ALLOW',
                    reason_codes=list(reasons),
                    policy_version=operation.policy_version, created_at=ticket.created_at,
                    details={'origin_service_id': ticket.service_id}))
                await self._log_action(ticket=ticket, action=QueueLogAction.TICKET_CREATED,
                    from_status=None, to_status=TicketStatus.WAITING, actor_id=user_id,
                    actor_role=UserRole.CLIENT.value, elapsed_seconds=0)
                event = counter_activity_event(agency_id=ticket.agency_id,
                    service_id=ticket.service_id, reason='ticket_created',
                    ticket_number=ticket.number, status=ticket.status.value,
                    counter_id=ticket.counter_id, counter_name=ticket.counter_name)
                event['ticket_id'] = ticket.id
                event['qape_operation_id'] = operation.id
                await _facade.OutboxService(self.db).enqueue(org_id=ticket.org_id,
                    event_type=event.get('type', 'ticket_created'), payload=event)
                snapshot = self._to_response(ticket, position=0, total=0, eta=None)
                operation.response_status = 200
                operation.response_snapshot = snapshot.model_dump(mode='json', exclude={'qr_token'})
            await self.db.commit()
        except IntegrityError as exc:
            # Course inter-instances sur (user_id, client_action_id) : le gagnant a déjà créé
            await self.db.rollback()
            if data.client_action_id and qape_operation is None:
                replay = await self._find_by_client_action(user_id, data.client_action_id)
                if replay is not None:
                    return await self._build_response(replay)
            # Violation de `uq_tickets_active_per_user` (migration 012) : une autre
            # requête — ou une autre instance — a créé un ticket actif entre notre
            # `SELECT` et notre `INSERT`. C'est exactement ce que l'index doit
            # arrêter, et c'est la base qui l'a arrêté, pas nous. On répond le
            # même 409 que le contrôle applicatif, avec le ticket gagnant, pour
            # que le client voie son vrai ticket au lieu d'une erreur serveur.
            winner = await self._get_active_ticket(user_id) if user_id is not None else None
            if winner is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "TICKET_ALREADY_ACTIVE",
                        "message": (
                            f"Vous avez déjà un ticket actif ({winner.number} — "
                            f"statut : {winner.status.value}). "
                            "Attendez qu'il soit terminé ou annulez-le avant d'en prendre un nouveau."
                        ),
                        "active_ticket_id": winner.id,
                        "active_ticket_number": winner.number,
                    },
                ) from exc
            raise
        await self.db.refresh(ticket)
        if qape_operation is not None:
            # PostgreSQL has committed; Redis queue membership is repairable.
            # Never publish here or mutate the persisted initial snapshot.
            try:
                await _facade.add_to_queue(ticket.org_id, ticket.agency_id, ticket.service_id,
                    ticket.id, PRIORITY_SCORES[TicketPriority.STANDARD],
                    sequence=ticket.queue_sequence)
            except Exception:
                logger.exception('QAPE ticket %s committed; queue repair required', ticket.id)
            return await self._replay_qape_committed(operation)

        # ── Audit trail : log la création ─────────────────────────────────────
        await self._log_action(
            ticket=ticket,
            action=QueueLogAction.TICKET_CREATED,
            from_status=None,
            to_status=TicketStatus.WAITING,
            actor_id=issued_by.id if issued_by is not None else user_id,
            actor_role=issued_by.role.value if issued_by is not None else UserRole.CLIENT.value,
            elapsed_seconds=0,
            extra={"source": TicketSource.PAPER.value} if issued_by is not None else None,
        )
        await self.db.commit()

        # Insérer dans la file Redis — segmentée par service (DÉCISION 5).
        #
        # Si Redis échoue, on ne détruit plus le ticket. L'ancien comportement
        # (annuler puis répondre 503) avait un coût absurde : la base avait
        # accepté la demande, et le client repartait sans ticket, obligé de
        # recommencer. Le ticket reste donc WAITING avec une position inconnue
        # (0 = hors file), et la réparation périodique du scheduler le remettra
        # dans la file au retour de Redis (`rebuild_queue`). C'est le même
        # arbitrage que `return_to_queue` (constat P1-11) : on dégrade, on ne
        # perd pas le travail déjà fait.
        queue_degraded = False
        try:
            position = await _facade.add_to_queue(
                ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
                PRIORITY_SCORES[TicketPriority.STANDARD],
                sequence=ticket.queue_sequence,
            )
        except Exception as exc:  # noqa: BLE001
            queue_degraded = True
            position = 0
            logger.error(
                f"Ticket {ticket.number} créé en base mais Redis indisponible "
                f"(position inconnue jusqu'à réparation) : {exc}"
            )

        # La taille de la file est une information d'affichage : son échec ne doit
        # jamais annuler un ticket DÉJÀ dans la file (constat P2-15). Avant ce
        # correctif, une erreur sur `zcard` suffisait à annuler le ticket en base
        # tout en le laissant dans le ZSET — une entrée fantôme que `_pop_and_call`
        # devait nettoyer plus tard. On dégrade l'affichage, pas la prise de ticket.
        if queue_degraded:
            total = await self._count_waiting_in_db(ticket.service_id)
        else:
            try:
                total = await _facade.get_queue_size(ticket.org_id, ticket.agency_id, ticket.service_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"Taille de file indisponible pour {ticket.number} (affichage dégradé) : {exc}"
                )
                total = position
        eta = await self.estimate_ticket_wait_minutes(
            ticket, service, persist_forecast=True
        )
        ticket.estimated_wait_minutes = eta
        await self.db.commit()

        logger.info(
            f"Ticket créé: {ticket_number} | org={ticket.org_id} | position={position} | ETA={eta}min"
            + (f" | priorité demandée={requested_priority.value}" if requested_priority else "")
        )

        # La création n'est pas une transition : `_transition` n'est pas appelé ici,
        # donc l'écran de salle et les guichets ne sauraient rien avant le prochain
        # sondage. C'est le cas le plus fréquent de la journée (un client arrive),
        # et c'est précisément celui que le poste desktop devait attendre 7 secondes.
        await self._publish_counter_activity(ticket, "ticket_created")
        # La position est déjà à l'écran du client qui vient de prendre son
        # ticket : on ne lui annonce pas « vous êtes le prochain » en plus.
        await self._mark_queue_front_known(ticket, position)
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)

        response = self._to_response(ticket, position=position, total=total, eta=eta)
        response.queue_degraded = queue_degraded
        await self._fill_context_names(response, ticket.service_id, ticket.org_id)
        await self._fill_eta_metadata(response, ticket)
        return response

    # ══ Tickets papier ═════════════════════════════════════════════════════════

    async def issue_paper_ticket(self, data: CreateTicketRequest, actor: User) -> TicketResponse:
        """
        Émet un ticket PAPIER au nom de l'agence (borne ou accueil).

        Pour le client sans smartphone, sans réseau ou sans compte : le staff
        imprime un numéro avec son QR. Le ticket entre dans la MÊME file que
        les tickets mobiles (même séquence, même ordre, mêmes statistiques),
        sans propriétaire. Le client pourra le rattacher plus tard à son
        compte en scannant le QR (`claim_paper_ticket`).

        - Rôle minimum : AGENT, dans une agence où il est affecté.
        - Pas de QAPE : la politique anti-abus compte par utilisateur, et il n'y
          en a pas. Le quota journalier de l'agence s'applique, lui.
        - Pas d'idempotence par `client_action_id` (elle est indexée par
          utilisateur) : la borne réimprime le ticket renvoyé, elle ne rejoue pas.
        """
        branch = await self._get_agency_for_creation(data.agency_id, None)
        await assert_branch_access(self.db, actor, branch.org_id, branch.id)
        data = data.model_copy(update={"client_action_id": None})
        response = await self._create_ticket(data, None, branch.org_id, issued_by=actor)
        await _facade.AuditService(self.db).log(
            org_id=branch.org_id, action=AuditAction.PAPER_TICKET_ISSUED,
            actor_id=actor.id, actor_role=actor.role.value,
            target_type="ticket", target_id=response.id,
            extra={"number": response.number, "service_id": data.service_id},
        )
        return response

    async def claim_paper_ticket(self, qr_token: str, user: User) -> TicketResponse:
        """
        Rattache un ticket papier au compte du client qui scanne son QR.

        Le QR imprimé est le titre de propriété : celui qui tient le papier
        peut le rattacher. Ensuite le ticket se suit comme un ticket mobile
        (WebSocket, notifications, historique).

        Règles :
          - ticket papier, SANS propriétaire, de moins de QR_TICKET_TTL_HOURS ;
          - encore en attente ou appelé — rattacher un ticket servi ou clos
            n'apporte rien et fausserait l'historique ;
          - le client n'a pas déjà un ticket actif (règle « un seul actif »,
            garantie aussi par l'index unique en cas de course) ;
          - le rattachement est atomique (`UPDATE … WHERE user_id IS NULL`) :
            deux téléphones qui scannent le même papier, un seul gagne.

        Raises:
            404 TICKET_NOT_FOUND       QR inconnu ou expiré
            409 TICKET_NOT_CLAIMABLE   ticket mobile, déjà rattaché, ou clos
            409 TICKET_ALREADY_ACTIVE  le client a déjà un ticket actif
        """
        ticket = (await self.db.execute(
            select(Ticket).where(Ticket.qr_token == qr_token)
        )).scalar_one_or_none()
        expiry = datetime.now(timezone.utc) - timedelta(hours=settings.QR_TICKET_TTL_HOURS)
        if ticket is None or as_utc(ticket.created_at) < expiry:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "TICKET_NOT_FOUND", "message": "Ticket introuvable ou expiré"},
            )
        if ticket.user_id == user.id:
            # Rejeu (double tap, réseau instable) : le client l'a déjà.
            return await self._build_response(ticket)
        if not is_paper_claimable(ticket):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_NOT_CLAIMABLE",
                    "message": "Ce ticket ne peut pas être ajouté à votre compte.",
                },
            )
        existing = await self._get_active_ticket(user.id)
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_ALREADY_ACTIVE",
                    "message": (
                        f"Vous avez déjà un ticket actif ({existing.number}). "
                        "Terminez-le ou annulez-le avant d'ajouter ce ticket."
                    ),
                    "active_ticket_id": existing.id,
                    "active_ticket_number": existing.number,
                },
            )
        try:
            result = await self.db.execute(
                update(Ticket)
                .where(
                    Ticket.id == ticket.id,
                    Ticket.user_id.is_(None),
                    Ticket.status.in_(PAPER_CLAIMABLE_STATUSES),
                )
                .values(user_id=user.id)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await self.db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "TICKET_NOT_CLAIMABLE",
                        "message": "Ce ticket vient d'être ajouté à un autre compte.",
                    },
                )
            await _facade.AuditService(self.db).log(
                org_id=ticket.org_id, action=AuditAction.PAPER_TICKET_CLAIMED,
                actor_id=user.id, actor_role=user.role.value,
                target_type="ticket", target_id=ticket.id,
                extra={"number": ticket.number}, commit=False,
            )
            await self.db.commit()
        except IntegrityError as exc:
            # Course : le client a pris un ticket mobile entre le contrôle et l'UPDATE.
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_ALREADY_ACTIVE",
                    "message": "Vous avez déjà un ticket actif.",
                },
            ) from exc
        await self.db.refresh(ticket)
        logger.info(f"Ticket papier rattaché: {ticket.number} | user={user.id}")
        return await self._build_response(ticket)


    async def _enforce_daily_limit(self, branch: Branch) -> None:
        """
        Applique Branch.max_daily_tickets : nombre maximum de tickets créés par jour local.

        0 signifie « illimité » (c'est la convention de la configuration de la branch).

        Raises:
            HTTPException 409: Quota journalier atteint
        """
        if not branch.max_daily_tickets:
            return
        now_local = datetime.now(BURUNDI_TZ)
        day_start_utc = now_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        created_today = (await self.db.execute(
            select(func.count(Ticket.id)).where(
                Ticket.agency_id == branch.id,
                Ticket.created_at >= day_start_utc,
            )
        )).scalar() or 0
        if created_today >= branch.max_daily_tickets:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "DAILY_LIMIT_REACHED",
                    "message": "Le nombre maximum de tickets de la journée est atteint pour cette agence",
                },
            )
