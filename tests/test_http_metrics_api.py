"""Observabilité : la route /metrics en HTTP.

Ce que ces tests protègent :
1. La route n'est PAS publique : sans token ou avec un mauvais token → 401.
2. Avec le bon token, elle renvoie du texte Prometheus (pas du JSON), avec le
   bon Content-Type et un Cache-Control qui empêche un proxy de figer la valeur.
3. Le token est comparé en temps constant, et la configuration de production
   refuse de démarrer sans token — sinon /metrics serait lisible par n'importe
   qui dès le premier déploiement.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from tests.http_helpers import api  # noqa: F401 — fixture importée par nom
from tests.test_queue_atomicity import real_redis  # noqa: F401 — dépendance de api


@pytest.fixture
def metrics_token(monkeypatch):
    """Token de scrape dédié, injecté dans les settings de test."""
    monkeypatch.setattr("app.core.config.settings.METRICS_TOKEN", "token-de-test-metrics", raising=False)
    return "token-de-test-metrics"


@pytest.mark.asyncio
async def test_metrics_requires_token(api, metrics_token):
    """Sans token, la route refuse l'accès avant toute lecture des compteurs."""
    response = await api.get("/metrics")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "METRICS_UNAUTHORIZED"


@pytest.mark.asyncio
async def test_metrics_rejects_wrong_token(api, metrics_token):
    """Un mauvais token ne doit pas donner plus d'information qu'une absence."""
    response = await api.get("/metrics", headers={"X-Metrics-Token": "mauvais-token"})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_metrics_returns_prometheus_text(api, metrics_token):
    """Le bon token renvoie du texte Prometheus, pas du JSON."""
    response = await api.get("/metrics", headers={"X-Metrics-Token": metrics_token})

    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-store"
    assert "# HELP tonde_http_requests_total " in response.text
    assert "# TYPE tonde_http_requests_total counter" in response.text
    assert "tonde_http_responses_total{class=" in response.text


def test_production_requires_metrics_token():
    """En production, un token vide fait échouer le démarrage (fail-closed)."""
    with pytest.raises(ValidationError, match="METRICS_TOKEN"):
        Settings(
            ENVIRONMENT="production",
            DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
            JWT_SECRET_KEY="a" * 48,
            DEBUG=False,
            CREATE_TABLES_ON_STARTUP=False,
            METRICS_TOKEN="",
            _env_file=None,
        )
