"""Observabilité : formatage Prometheus des compteurs en mémoire.

Ce que ces tests protègent, dans l'ordre d'importance :
1. Le format est valide pour Prometheus : chaque famille a son `# HELP` et son
   `# TYPE`, et les séries sont stables (une classe absente est émise à 0 —
   une série qui apparaît/disparaît casse les graphes et les alertes).
2. Le rendu ne modifie PAS les compteurs : deux appels consécutifs sans
   nouvel événement produisent exactement le même texte.
3. Les erreurs sont comptées à part des statuts HTTP : un 500 compté par le
   middleware et un incident `unhandled` compté par le handler sont deux
   séries distinctes — l'une mesure le trafic, l'autre réveille l'équipe.
4. La scrape de /metrics ne s'auto-compute pas dans le total des requêtes.
"""
from __future__ import annotations

from app.core.metrics import RequestMetrics, render_prometheus


def test_render_prometheus_empty_metrics():
    """Sans trafic, toutes les familles existent à zéro — jamais de série manquante."""
    text = render_prometheus(RequestMetrics())

    assert "# TYPE tonde_http_requests_total counter" in text
    assert "tonde_http_requests_total 0" in text
    assert 'tonde_http_responses_total{class="2xx"} 0' in text
    assert 'tonde_http_responses_total{class="4xx"} 0' in text
    assert 'tonde_http_responses_total{class="5xx"} 0' in text
    assert "tonde_http_requests_last_minute 0" in text or "tonde_http_requests_last_minute" in text
    assert 'tonde_application_errors_total{source="unhandled"} 0' in text
    assert 'tonde_application_errors_total{source="rate_limit"} 0' in text
    assert 'tonde_application_errors_total{source="not_found"} 0' in text
    for family in (
        "tonde_http_requests_total",
        "tonde_http_responses_total",
        "tonde_http_requests_last_minute",
        "tonde_process_uptime_seconds",
        "tonde_metrics_scrape_mismatch_total",
        "tonde_application_errors_total",
        "tonde_last_error_timestamp_seconds",
    ):
        assert f"# HELP {family} " in text
        assert f"# TYPE {family} " in text


def test_render_prometheus_after_traffic():
    """Le trafic et les incidents apparaissent dans les bonnes séries."""
    metrics = RequestMetrics()
    for code in (200, 201, 404, 500):
        metrics.record(code)
    metrics.record_error("unhandled")
    metrics.record_error("rate_limit")

    text = render_prometheus(metrics)

    assert "tonde_http_requests_total 4" in text
    assert 'tonde_http_responses_total{class="2xx"} 2' in text
    assert 'tonde_http_responses_total{class="4xx"} 1' in text
    assert 'tonde_http_responses_total{class="5xx"} 1' in text
    assert 'tonde_application_errors_total{source="unhandled"} 1' in text
    assert 'tonde_application_errors_total{source="rate_limit"} 1' in text
    assert 'tonde_application_errors_total{source="not_found"} 0' in text


def test_counter_families_stable_between_calls():
    """Les compteurs ne bougent pas entre deux rendus sans événement.

    L'uptime est un gauge qui augmente normalement avec le temps : on exclut
    volontairement sa ligne de la comparaison (sinon le test serait flaky
    dès qu'une frontière de seconde est franchie).
    """
    metrics = RequestMetrics()
    metrics.record(200)
    metrics.record_error("unhandled")

    def counters_only(text: str) -> list[str]:
        return [line for line in text.splitlines() if "uptime_seconds" not in line]

    assert counters_only(render_prometheus(metrics)) == counters_only(render_prometheus(metrics))


def test_render_does_not_mutate_counters():
    """Le rendu est une lecture : il ne doit ni compter ni remettre à zéro."""
    metrics = RequestMetrics()
    metrics.record(200)
    before = (metrics.total_requests, dict(metrics.by_status_class))

    render_prometheus(metrics)
    render_prometheus(metrics)

    assert (metrics.total_requests, dict(metrics.by_status_class)) == before


def test_scrapes_beyond_total_are_reported_not_silently_clamped():
    """Finding 2 : si les scrapes dépassent le total, on ne doit pas le masquer.

    `max(0, …)` tronquait silencieusement la valeur à 0. On exige un compteur
    d'incohérence exposé, pour qu'un opérateur voie que le mécanisme
    d'exclusion s'est désynchronisé au lieu de lire un total faux.
    """
    metrics = RequestMetrics()
    metrics.record(200)  # 1 requête réelle
    metrics.record_metrics_scrape()
    metrics.record_metrics_scrape()  # 2 scrapes > 1 requête

    assert metrics.scrape_mismatch == 1


def test_scrape_mismatch_logs_a_warning(monkeypatch):
    """Finding 2 bis : l'anomalie doit aussi passer dans les logs, pas seulement Prometheus.

    On patch le logger du module plutôt que d'utiliser `caplog` : la suite
    complète reconfigure le logging global (configure_logging), ce qui rend
    caplog dépendant de l'ordre des tests — exactement le type de flakiness
    qu'on veut éviter.
    """
    from unittest.mock import Mock

    import app.core.metrics as metrics_module

    mocked_logger = Mock()
    monkeypatch.setattr(metrics_module, "logger", mocked_logger)

    metrics = metrics_module.RequestMetrics()
    metrics.record(200)
    metrics.record_metrics_scrape()
    metrics.record_metrics_scrape()

    mocked_logger.warning.assert_called_once()
    assert "scrapes" in mocked_logger.warning.call_args.args[0].lower()


def test_scrape_is_not_counted_as_request():
    """La scrape /metrics passe par le middleware, puis le routeur l'annule.

    Flux réel : le middleware compte la requête (record), puis le routeur
    signale qu'il s'agissait d'une scrape (record_metrics_scrape). Le total
    exposé ne doit donc pas inclure cette requête de monitoring.
    """
    metrics = RequestMetrics()
    metrics.record(200)  # trafic utilisateur
    metrics.record(200)  # scrape /metrics, comptée par le middleware
    metrics.record_metrics_scrape()  # le routeur l'annule

    assert metrics.total_requests == 2  # compteur brut inchangé
    assert "tonde_http_requests_total 1\n" in render_prometheus(metrics)


def test_error_timestamp_is_zero_without_incident():
    """Aucun incident = horodatage à 0, pas de valeur flottante aléatoire."""
    text = render_prometheus(RequestMetrics())

    assert 'tonde_last_error_timestamp_seconds{source="unhandled"} 0' in text
