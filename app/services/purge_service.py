"""Purge bornée des journaux et notifications (section 8 du backlog).

Pourquoi ce module existe : `queue_logs` et `audit_logs` portent dans leur
docstring « ces lignes ne sont jamais modifiées ni supprimées ». Les purger
est donc une décision d'exploitant, pas un nettoyage automatique :

  - le dry-run est le mode par défaut (SELECT-only) ;
  - le mode écriture exige le nom exact de la base courante, comme
    `scripts/qape_backfill.py` ;
  - les suppressions se font par lots bornés sur la clé primaire, avec un
    curseur de reprise — jamais un `DELETE` global qui verrouille une table
    chaude pendant des minutes.

Le cutoff est strict : seules les lignes avec `created_at < cutoff` sont
éligibles. Une ligne récente n'est jamais supprimée, même en mode écriture.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Any, Type

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class PurgeReport:
    """Résultat sérialisable d'un lot de purge (affiché en JSON par le CLI)."""

    table: str
    dry_run: bool
    cutoff: str
    batch_size: int
    candidates: int
    deleted: int
    has_more: bool
    last_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def purge_table(
    db: AsyncSession,
    *,
    model: Type[Any],
    cutoff: datetime,
    dry_run: bool = True,
    batch_size: int = 200,
    confirm_database: str | None = None,
    expected_database: str | None = None,
) -> PurgeReport:
    """Purger un lot de lignes plus anciennes que `cutoff`.

    `confirm_database` doit être fourni et égal à `expected_database` dès que
    `dry_run` est False : c'est la garde contre une purge sur la mauvaise base.
    En dry-run, aucun DELETE n'est émis — le rapport compte seulement les
    candidats qui seraient supprimés.
    """
    if batch_size < 1:
        raise ValueError("batch_size doit être >= 1")

    if not dry_run and (
        not confirm_database
        or confirm_database != expected_database
    ):
        # Ne pas信赖 le nom fourni sans le comparer à la base réellement
        # connectée : un simple `--confirm-database production` saisi par
        # distraction ne doit pas purger une autre base.
        raise ValueError(
            "confirm_database doit être fourni et égal au nom de la base courante"
        )

    table = model.__tablename__
    pk = model.__table__.primary_key.columns.values()[0]

    total = (
        await db.scalar(
            select(func.count())
            .select_from(model)
            .where(model.created_at < cutoff)
        )
    ) or 0

    # Tri par clé primaire : l'ordre est stable entre deux lots, ce qui rend
    # le curseur `after_id` fiable même si plusieurs lignes ont la même date.
    rows = (
        await db.scalars(
            select(pk)
            .where(model.created_at < cutoff)
            .order_by(pk)
            .limit(batch_size)
        )
    ).all()

    deleted = 0
    if rows and not dry_run:
        result = await db.execute(
            delete(model).where(pk.in_(rows))
        )
        deleted = result.rowcount or 0
        await db.commit()

    return PurgeReport(
        table=table,
        dry_run=dry_run,
        cutoff=cutoff.isoformat(),
        batch_size=batch_size,
        candidates=total,
        deleted=deleted,
        has_more=(total - deleted) > 0,
        last_id=str(rows[-1]) if rows else None,
    )
