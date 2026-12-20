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

import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError

from app.core.config import Settings


@pytest.fixture
def metrics_token(monkeypatch):
    """Token de scrape dédié, injecté dans les settings de test."""
    monkeypatch.setattr("app.core.config.settings.METRICS_TOKEN", "token-de-test-metrics", raising=False)
    return "token-de-test-metrics"


@pytest_asyncio.fixture
async def metrics_client(metrics_token):
    """Client ASGI minimal : /metrics ne touche ni à la DB ni à Redis.

    La fixture `api` du projet exige une vraie Redis (port 6380) indisponible
    sur le poste de développement. Ici on monte l'app telle quelle avec un
    client httpx ASGI : le token et le rendu des compteurs suffisent. La CI,
    elle, exécute aussi les tests avec la pile complète.
    """
    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def _bearer(token: str) -> dict[str, str]:
    """Header standard que Prometheus sait envoyer nativement."""
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_metrics_requires_token(metrics_client, metrics_token):
    """Sans token, la route refuse l'accès avant toute lecture des compteurs."""
    response = await metrics_client.get("/metrics")

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "METRICS_UNAUTHORIZED"


@pytest.mark.asyncio
async def test_unauthorized_response_is_not_cacheable(metrics_client):
    """M-03 : un 401 mis en cache bloquerait un scrapeur après rotation du token."""
    response = await metrics_client.get("/metrics")

    assert response.headers.get("cache-control") == "no-store"


@pytest.mark.asyncio
async def test_failed_auth_counts_as_4xx_not_as_scrape(metrics_client):
    """Finding 4 : un 401 est du trafic 4xx, pas une scrape réussie."""
    from app.core.metrics import request_metrics

    before_4xx = request_metrics.by_status_class.get("4xx", 0)
    before_scrapes = request_metrics.metrics_scrapes

    response = await metrics_client.get("/metrics")  # sans token → 401

    assert response.status_code == 401
    assert request_metrics.by_status_class.get("4xx", 0) == before_4xx + 1
    assert request_metrics.metrics_scrapes == before_scrapes


@pytest.mark.asyncio
async def test_dev_with_empty_token_is_public(metrics_client, monkeypatch):
    """Finding 5 : en développement, un token vide laisse la route lisible."""
    monkeypatch.setattr("app.routers.metrics.settings.METRICS_TOKEN", "")
    monkeypatch.setattr("app.routers.metrics.settings.ENVIRONMENT", "development")

    response = await metrics_client.get("/metrics")

    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [
    "Bearer mauvais-token",
    "Bearer  token-de-test-metrics",  # double espace → 401
    "Bearer ",                        # token vide
])
async def test_metrics_rejects_invalid_tokens(metrics_client, metrics_token, header):
    """Fail-closed sur toutes les variantes, sans jamais lever de 500."""
    response = await metrics_client.get("/metrics", headers={"Authorization": header})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_metrics_accepts_lowercase_bearer(metrics_client, metrics_token):
    """RFC 7235 : le schéma d'authentification est insensible à la casse."""
    response = await metrics_client.get(
        "/metrics", headers={"Authorization": f"bearer {metrics_token}"}
    )
    assert response.status_code == 200


def test_non_ascii_token_is_rejected_without_500(monkeypatch):
    """Un token non-ASCII ne doit pas lever TypeError dans compare_digest."""
    from fastapi import HTTPException
    from app.routers.metrics import require_metrics_token

    monkeypatch.setattr("app.routers.metrics.settings.METRICS_TOKEN", "secret")
    with pytest.raises(HTTPException) as exc:
        require_metrics_token(authorization="Bearer tokén")
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_metrics_returns_prometheus_text(metrics_client, metrics_token):
    """Le bon token renvoie du texte Prometheus, pas du JSON."""
    response = await metrics_client.get("/metrics", headers=_bearer(metrics_token))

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


def test_staging_requires_metrics_token():
    """M-01 : staging avec un token vide rendrait /metrics public."""
    with pytest.raises(ValidationError, match="METRICS_TOKEN"):
        Settings(
            ENVIRONMENT="staging",
            DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
            JWT_SECRET_KEY="a" * 48,
            DEBUG=False,
            METRICS_TOKEN="",
            _env_file=None,
        )


def test_metrics_token_must_be_strong():
    """M-02 : un token court ou connu ne doit pas passer l'audit."""
    for token in ("a", "token", "CHANGE_ME_TOKEN_SCRAPE"):
        with pytest.raises(ValidationError, match="METRICS_TOKEN"):
            Settings(
                ENVIRONMENT="production",
                DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
                JWT_SECRET_KEY="a" * 48,
                DEBUG=False,
                METRICS_TOKEN=token,
                _env_file=None,
            )
