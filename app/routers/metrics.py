"""Observabilité : route /metrics au format Prometheus.

Pourquoi un router dédié plutôt que d'ajouter à `health.py` : ce dernier ne
renvoie que du JSON (sondes de liveness/readiness), alors que Prometheus attend
du texte brut. Mélanger les deux casserait la cohérence des deux endpoints.

La route est protégée par un token dédié, pas par un JWT utilisateur : un
scrapeur automatique ne peut pas « se connecter » toutes les 15 secondes, et
donner un JWT de staff à un outil de monitoring serait une surface d'abus de
plus. En production, `Settings` refuse de démarrer sans `METRICS_TOKEN`.
"""
import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app.core.config import settings
from app.core.metrics import render_prometheus, request_metrics

router = APIRouter(tags=["📈 Observabilité"])


def require_metrics_token(authorization: str | None = Header(default=None)) -> None:
    """Vérifie le token de scrape en temps constant (pas de fuite par timing).

    On lit `Authorization: Bearer <token>` plutôt qu'un header maison : c'est
    le format que Prometheus sait envoyer nativement dans `scrape_configs`,
    donc moins de configuration côté monitoring.
    """
    expected = settings.METRICS_TOKEN

    def _unauthorized(message: str) -> HTTPException:
        # Un proxy qui mettrait en cache un 401 bloquerait le scrapeur après
        # une rotation de token — la même directive que sur la réponse 200.
        return HTTPException(
            status_code=401,
            detail={"code": "METRICS_UNAUTHORIZED", "message": message},
            headers={
                "WWW-Authenticate": "Bearer",
                "Cache-Control": "no-store",
            },
        )

    if not expected:
        # En développement, un token vide laisse la route accessible : c'est
        # pratique pour debugger. L'audit de configuration interdit ce cas en
        # production (voir config.py, _audit_configuration).
        if not settings.is_development:
            raise _unauthorized("Token de scrape non configuré")
        return

    scheme, _, token = authorization.partition(" ") if authorization else ("", "", "")
    # RFC 7235 : le schéma d'authentification est insensible à la casse.
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized("Token de scrape invalide")
    # compare_digest sur des str lève TypeError pour les caractères non-ASCII :
    # on compare des octets pour toujours répondre 401, jamais 500.
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise _unauthorized("Token de scrape invalide")


@router.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
async def prometheus_metrics(
    request: Request,  # noqa: ARG001 — requis par slowapi pour le middleware de limite
    _: None = Depends(require_metrics_token),
) -> PlainTextResponse:
    """Expose les compteurs en mémoire de cette instance, au format Prometheus."""
    # Le middleware comptabilise cette requête ; on l'annule pour que le
    # monitoring ne s'auto-observe pas dans le total des requêtes HTTP.
    request_metrics.record_metrics_scrape()
    return PlainTextResponse(
        content=render_prometheus(request_metrics),
        headers={"Cache-Control": "no-store"},  # un proxy ne doit pas figer la valeur
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
