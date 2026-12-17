"""Rétention et purge des journaux — DRY-RUN par défaut.

Exemple (lecture seule, sans risque) :
    python -m scripts.purge --cutoff 2026-01-01T00:00:00+00:00

Application après relecture du rapport dry-run :
    python -m scripts.purge --apply --confirm-database tonde_db \
        --cutoff 2026-01-01T00:00:00+00:00 --batch-size 500

Le script boucle sur les lots jusqu'à épuisement des candidats, en s'arrêtant
après `--max-batches` lots si fourni (reprise avec `--after-id`, non implémenté
ici car la clé primaire triée rend chaque lot indépendant — un nouvel appel
repart du début et ne retrouve que les lignes non encore purgées).

ATTENTION : queue_logs et audit_logs sont décrits comme « jamais supprimés »
dans leurs modèles. Ne purger qu'avec une politique de rétention validée et
un accord explicite — ce script n'autorise rien de plus qu'un nettoyage
contrôlé et tracé (le rapport JSON est la preuve de ce qui a été fait).
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.core.database import AsyncSessionLocal, engine
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.queue_log import QueueLog
from app.services.purge_service import purge_table

# Seules ces trois tables sont purgevables. Un nom arbitraire ne doit jamais
# arriver jusqu'à purge_table : la garde est au niveau du CLI, pas du service.
TABLES = {
    "queue_logs": QueueLog,
    "audit_logs": AuditLog,
    "notifications": Notification,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="Mode écriture (le défaut est un dry-run SELECT-only)",
    )
    parser.add_argument(
        "--confirm-database",
        help="Requis avec --apply : nom exact de current_database()",
    )
    parser.add_argument(
        "--cutoff",
        help="Date UTC ISO : seules les lignes créées AVANT sont éligibles. "
             "Par défaut : il y a 90 jours (politique de rétention à valider).",
    )
    parser.add_argument(
        "--table", choices=[*TABLES, "all"], default="all",
        help="Table à purger (défaut : toutes)",
    )
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument(
        "--max-batches", type=int,
        help="Nombre maximum de lots par table (secours contre un emballement)",
    )
    return parser


async def _current_database() -> str:
    """Nom réel de la base connectée — comparé à --confirm-database."""
    async with AsyncSessionLocal() as session:
        database = (await session.execute(text("SELECT current_database()"))).scalar_one()
        await session.rollback()
    return database


def validate_args(args: argparse.Namespace, database: str | None = None) -> None:
    """Refuser tout argparse invalide AVANT d'ouvrir une transaction d'écriture.

    `database` est le nom réel de current_database(), passé par main() : cette
    fonction ne fait jamais d'appel DB elle-même, ce qui la rend testable sans
    PostgreSQL et garantit qu'aucune écriture ne précède la validation.
    """
    if args.cutoff:
        try:
            datetime.fromisoformat(args.cutoff.replace("Z", "+00:00"))
        except ValueError:
            raise SystemExit("cutoff invalide : attendre une date ISO, ex. 2026-01-01T00:00:00+00:00")

    if args.table not in (*TABLES, "all"):
        raise SystemExit(f"table inconnue : {args.table}")

    if args.batch_size < 1:
        raise SystemExit("batch-size doit être >= 1")

    if args.max_batches is not None and args.max_batches < 1:
        raise SystemExit("max-batches doit être >= 1")

    if args.apply:
        if not args.confirm_database:
            raise SystemExit("apply refusé : fournir --confirm-database <nom exact de la base>")
        if database is None:
            raise SystemExit("apply refusé : nom de la base courante inconnu")
        actual = database
        if args.confirm_database != actual:
            raise SystemExit(
                f"apply refusé : --confirm-database={args.confirm_database!r} "
                f"ne correspond pas à la base courante {actual!r}"
            )


async def _run(args, database: str) -> list[dict]:
    if args.cutoff:
        cutoff = datetime.fromisoformat(args.cutoff.replace("Z", "+00:00"))
    else:
        # 90 jours par défaut : valeur conservative, à remplacer par la
        # politique de rétention retenue (aucune décision implicite ici non
        # plus — le dry-run affiche la date retenue dans son rapport JSON).
        cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    names = list(TABLES) if args.table == "all" else [args.table]
    reports = []

    for name in names:
        batches = 0
        while True:
            async with AsyncSessionLocal() as session:
                report = await purge_table(
                    session,
                    model=TABLES[name],
                    cutoff=cutoff,
                    dry_run=not args.apply,
                    batch_size=args.batch_size,
                    confirm_database=args.confirm_database if args.apply else None,
                    expected_database=database,
                )
            reports.append(report.to_dict())
            batches += 1
            if not report.has_more:
                break
            if args.max_batches and batches >= args.max_batches:
                reports.append({
                    "table": name,
                    "stopped_reason": "max_batches_reached",
                    "batches": batches,
                })
                break

    return reports


async def main(args) -> None:
    if args.apply:
        database = await _current_database()
    else:
        # En dry-run, current_database() sert seulement à l'affichage :
        # aucune confirmation n'est exigée et aucune écriture n'est faite.
        try:
            database = await _current_database()
        except Exception:  # noqa: BLE001 — le dry-run doit rester lisible même sans DB
            database = "inconnue"

    validate_args(args, database=database)
    reports = await _run(args, database)
    print(json.dumps({"database": database, "reports": reports}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = build_parser()
    cli_args = parser.parse_args()
    asyncio.run(main(cli_args))
    asyncio.run(engine.dispose())
