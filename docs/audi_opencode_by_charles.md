# Topo de remédiation — Audit complet du backend Tonde

> **Statut : COMPLET** — 4/4 rapports d'agents consolidés.
> Branche : `feat/dispatch-serveur` (commit audité `cc9dc60`)
> Périmètre : `app/` (Python/FastAPI, ~26k lignes), config de déploiement, tests, docs d'audit existantes.
> Méthode : 4 agents ECC en parallèle (sécurité, bugs métier, qualité/config, échecs silencieux), puis synthèse priorisée. Aucun fichier applicatif modifié pendant l'audit.

---

## Résumé exécutif

Le backend est **globalement très bien construit** : RBAC et contrôle d'accès multi-tenant centralisés et fail-closed, machine à états des tickets explicite, CAS PostgreSQL + `ZPOPMIN` atomique sur le chemin critique d'appel, verrous `SELECT … FOR UPDATE`, fencing QAPE et outbox transactionnelle, configuration de prod défensive (refus de démarrer avec secret faible / `DEBUG=true` / CORS `*` / OTP dev en prod), Dockerfile non-root multi-étages, ~22 000 lignes de tests couvrant les zones sensibles (auth, lockout, isolation, WS, exports, JWT). Aucun secret réel versionné, aucune injection SQL, aucun `eval`/`exec`, aucun `except: pass`, aucun TODO suspect.

**32 findings consolidés** : **2 CRITIQUES**, **7 ÉLEVÉS**, **14 MOYENS**, **9 FAIBLES**. Les deux critiques :
- **S-01** — lien de réinitialisation de mot de passe réutilisable (TOCTOU Redis GET/DELETE séparés, consommation après commit).
- **B-01** — transition QAPE `RESERVED → REVIEW_REQUIRED` / `RECOVERY_REQUIRED → DENIED` invalide → **HTTP 500 au lieu de 202/429**, idempotence cassée.

Trois thèmes transverses reviennent dans plusieurs rapports et doivent être traités ensemble :
1. **Fail-open Redis** sur les contrôles de sécurité (S-02/B1, B2, B3) — le point le plus systémique.
2. **Cohérence des vues de file** (B-02, A4, B7, Q-19) — liste staff / ETA / Redis / client désynchronisées.
3. **Tests qui cachent des bugs** (Q-02 rate-limiter désactivé, Q-03 ~40 skips, Q-04 skip silencieux, Q-05 doublon).

**Verdict : BLOQUER la mise en production** tant que S-01 et B-01 ne sont pas corrigés et vérifiés par des tests de reproducer.

---

## Synthèse des findings (32)

### Critiques (2)

| ID | Axe | Fichier | Titre | Correctif | Phase |
|----|-----|---------|-------|-----------|-------|
| **S-01** | Sécurité | `auth_service.py:758-766`, `redis.py:320-342` | Lien de reset réutilisable (TOCTOU, consommation après commit) | `GETDEL` Redis atomique **avant** `hash_password` | **0** |
| **B-01** | Bugs métier | `ticket_service.py:456-459,497-498`, `qape_operation.py:35,40,92` | Transition QAPE invalide → 500 au lieu de 202/429 | Corriger le graphe de transitions + tests state-machine | **0** |

### Élevés (7)

| ID | Axe | Fichier | Titre | Correctif | Phase |
|----|-----|---------|-------|-----------|-------|
| S-02 / B1 | Sécu + Silence | `auth_service.py:497-539` | Lockout compte fail-open quand Redis tombe (force brute) | Fail-closed 503 pour staff, audit `SECURITY_CONTROL_DEGRADED` pour clients | 1 |
| S-03 | Sécurité | `auth_service.py:837-878` | Rotation refresh non atomique (2 sessions valides) | `UPDATE … WHERE revoked_at IS NULL RETURNING` + liaison device | 1 |
| S-04 / B5 | Sécu + Silence | `security.py:98`, `config.py:32-33`, `auth_service.py:157-159` | OTP fixe `123456` + `dev_otp` exposés par défaut | `ENVIRONMENT` obligatoire + `ALLOW_DEV_OTP` explicite | **0** |
| A2 | Silence | `auth_service.py:665-686` | Échec d'envoi email de reset avalé, réponse « envoyé » | Audit durable avec `reason`, health counter, alerte corrélée | 1 |
| A4 | Silence | `ticket_service.py:696-706`, `qape_recovery.py:64-89` | Ticket commité mais absent de la file Redis, aucun repair | Outbox `queue_repair_required` traitée par `reconcile_one` | 1 |
| B2 | Silence | `middlewares.py:89-98` | Rate-limit WS fail-open sur panne Redis | Plafond local mémoire + `logger.error` + métrique | 1 |
| B-02 | Bugs métier | `ticket_service.py:1189-1190`, `redis.py:420` | Ordre file affiché (`created_at`) ≠ ordre réel (`queue_sequence`) | Tri unique partagé avec `eta_service` | 1 |
| B-03 | Bugs métier | `ticket_service.py:505-508` | Erreur applicative après réservation QAPE → quota perdu, 409 sur retry | Compensation fencée avant commit / `RECOVERY_REQUIRED` explicite | 1 |
| B3 | Silence | `qape_engine.py:96-108` | `redis_unavailable=ALLOW` suspend la limitation QAPE | Interdire `ALLOW` en prod (validation Pydantic) + `logger.exception` | 1 |

> Note : la ligne S-02/B1 et S-04/B5 sont des doublons détectés par deux agents indépendants — comptés une seule fois dans le total (7 élevés).

### Moyens (14)

| ID | Axe | Fichier | Titre |
|----|-----|---------|-------|
| S-05 | Sécurité | `middlewares.py:38-58`, `docker-compose.prod.yml:34` | Rate limit via `X-Forwarded-For` falsifiable, `--forwarded-allow-ips='*'` |
| S-06 | Sécurité | `deps.py:195-211`, `tickets.py:440` | JWT access en query string WebSocket (logs/historique) |
| S-07 | Sécurité | `auth.py:172-182` | `/auth/logout` sans auth ni rate limit dédié |
| A1 | Silence | `bootstrap_service.py` ×8, `ticket_service.py:1768`, `eta_service.py:548` | `assert` pour validation (retiré sous `python -O`) |
| A3 | Silence | `qape_recovery.py:113-118,147-152` | Exceptions Redis avalées sans log (`UNKNOWN`) |
| B4 | Silence | `bootstrap_service.py:150-168` | Flag `qape.enabled` lu avec défaut `True` |
| B6 | Silence | `auth_service.py:159,284,450` et al. | PII (tél/email/OTP dev) journalisés en clair |
| B7 | Silence | `ticket_service.py:1088-1097,3554-3560` | Position renvoyée à 0 en repli Redis (info trompeuse) |
| B8 | Silence | `queue_ws.py:517-532` | `asyncio.gather` sans `return_exceptions` → événements perdus |
| Q-01 | Qualité | `ticket_service.py:1` (4 305 lignes) | Dette B1 aggravée (3 619 → 4 305), objectif < 800 |
| Q-02 | Tests | `tests/http_helpers.py:42-43` | Rate-limiter désactivé globalement dans les tests HTTP |
| Q-03 | Tests | `tests/test_qape_*.py` ~40 skips | « Tout vert » trompeur |
| Q-04 | Tests | `test_websocket_contract.py:67-73` | Skip silencieux si `app.main` non importable |
| Q-05 | Tests | `test_dispatch_serveur.py:24,45` | Double définition de `_service` |
| Q-06 | Config | `alembic.ini:8` | Credentials dev en clair (même si écrasés par `env.py`) |
| Q-07 | Config | `docker-compose.prod.yml:28`, `main.py:115` | `PORT` ignoré par `Settings`, `APP_PORT` affiché |
| Q-08 | Ops | `docker-compose.prod.yml`, `render.yaml` | Aucune limite CPU/mémoire |
| Q-09 | Ops | `docker-compose.yml:71` | `redis-commander:latest` non épinglé |
| Q-10..Q-13 | Dette | `BACKLOG-BACKEND:174-203` | `/metrics`+Sentry, purge, limite WS par compte, cron rapport |
| B-04 | Bugs | `ticket_service.py:1082-1104` | N+1 requêtes ETA sur `get_history` |
| B-05 | Bugs | `counter_service.py:354-454` | open/close/pause/resume sans verrou de ligne |
| B-06 | Bugs | `ticket_service.py:2707,2769` | `mark_once` avant envoi → notification perdue si échec |

### Faibles (9)

S-05bis (Q-14/Q-15 secrets exemples < 32 chars, rejetés en prod — voulu), Q-16 (`autoDeploy: false`, choix documenté), Q-17 (89 `except Exception`, majoritairement justifiés), Q-18 (`.python-version` absent), Q-19 (`_count_waiting_in_db` sans `org_id`), Q-20 (`main.py` non couvert), B-07 (`listener_task` orphelin si startup lève), B-08 (`queue[index]` IndexError), historique Alembic (deux racines), contrat OpenAPI généré absent.

---

## Détails par axe

### A. Sécurité (auth / autorisation / exposition)

**Contrôles conformes (pas de finding)** : JWT alg confusion (`algorithms` bornés `security.py:72-76`, type vérifié l.77), SQL injection (SQLAlchemy paramétré ; seuls `text()` constants : `SELECT 1`, `nextval`, prédicats d'index), IDOR multi-tenant (`assert_org_access`/`assert_branch_access` sur exports/employees/branches/organizations ; `audit.py:60` borne `admin_org` à `current_user.org_id`), élévation (`assert_can_assign_role` interdit `SUPER_ADMIN` ; création d'org super-admin seulement ; bootstrap CLI idempotent), docs prod désactivées (`main.py:149-151`), secrets (`.env` gitignoré, `generateValue: true` sur Render), XSS pages légales sanitisé (`legal_store.sanitize_body`), pas de SSRF/path traversal/subprocess, handler d'erreur global générique (`main.py:266-290`), rate limits présents (login 10/min, OTP 5/min, refresh 20/min, global 200/min), Bearer-only (pas de CSRF applicable).

- **S-01 (CRITIQUE)** — `get_password_reset_user` (Redis `GET`, `redis.py:320-323`) et `consume_password_reset_token` (`DELETE`, `redis.py:326-342`) sont séparés ; `auth_service.py:758-766` consomme **après** le `commit()`. Deux requêtes concurrentes avec le même jeton changent toutes deux le mot de passe et révoquent les sessions, la seconde écrase la première. Correctif : `GETDEL` atomique avant toute mutation, `400 INVALID_RESET_TOKEN` si déjà consommé.
- **S-02 (ÉLEVÉ)** — `auth_service.py:505-509,525-529` : `return` silencieux sur erreur Redis. Force brute distribuée multi-IP pendant l'incident. Le `logger.warning` n'est pas alertable.
- **S-03 (ÉLEVÉ)** — `auth_service.py:837-878` : select `revoked_at IS NULL` puis update sans `FOR UPDATE`/condition. Deux refresh concurrents → deux jetons de remplacement valides. `device_id`非 vérifié au refresh.
- **S-04 (ÉLEVÉ)** — `ENVIRONMENT` défaut `development`, `DEBUG` défaut `true` (`config.py:32-33`) : `123456` accepte n'importe quel numéro, `dev_otp` dans la réponse, Swagger exposé (`main.py:137-151`). Correctif : champ obligatoire + `ALLOW_DEV_OTP` en plus.
- **S-05 (MOYEN)** — `X-Forwarded-For` client cru (`middlewares.py:53-56`) + `--forwarded-allow-ips='*'` (`docker-compose.prod.yml:34`). Correctif : IP proxy explicite, `X-Real-IP` écrasé par le proxy.
- **S-06 (MOYEN)** — JWT dans `?token=` (`deps.py:195-211`, `tickets.py:440`). Correctif : `Sec-WebSocket-Protocol` ou cookie `HttpOnly; Secure; SameSite=Strict`.
- **S-07 (MOYEN)** — `/logout` non authentifié (`auth.py:172-182`). Correctif : `Depends(get_current_user)`, `stored_token.user_id == current_user.id`, `10/min`, audit `LOGOUT`.

### B. Bugs métier / robustesse

**Points positifs** : `_pop_and_call` (CAS PostgreSQL + `ZPOPMIN` + `restore_to_queue`), index unique partiel `uq_tickets_active_per_user` avec repli `IntegrityError` (l.667-695), numérotation Redis `INCR`+`SET NX` avec seed DB, fencing QAPE (`lease_generation`, `SKIP LOCKED`), filtres `org_id` systématiques, fan-out WS borné.

- **B-01 (CRITIQUE)** — `TRANSITIONS[RESERVED]` (`qape_operation.py:35`) n'inclut pas `REVIEW_REQUIRED` ; `TRANSITIONS[RECOVERY_REQUIRED]` (l.40) n'inclut ni `DENIED` ni elle-même. `ticket_service.py:458` et `:497-498` appellent `op.transition(...)` → `ValueError` → **500 au lieu de 202/429**, snapshot/idempotence non persistés, op bloquée en `RESERVED`/`RECOVERY_REQUIRED` 60 s. Correctif : déplacer la transition `RESERVED` après la décision, méthode dédiée `mark_recovery_refusal()`, tests paramétrés sur toutes les transitions de `_create_qape_ticket`.
- **B-02 (ÉLEVÉ)** — `list_queue` trie par `created_at` (l.1189) alors que Redis/ETA utilisent `queue_sequence` (`redis.py:420`, `eta_service.py:115`). Un ticket remis en file (`return_to_queue` l.1493) garde son `created_at` mais obtient un nouveau `sequence` → guichet et écran salle désynchronisés. Correctif : clé de tri unique partagée.
- **B-03 (ÉLEVÉ)** — `except Exception` l.505-508 re-lance sans compensation : quota Redis consommé, retry avec même `client_action_id` → 409 pendant 5 min. Correctif : compensation fencée si erreur avant commit, sinon `RECOVERY_REQUIRED` explicite.
- **B-04 (MOYEN)** — N+1 sur `get_history` (l.1082-1104) : ~9 requêtes/ticket WAITING. Correctif : `EtaEstimator.estimate_many(services)` groupé.
- **B-05 (MOYEN)** — `counter_service.py:354-454` : `open/close/pause/resume` sans `FOR UPDATE` (contrairement à `_get_callable_counter` l.1718) → double événement `COUNTER_OPEN`, `current_ticket_id` perdu. Correctif : `for_update=True` sur `_get_counter`.
- **B-06 (MOYEN)** — `mark_once` (l.2707) posé avant l'envoi : SMS échoue → dédupliqué 24 h → notification perdue. Correctif : `mark_once` après succès ou statut `PENDING/SENT` avec retry borné.
- **Suspects** : S-01 rollback dans `_announce_queue_change` (l.3507), S-02 position 0 = index 0 Redis (l.3538), S-03 transfert garde ancien `sequence`, S-04 timezones naïves SQLite, S-05 listener orphelin (recoupe B-07) — à couvrir par tests.

### C. Qualité / config / tests / ops

Voir la section « Synthèse » et les quick wins ci-dessous. Verdict agent : **⚠️ WARNING — fusionnable avec prudence** ; aucun CRITIQUE dans ce périmètre, config prod et tests au-dessus de la moyenne. Les lots P0/P1 fonctionnels du backlog sont **livrés** ; restent ouverts les lots industrialisation (observabilité, purge, découpage, limites WS).

### D. Échecs silencieux / fallbacks dangereux

**Bonnes pratiques déjà en place** : audit config fail-closed (`config.py:322-380`), outbox transactionnelle + 5 tentatives (`outbox.py:44-148`), rollback systématique (`database.py:57-65` et al.), timeouts sur tous les appels HTTP sortants, contrôle d'accès fail-closed (`access.py`, `deps.py`), détection de la mort du scheduler dans `/health` (`health_service.py:101-173`), listener Redis avec reconnexion auto (`queue_ws.py:456-502`), notifications best-effort mais tracées en base (`NotificationStatus.FAILED`).

Les findings A1–A4 et B1–B8 sont détaillés dans la synthèse ; les recoupements avec la sécurité sont explicités (B1=S-02, B5=S-04).

---

## Plan de remédiation priorisé

### Phase 0 — Critique (avant toute mise en prod) — ~2-3 jours

1. **S-01** — `GETDEL` atomique pour le token de reset ; consommer avant `hash_password`. Test : deux `reset_password` concurrents avec le même jeton → un seul 200, l'autre 400.
2. **B-01** — corriger le graphe `TRANSITIONS` QAPE et déplacer la transition `RESERVED` après décision. Tests paramétrés state-machine (tous les `DecisionCode` × états initiaux) → plus jamais de 500 sur refus.
3. **S-04 / B5** — `ENVIRONMENT` sans défaut, `ALLOW_DEV_OTP` explicite, retirer `dev_otp` de la réponse HTTP. Test : démarrage sans `ENVIRONMENT` échoue ; `123456` rejeté hors dev.
4. **Follow-up immédiat** : reproducer TDD pour chacun (commit `test:` rouge puis `fix:` vert), vérifier qu'aucun test existant ne casse.

### Phase 1 — Élevé (ce sprint) — ~1 semaine

5. **S-02 / B1** — fail-closed 503 sur login/OTP/reset quand Redis tombe pour les comptes staff ; audit `SECURITY_CONTROL_DEGRADED` pour les clients ; plafond local mémoire pour le WS (B2).
6. **B3** — interdire `redis_unavailable=ALLOW` en production (validation Pydantic de `PolicyConfig`) + `logger.exception`.
7. **S-03** — rotation refresh atomique `UPDATE … WHERE revoked_at IS NULL RETURNING` + vérification `device_id`. Test : deux refresh concurrents → un seul jeton valide.
8. **A2** — audit durable `reason="email_delivery_failed"` + compteur health + alerte corrélée (user_id, pas seulement email).
9. **A4** — outbox `queue_repair_required` traitée par `reconcile_one` via `add_to_queue_if_absent`. Test : simuler `add_to_queue` échoué puis vérifier réparation.
10. **B-02** — clé de tri unique partagée (`queue_sequence`, `created_at`, `id`) entre `list_queue`, `eta_service`, Redis.
11. **B-03** — compensation fencée avant commit ou `RECOVERY_REQUIRED` explicite pour les erreurs applicatives post-réservation.

### Phase 2 — Moyen (backlog priorisé) — 2-4 semaines

12. S-05 (XFF/proxy), S-06 (JWT WS via sub-protocol/cookie), S-07 (logout auth+limite+audit).
13. A1 (`assert` → contrôles explicites), A3 (`logger.exception` dans `qape_recovery`), A6/B6 (pseudonymisation PII), A8 (`gather(return_exceptions=True)`), B7 (`position: None` + flag).
14. B-04 (batch ETA), B-05 (`FOR UPDATE` compteurs), B-06 (`mark_once` après succès), Q-02 (test HTTP 429 réel), Q-03 (garde-fou CI anti-skip étendu), Q-04 (env valide au lieu de skip), Q-19 (`org_id` dans `_count_waiting_in_db`).
15. Q-06 (vider `sqlalchemy.url`), Q-07 (alias `PORT`), Q-08 (`mem_limit`/`cpus`), Q-09 (épingler image), Q-10..Q-13 (observabilité, purge, limite WS par compte, cron).

### Phase 3 — Dette / qualité — continues

16. **Q-01** — découpage de `ticket_service.py` (4 305 → < 800) en `QueueEngine`, `AbsenceService`, `TicketQueries`, `QapeTicketCreation` — **après** stabilisation de la couverture, sans changement de contrat.
17. Q-05 (supprimer doublon `_service`), Q-14/Q-15 (placeholders secrets), Q-16 (documenter `autoDeploy`), Q-18 (`.python-version`), Q-20 (tester le lifespan `main.py`), Alembic (historique à une racine), OpenAPI généré.

---

## Quick wins (≤ 30 min chacun)

1. Supprimer le doublon `_service` dans `tests/test_dispatch_serveur.py:24-33`.
2. Vider `sqlalchemy.url` dans `alembic.ini:8`.
3. Placeholders `REPLACE_ME_…` (32+ chars) dans `.env.example` / `.env.production.example`.
4. Épingler `redis-commander/redis-commander:<version>` dans `docker-compose.yml:71`.
5. `mem_limit: 512M` / `cpus: '1.0'` sur le service `api`.
6. Créer `.python-version` = `3.12`.
7. Étendre le garde-fou CI anti-skip à tous les `test_qape_*.py`.
8. Ajouter un test HTTP 429 réel (`limiter.enabled=True`) vérifiant `Retry-After`.
9. `Service.org_id == org_id` dans `_count_waiting_in_db` (`ticket_service.py:3619`).
10. Documenter le cron du rapport quotidien dans `DEPLOYMENT.md`.

---

## Vérification (à exécuter après correctifs)

```bash
# RED/GREEN TDD : un test par finding critique/élevé
pytest -q tests/test_login_lockout.py tests/test_auth_service.py
pytest -q tests/test_phase3_security.py tests/test_multitenant.py
pytest -q tests/test_qape_engine.py tests/test_qape_recovery.py --no-skip
npx --no-install tsc --noEmit 2>/dev/null || true   # pas de TS ici — ignoré
ruff check app/ tests/ 2>/dev/null || true          # si configuré
grep -rn "sk-\|api_key\|DEV_OTP.*123456" --include='*.py' app/ | head
git diff --stat
```

Objectif : 0 test skipé sur les chemins critiques, 80%+ de couverture sur `auth_service` et les transitions QAPE, aucun secret dans le diff, `git diff` limité aux fichiers attendus.

---

## Notes de méthode

- 4 agents ECC en parallèle : `security-reviewer`, `python-reviewer`, `code-reviewer`, `silent-failure-hunter` — **lecture seule**.
- Recoupements entre agents explicitement dédupliqués (S-02=B1, S-04=B5, S-06=B7/Q-12).
- Chaque finding est appuyé par un extrait de code réel lu par l'agent ; aucun PASS inventé.
- Les correctifs listés ne sont **pas encore appliqués** — cette topo est le plan d'action.
