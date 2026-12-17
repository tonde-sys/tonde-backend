"""Rétention et purge des journaux et notifications (section 8 du backlog).

Ce que ces tests protègent, dans l'ordre d'importance :

1. Le mode par défaut est SELECT-only : un dry-run ne supprime RIEN, même si
   des lignes sont éligibles. C'est la garde contre la perte accidentelle de
   preuves d'audit (les docstrings de queue_logs/audit_logs disent que ces
   lignes ne sont jamais supprimées — la purge n'est donc autorisée que via
   un script explicite et confirmé).
2. Seules les lignes strictement plus anciennes que la date butoir partent.
   Une ligne récente, même dans une table éligible, doit survivre.
3. La purge travaille par lots bornés : un lot ne dépasse jamais batch_size,
   et un curseur permet de reprendre là où le lot précédent s'est arrêté.
4. Le mode écriture exige une confirmation explicite du nom de base —
   exactement comme scripts/qape_backfill.py — pour ne jamais purger la
   mauvaise base par distraction.

Ce sont des tests d'intégration DB sur la fixture SQLite en mémoire : ils
exercent de vraies requêtes SQLAlchemy, pas des mocks.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.models.audit_log import AuditLog
from app.models.notification import Notification, NotificationChannel, NotificationStatus
from app.models.queue_log import QueueLog, QueueLogAction
from app.services.purge_service import PurgeReport, purge_table


CUTOFF = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _old() -> datetime:
    return CUTOFF - timedelta(days=1)


def _recent() -> datetime:
    return CUTOFF + timedelta(days=1)


async def _seed_queue_logs(db, count: int, when: datetime) -> None:
    """Lignes QueueLog minimales : seuls id et created_at comptent pour la purge."""
    for i in range(count):
        db.add(QueueLog(
            id=f"ql-{when.date()}-{i}",
            org_id="org-test",
            ticket_id=f"ticket-{i}",
            agency_id="agency-test",
            service_id="service-test",
            action=QueueLogAction.TICKET_CREATED,
            to_status="waiting",
            created_at=when,
        ))
    await db.commit()


async def _seed_audit_logs(db, count: int, when: datetime) -> None:
    for i in range(count):
        db.add(AuditLog(
            id=f"al-{when.date()}-{i}",
            action="login_succeeded",
            created_at=when,
        ))
    await db.commit()


async def _seed_notifications(db, count: int, when: datetime) -> None:
    for i in range(count):
        db.add(Notification(
            id=f"notif-{when.date()}-{i}",
            org_id="org-test",
            user_id="user-test",
            channel=NotificationChannel.SMS,
            status=NotificationStatus.SENT,
            title="Test",
            body="Test",
            created_at=when,
        ))
    await db.commit()


async def _count(db, model) -> int:
    return (await db.scalar(select(func.count()).select_from(model))) or 0


# ── Garantie 1 : le dry-run ne supprime rien ─────────────────────────────────

@pytest.mark.parametrize(
    "model,seed",
    [
        (QueueLog, _seed_queue_logs),
        (AuditLog, _seed_audit_logs),
        (Notification, _seed_notifications),
    ],
    ids=["queue_logs", "audit_logs", "notifications"],
)
async def test_purge_dry_run_preserves_rows(db_session, model, seed):
    """Sans apply, même des lignes éligibles restent intactes."""
    await seed(db_session, 5, _old())
    before = await _count(db_session, model)

    report = await purge_table(
        db_session, model=model, cutoff=CUTOFF, dry_run=True, batch_size=2
    )

    assert isinstance(report, PurgeReport)
    assert report.candidates == 5
    assert report.deleted == 0
    assert report.dry_run is True
    assert await _count(db_session, model) == before


# ── Garantie 2 : seules les lignes anciennes partent ─────────────────────────

@pytest.mark.parametrize(
    "model,seed",
    [
        (QueueLog, _seed_queue_logs),
        (AuditLog, _seed_audit_logs),
        (Notification, _seed_notifications),
    ],
    ids=["queue_logs", "audit_logs", "notifications"],
)
async def test_purge_deletes_only_expired_rows(db_session, model, seed):
    """Une ligne plus récente que la date butoir doit survivre à l'apply."""
    await seed(db_session, 3, _old())
    await seed(db_session, 2, _recent())

    report = await purge_table(
        db_session,
        model=model,
        cutoff=CUTOFF,
        dry_run=False,
        batch_size=10,
        confirm_database="test-db",
        expected_database="test-db",
    )

    assert report.deleted == 3
    assert await _count(db_session, model) == 2


# ── Garantie 3 : lots bornés et reprise par curseur ──────────────────────────

async def test_purge_respects_batch_size(db_session):
    """Un appel ne supprime jamais plus que batch_size lignes."""
    await _seed_queue_logs(db_session, 7, _old())

    first = await purge_table(
        db_session,
        model=QueueLog,
        cutoff=CUTOFF,
        dry_run=False,
        batch_size=3,
        confirm_database="test-db",
        expected_database="test-db",
    )

    assert first.deleted == 3
    assert first.has_more is True
    assert await _count(db_session, QueueLog) == 4


async def test_purge_reports_candidates_without_deleting_beyond_batch(db_session):
    """Le rapport compte tous les candidats, même au-delà du lot courant."""
    await _seed_audit_logs(db_session, 5, _old())

    report = await purge_table(
        db_session,
        model=AuditLog,
        cutoff=CUTOFF,
        dry_run=False,
        batch_size=2,
        confirm_database="test-db",
        expected_database="test-db",
    )

    assert report.candidates == 5
    assert report.deleted == 2
    assert report.has_more is True


# ── Garantie 4 : confirmation de base obligatoire en écriture ───────────────

async def test_apply_requires_explicit_database_confirmation(db_session):
    """Sans --confirm-database, le mode écriture refuse avant toute suppression."""
    await _seed_queue_logs(db_session, 2, _old())

    with pytest.raises(ValueError, match="confirm_database"):
        await purge_table(
            db_session,
            model=QueueLog,
            cutoff=CUTOFF,
            dry_run=False,
            batch_size=10,
            confirm_database=None,
            expected_database="production",
        )

    assert await _count(db_session, QueueLog) == 2


async def test_apply_refuses_wrong_database_name(db_session):
    """Un nom de base erroné refuse également la suppression."""
    await _seed_notifications(db_session, 2, _old())

    with pytest.raises(ValueError, match="confirm_database"):
        await purge_table(
            db_session,
            model=Notification,
            cutoff=CUTOFF,
            dry_run=False,
            batch_size=10,
            confirm_database="production",
            expected_database="staging",
        )

    assert await _count(db_session, Notification) == 2


# ── Rapport sérialisable (Journal JSON du CLI) ───────────────────────────────

async def test_purge_report_is_json_serializable(db_session):
    """Le CLI affiche le rapport en JSON : toutes les valeurs doivent être simples."""
    import json

    report = await purge_table(
        db_session, model=QueueLog, cutoff=CUTOFF, dry_run=True, batch_size=10
    )

    payload = json.loads(json.dumps(report.to_dict()))
    assert payload["dry_run"] is True
    assert payload["table"] == "queue_logs"
    assert "cutoff" in payload
