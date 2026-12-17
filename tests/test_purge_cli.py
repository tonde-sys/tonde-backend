"""Garde-fous du CLI de purge (scripts/purge.py).

Un script de suppression est dangereux par défaut : ces tests vérifient que
les décisions de sécurité sont prises avant toute connexion à la base —
  - `--apply` sans `--confirm-database` refusé ;
  - `--confirm-database` erroné refusé ;
  - une date butoir invalide refusée ;
  - les noms de tables sont validés (pas de nom arbitraire injecté).
"""
from __future__ import annotations

import pytest


def test_apply_requires_confirm_database():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args([
        "--apply", "--cutoff", "2026-01-01T00:00:00+00:00"
    ])
    with pytest.raises(SystemExit, match="confirm-database"):
        validate_args(args)


def test_apply_refuses_wrong_confirm_database(monkeypatch):
    from scripts.purge import build_parser, validate_args

    monkeypatch.setattr("scripts.purge._current_database", lambda: "production")
    args = build_parser().parse_args([
        "--apply", "--cutoff", "2026-01-01T00:00:00+00:00",
        "--confirm-database", "staging",
    ])
    with pytest.raises(SystemExit, match="confirm-database"):
        validate_args(args)


def test_invalid_cutoff_is_rejected():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args([
        "--cutoff", "pas-une-date",
    ])
    with pytest.raises(SystemExit, match="cutoff"):
        validate_args(args)


def test_unknown_table_is_rejected():
    from scripts.purge import build_parser, validate_args

    args = build_parser().parse_args([
        "--table", "users", "--cutoff", "2026-01-01T00:00:00+00:00",
    ])
    with pytest.raises(SystemExit, match="table"):
        validate_args(args)


def test_dry_run_is_default():
    from scripts.purge import build_parser

    args = build_parser().parse_args([])
    assert args.apply is False
    assert args.table == "all"
