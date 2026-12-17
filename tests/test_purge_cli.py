"""Garde-fous du CLI de purge (scripts/purge.py).

Un script de suppression est dangereux par défaut : ces tests vérifient que
les décisions de sécurité sont prises avant toute transaction d'écriture —
  - `--apply` sans `--confirm-database` est refusé ;
  - `--confirm-database` erroné est refusé ;
  - le mode dry-run est le défaut ;
  - seules les trois tables autorisées par le document sont acceptées.

Ces règles viennent de docs/CHARLE-TACHES.md §7-§8 et de la convention
`scripts/qape_backfill.py` (apply + confirmation explicite de la base).
"""
from __future__ import annotations

import pytest


def test_apply_requires_confirm_database():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args(["--apply"])
    with pytest.raises(SystemExit, match="confirm-database"):
        validate_args(args, database="tonde_db")


def test_apply_refuses_wrong_confirm_database():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args([
        "--apply", "--confirm-database", "staging",
    ])
    with pytest.raises(SystemExit, match="confirm-database"):
        validate_args(args, database="production")


def test_apply_accepts_matching_database():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args([
        "--apply", "--confirm-database", "tonde_db",
    ])
    validate_args(args, database="tonde_db")


def test_unknown_table_is_rejected():
    from scripts.purge import build_parser

    # argparse refuse un nom hors de la liste avant même validate_args :
    # c'est le premier garde-fou, et il mentionne la table invalide.
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--table", "users"])


def test_dry_run_is_default():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args([])
    assert args.apply is False
    assert args.table == "all"
    validate_args(args, database="tonde_db")


def test_batch_size_rejects_zero():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args(["--batch-size", "0"])
    with pytest.raises(SystemExit, match="batch-size"):
        validate_args(args, database="tonde_db")
