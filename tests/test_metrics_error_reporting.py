"""Remontée d'erreurs : chaque incident compté UNE seule fois.

Le piège : le middleware `record_request_metrics` (main.py) compte déjà la
réponse HTTP. Si les handlers appellent aussi `record()`, un 500 est compté
deux fois. Les tests ci-dessous appellent directement les handlers avec un
`request_metrics` mocké et vérifient l'appel exact.

Un 404 « métier » (ticket introuvable) n'est PAS un incident : seul un 404 de
route inexistante est remonté.
"""
from __future__ import annotations

from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Request
from app import main as main_module


class _FakeRateLimitExceeded(Exception):
    """Substitut minimal : le handler ne lit que `retry_after`."""

    retry_after = 60


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/x", "headers": []})


@pytest.mark.asyncio
async def test_unhandled_handler_records_exactly_one_error(monkeypatch):
    """Le handler 500 compte un incident et ne touche pas au compteur HTTP."""
    mocked = Mock()
    monkeypatch.setattr(main_module, "request_metrics", mocked)

    await main_module.unhandled_exception_handler(_request(), RuntimeError("boom"))

    mocked.record_error.assert_called_once_with("unhandled")
    mocked.record.assert_not_called()


@pytest.mark.asyncio
async def test_rate_limit_handler_records_exactly_one_error(monkeypatch):
    """Le handler 429 compte un incident de limitation, une seule fois."""
    mocked = Mock()
    monkeypatch.setattr(main_module, "request_metrics", mocked)

    await main_module.rate_limit_handler(_request(), _FakeRateLimitExceeded())

    mocked.record_error.assert_called_once_with("rate_limit")
    mocked.record.assert_not_called()


@pytest.mark.asyncio
async def test_not_found_handler_skips_business_404(monkeypatch):
    """Un 404 métier reste un cas nominal, pas une alerte."""
    mocked = Mock()
    monkeypatch.setattr(main_module, "request_metrics", mocked)
    exc = HTTPException(status_code=404, detail={"code": "TICKET_NOT_FOUND", "message": "introuvable"})

    await main_module.not_found_handler(_request(), exc)

    mocked.record_error.assert_not_called()


@pytest.mark.asyncio
async def test_not_found_handler_records_unknown_route(monkeypatch):
    """Une route inexistante est bien un incident (erreur de routage)."""
    mocked = Mock()
    monkeypatch.setattr(main_module, "request_metrics", mocked)
    exc = HTTPException(status_code=404, detail="Not Found")

    await main_module.not_found_handler(_request(), exc)

    mocked.record_error.assert_called_once_with("not_found")
    mocked.record.assert_not_called()
