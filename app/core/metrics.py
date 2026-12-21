"""
Métriques de requêtes en mémoire (par instance de l'API).

Alimente /health/detailed : requêtes par minute, répartition des codes HTTP, uptime.
Volontairement simple (pas de dépendance, pas d'appel réseau) : chaque instance
expose ses propres chiffres, un outil de monitoring les agrège.
"""
import logging
import time
from collections import Counter, deque

logger = logging.getLogger(__name__)

# Sources d'incidents exposées dans /metrics. Les trois séries sont toujours
# émises, même à zéro : une série qui apparaît/disparaît casse les graphes et
# les alertes Prometheus (rule 8 de CHARLE-TACHES.md : rien n'est deviné ici,
# ces trois sources sont les handlers d'erreur déjà présents dans main.py).
ERROR_SOURCES = ("unhandled", "rate_limit", "not_found")


class RequestMetrics:
    """Compteurs de requêtes HTTP sur une fenêtre glissante d'une minute."""

    WINDOW_SECONDS = 60

    def __init__(self) -> None:
        self.started_at = time.time()
        self._timestamps: deque[float] = deque()
        self.total_requests = 0
        self.by_status_class: Counter[str] = Counter()
        self.error_counts: Counter[str] = Counter({s: 0 for s in ERROR_SOURCES})
        self.last_error_at: dict[str, float] = {s: 0.0 for s in ERROR_SOURCES}
        self.metrics_scrapes = 0
        # Décompte des incohérences entre scrapes et requêtes réelles : sans
        # lui, un max(0, …) masquerait silencieusement un total faux.
        self.scrape_mismatch = 0

    def record(self, status_code: int) -> None:
        """Enregistre une requête terminée avec son code HTTP."""
        now = time.time()
        self._timestamps.append(now)
        self.total_requests += 1
        self.by_status_class[f"{status_code // 100}xx"] += 1
        self._trim(now)

    def record_error(self, source: str) -> None:
        """Enregistre un incident applicatif, à part du statut HTTP déjà compté.

        `record()` compte la réponse ; sans ce compteur séparé, un 500 et un 429
        se ressemblent dans `by_status_class` alors que le premier réveille
        l'équipe et pas le second.
        """
        self.error_counts[source] += 1
        self.last_error_at[source] = time.time()

    def record_metrics_scrape(self) -> None:
        """Compte une lecture de /metrics pour l'exclure du trafic HTTP total.

        Le monitoring ne doit pas s'auto-observer : sans cela, chaque scrape
        augmenterait `total_requests` d'une unité.
        """
        self.metrics_scrapes += 1
        if self.metrics_scrapes > self.total_requests:
            self.scrape_mismatch += 1
            # Une série Prometheus suffit pour une alerte, mais un warning
            # laisse aussi une trace immédiate dans les logs de l'instance.
            logger.warning(
                "Scrapes /metrics désynchronisées du total HTTP "
                "(scrapes=%s, requêtes=%s)",
                self.metrics_scrapes,
                self.total_requests,
            )

    def requests_last_minute(self) -> int:
        """Nombre de requêtes sur les 60 dernières secondes."""
        self._trim(time.time())
        return len(self._timestamps)

    def uptime_seconds(self) -> int:
        """Secondes écoulées depuis le démarrage de l'instance."""
        return int(time.time() - self.started_at)

    def _trim(self, now: float) -> None:
        cutoff = now - self.WINDOW_SECONDS
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()


def render_prometheus(metrics: RequestMetrics) -> str:
    """Rend les compteurs en texte Prometheus (format exposition 0.0.4).

    Function pure : elle ne modifie aucun compteur. Le formatage est fait à la
    main plutôt qu'avec `prometheus-client` : le document demande d'exposer les
    compteurs existants sans ajouter de dépendance (règle 5 de
    CHARLE-TACHES.md). Les labels sont des constantes (`2xx`, `unhandled`),
    donc aucun échappement dynamique n'est nécessaire.
    """
    lines: list[str] = []

    def family(name: str, help_text: str, kind: str, series: list[tuple[str, int | float]]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        for label, value in series:
            suffix = f"{{{label}}}" if label else ""
            lines.append(f"{name}{suffix} {value}")

    total = max(0, metrics.total_requests - metrics.metrics_scrapes)
    family(
        "tonde_http_requests_total",
        "Requêtes HTTP terminées depuis le démarrage du processus, hors scrapes /metrics.",
        "counter",
        [("", total)],
    )
    family(
        "tonde_http_responses_total",
        "Réponses HTTP par classe de statut depuis le démarrage.",
        "counter",
        [(f'class="{cls}"', metrics.by_status_class.get(cls, 0)) for cls in ("2xx", "4xx", "5xx")],
    )
    family(
        "tonde_http_requests_last_minute",
        "Requêtes HTTP sur la fenêtre glissante de 60 secondes.",
        "gauge",
        [("", metrics.requests_last_minute())],
    )
    family(
        "tonde_process_uptime_seconds",
        "Secondes depuis le démarrage de cette instance.",
        "gauge",
        [("", metrics.uptime_seconds())],
    )
    family(
        "tonde_metrics_scrape_mismatch_total",
        "Scrapes signalées sans requête HTTP correspondante, 0 si cohérent.",
        "counter",
        [("", metrics.scrape_mismatch)],
    )
    family(
        "tonde_application_errors_total",
        "Incidents applicatifs par source, comptés à part des statuts HTTP.",
        "counter",
        [(f'source="{src}"', metrics.error_counts.get(src, 0)) for src in ERROR_SOURCES],
    )
    family(
        "tonde_last_error_timestamp_seconds",
        "Horodatage UNIX du dernier incident par source, 0 si aucun.",
        "gauge",
        [(f'source="{src}"', int(metrics.last_error_at.get(src, 0.0))) for src in ERROR_SOURCES],
    )

    return "\n".join(lines) + "\n"


# Instance unique de l'application
request_metrics = RequestMetrics()
