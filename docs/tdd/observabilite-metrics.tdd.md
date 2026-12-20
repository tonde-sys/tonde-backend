# Preuve TDD — Observabilité : `GET /metrics` + remontée d'erreurs

Branche : `feat/observabilite-metrics` (depuis `origin/main` à jour, commit de base `58034f1` incluant PR #17 et #18).
Source : `docs/CHARLE-TACHES.md` §8 (pas de `*.plan.md` fourni ; les user journeys sont dérivées du document).
Deux agents ECC en amont : `code-explorer` (inventaire des compteurs) et `architect` (plan d'implémentation).

## User journeys

1. En tant qu'exploitant, je veux **voir les chiffres du backend** (requêtes, erreurs, uptime) via une URL, sans ouvrir la base ni fouiller les logs.
2. En tant qu'outil de monitoring (Prometheus), je veux lire un **texte au format standard**, pas du JSON.
3. En tant qu'exploitant, je veux que ces chiffres **ne soient pas publics** : un token dédié, pas un JWT utilisateur.
4. En tant qu'équipe, je veux voir **les incidents séparément du trafic** : un 500 et un 429 n'ont pas la même gravité.

## Décisions (questions laissées en PR, règle 8)

- Route à la **racine `/metrics`** (convention Prometheus, alignée sur `/health*`), `include_in_schema=False` (ne pas annoncer la surface d'attaque).
- Protection par **token dédié `Authorization: Bearer`** (format natif Prometheus), comparé en `hmac.compare_digest` ; `METRICS_TOKEN` obligatoire en production (fail-closed).
- **Aucune dépendance ajoutée** (règle 5) : formatage Prometheus manuel dans `app/core/metrics.py`.
- 404 **métier** non compté comme incident ; seul un 404 de route inexistante l'est.
- La scrape est **exclue** du total des requêtes via `record_metrics_scrape()` (le monitoring ne s'auto-observe pas).
- ~~`@limiter.exempt`~~ **retiré après revue de sécurité (M-04)** : exempter la route supprimait le seul rate-limit et permettait un brute-force non borné du token (aggravé par S-05/XFF falsifiable). Le plafond global s'applique donc ; l'auto-observation reste corrigée par `record_metrics_scrape()` (soustraction côté rendu).
- Garde-fou `METRICS_TOKEN` étendu à **staging** (M-01) avec exigence de 32 caractères et liste de placeholders interdits (M-02).
- Parser `Authorization: Bearer` robuste : schéma insensible à la casse (RFC 7235) et comparaison en octets pour répondre 401, jamais 500, sur un token non-ASCII.

## Mapping des lots TDD

| Lot | Test | RED | GREEN | Commit |
|-----|------|-----|-------|--------|
| Rendu Prometheus pur | `tests/test_metrics_prometheus.py` | `ImportError: cannot import name 'render_prometheus'` | 6 passés | `507f676` → `9b48a3c` |
| Route + token | `tests/test_http_metrics_api.py` | config prod n'échoue pas ; `/metrics` 404 | 4 passés | `b554656` → `6ab20c4` |
| Remontée d'erreurs | `tests/test_metrics_error_reporting.py` | `record_error` appelé 0 fois | 4 passés | `a369dfe` → `d2728c1` |
| Doc + config existante | `tests/test_security_gateways_realtime.py` | 1 régression (config prod sans token) | 107 passés | `685070a` |

## Garanties

| # | Garantie | Test | Type | Résultat |
|---|----------|------|------|----------|
| 1 | Toutes les familles Prometheus existent même à zéro ( HELP/TYPE ) | `test_render_prometheus_empty_metrics` | Unité | PASS |
| 2 | Trafic et incidents dans les bonnes séries | `test_render_prometheus_after_traffic` | Unité | PASS |
| 3 | Deux rendus sans événement sont identiques | `test_render_prometheus_stable_between_calls` | Unité | PASS |
| 4 | Le rendu ne modifie pas les compteurs | `test_render_does_not_mutate_counters` | Unité | PASS |
| 5 | La scrape n'entre pas dans le total HTTP | `test_scrape_is_not_counted_as_request` | Unité | PASS |
| 6 | Aucun incident = timestamp à 0 | `test_error_timestamp_is_zero_without_incident` | Unité | PASS |
| 7 | `/metrics` sans token → 401 `METRICS_UNAUTHORIZED` | `test_metrics_requires_token` | HTTP | PASS |
| 8 | Mauvais token → 401 | `test_metrics_rejects_wrong_token` | HTTP | PASS |
| 9 | Bon token → texte Prometheus, `no-store` | `test_metrics_returns_prometheus_text` | HTTP | PASS |
| 10 | Prod sans `METRICS_TOKEN` → `ValidationError` au démarrage | `test_production_requires_metrics_token` | Config | PASS |
| 11 | Handler 500 : **un seul** `record_error("unhandled")`, jamais `record()` | `test_unhandled_handler_records_exactly_one_error` | Unité | PASS |
| 12 | Handler 429 : idem pour `rate_limit` | `test_rate_limit_handler_records_exactly_one_error` | Unité | PASS |
| 13 | 404 métier : aucun incident compté | `test_not_found_handler_skips_business_404` | Unité | PASS |
| 14 | 404 de route : un seul `record_error("not_found")` | `test_not_found_handler_records_unknown_route` | Unité | PASS |

## Commandes réellement exécutées

```bash
.venv/bin/python -m pytest tests/test_metrics_prometheus.py -q --tb=line      # RED : ImportError render_prometheus
.venv/bin/python -m pytest tests/test_metrics_prometheus.py -q --tb=short    # GREEN : 6 passed
.venv/bin/python -m pytest tests/test_http_metrics_api.py -q --tb=short      # RED : config sans garde-fou
.venv/bin/python -m pytest tests/test_http_metrics_api.py tests/test_metrics_prometheus.py -q  # GREEN : 10 passed
.venv/bin/python -m pytest tests/test_metrics_error_reporting.py -q --tb=line # RED : record_error 0 fois
.venv/bin/python -m pytest tests/test_metrics_error_reporting.py tests/test_metrics_prometheus.py tests/test_http_metrics_api.py -q  # GREEN : 14 passed
.venv/bin/python -m pytest -q --tb=short                                      # 758 passed, 263 skipped, 0 failed (180 s)
```

## Couverture et limites

- +19 tests par rapport à la branche de base (744 → 763 collectés ; 769 passés après les correctifs ECC finaux), aucun nouveau skip.✓ Vérifié en rejouant la suite au commit de base `58034f1` dans un worktree détaché.
- Deuxième passe ECC (agent vérificateur) : M-03 (`Cache-Control: no-store` étendu aux 401) et Finding 2 (nouvelle série `tonde_metrics_scrape_mismatch_total` au lieu d'un `max(0, …)` silencieux) appliqués en `2077540` (RED) → `5ef40b2` (GREEN).
- Troisième passe (contrôle final) : Finding 4 documenté et testé — un 401 vers `/metrics` est compté comme trafic `4xx`, pas comme une scrape (`record_metrics_scrape()` n'est appelé que sur la réponse 200). Finding 2 bis : la désynchronisation émet aussi un `logger.warning`, pas seulement une métrique. `c0b1d81` (RED) → commit GREEN suivant.
- Les 3 tests HTTP utilisent un client ASGI minimal plutôt que la fixture `api` (qui exige une vraie Redis sur le port 6380, absente du poste de dev). La CI avec Redis exécute la pile complète.
- `RequestMetrics` reste en mémoire par instance, non verrouillé : chaque worker uvicorn a ses propres compteurs ; l'agrégation se fait côté Prometheus (comme le documente déjà `app/core/metrics.py`). Aucun état Redis partagé ajouté.
- « Remontée d'erreurs » = compteurs + timestamp exposés dans `/metrics` ; pas de webhook/Sentry (nouvelle dépendance réseau → règle 5, question posée en PR).

## Fichiers

- Créés : `app/routers/metrics.py`, `tests/test_metrics_prometheus.py`, `tests/test_http_metrics_api.py`, `tests/test_metrics_error_reporting.py`, `docs/tdd/observabilite-metrics.tdd.md`.
- Modifiés : `app/core/metrics.py`, `app/core/config.py`, `app/main.py`, `.env.example`, `.env.production.example`, `tests/test_security_gateways_realtime.py`.
- Moteur de file intact (règle 6).
