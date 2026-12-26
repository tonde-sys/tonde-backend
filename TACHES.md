# Tâches backend — état au 21 décembre 2026

**Ce fichier est l'unique source de vérité pour l'état des tâches de ce dépôt.**
Il rassemble les actions issues de l'analyse de l'écosystème TONDE (21/12/2026).
Chaque tâche est autonome : un développeur peut la prendre sans relire l'analyse.

## Mode d'emploi

1. Choisir une tâche au statut `⬜ À faire` (les `P0` d'abord).
2. Créer une branche depuis `main` (`feat/...`, `fix/...`, `perf/...`, `docs/...`) et ouvrir une PR.
3. Dès l'ouverture de la PR : mettre à jour la ligne dans le tableau ci-dessous
   (`🔵 En cours`, n° de PR, responsable, date). Après fusion : `✅ Terminé`.
4. Renseigner les critères d'acceptation avant de demander la revue.
5. Respecter `docs/CHARLE-TACHES.md` §3 (une PR par lot, pas de nouvelle dépendance
   sans justification, `pytest` vert, commentaires en français qui expliquent le pourquoi).
6. Si une consigne paraît ambiguë, écrire la question dans la PR plutôt que de deviner.

## Légende

- ⬜ À faire — pas encore prise en charge
- 🔵 En cours — branche ouverte, PR en revue
- ✅ Terminé — PR fusionnée sur `main`
- 🛑 Bloqué — dépendance externe (note obligatoire)

## Vue d'ensemble

| ID | Tâche | Priorité | Statut | PR | Responsable | Date | Notes |
|----|-------|----------|--------|----|-------------|------|-------|
| B-01 | Prouver l'absence de verrou sur GET ticket en PostgreSQL | P0 | ⬜ À faire | — | — | — | — |
| B-02 | Ticket WebSocket éphémère à la place du JWT en query string | P0 | ⬜ À faire | — | — | — | — |
| B-03 | Rate limiting WebSocket par utilisateur/guichet, plus par IP | P1 | ⬜ À faire | — | — | — | — |
| B-04 | Découper `TicketService` par domaine | P1 | 🔵 En cours | #28 | — | 24/12/2026 | Lots 1 à 11 livrés (découpage fait), `ticket_service.py` gardé en façade |
| B-05 | Remontée d'erreurs externe (Sentry ou équivalent) | P1 | ⬜ À faire | — | — | — | `/metrics` déjà livré |
| B-06 | Disponibilité mensuelle des créneaux + champ `published` | P1 | ⬜ À faire | — | — | — | Bloque M-06 |
| B-07 | Endpoint de rappel de ticket pour le guichet | P1 | ⬜ À faire | — | — | — | Bloque D-04 |
| B-08 | Contrat OpenAPI versionné et génération des types clients | P1 | ⬜ À faire | — | — | — | Bloque D-06, M-13, W-06 |
| B-09 | Ne plus bloquer le démarrage sur Redis | P2 | ⬜ À faire | — | — | — | — |
| B-10 | Assainir l'historique Alembic sans réécrire le passé | P2 | ⬜ À faire | — | — | — | — |
| B-11 | Réaligner le README backend sur l'état réel | P2 | ⬜ À faire | — | — | — | — |
| B-12 | Figer la sémantique priorités et statut `TRANSFERRED` | P2 | ⬜ À faire | — | — | — | Lié D-06 |
| B-13 | Verrou de réservation : empêcher la double prise du dernier créneau | P0 | ⬜ À faire | — | — | — | Scénario 1 |
| B-14 | Règle de passage RDV / sans RDV | P0 | ⬜ À faire | — | — | — | Scénario 9 |
| B-15 | Fermeture exceptionnelle d'un établissement | P1 | ⬜ À faire | — | — | — | Scénario 6 |
| B-16 | No-show automatique des rendez-vous | P1 | ⬜ À faire | — | — | — | Scénario 7 |

### Déjà fait (hors liste, ne pas recréer)

- `/metrics` Prometheus + token `METRICS_TOKEN` : PR #19 (`app/routers/metrics.py`, `app/core/metrics.py`, `docs/tdd/observabilite-metrics.tdd.md`).
- Lecture sans écriture (lot 4) : `GET /tickets/{id}` ne persiste plus rien, la persistance ETA est faite par le scheduler (`docs/tdd/lot4-lecture-sans-ecriture.tdd.md`, `app/services/ticket_service.py` `_build_response`).
- Dispatch serveur du service à appeler (D1) et table `counter_services` (migration 027).
- Garde-fous de production dans `app/core/config.py` (JWT, CORS, DEBUG, `CREATE_TABLES_ON_STARTUP`, `METRICS_TOKEN`).
- Backlog du 26/11 partiellement livré : avant de prendre une tâche, vérifier `docs/BACKLOG-BACKEND-2026-11-26.md` et `docs/CHARLE-TACHES.md` pour ne pas refaire un lot déjà fusionné.

---

## Détail des tâches

### B-01 — Prouver l'absence de verrou sur GET ticket en PostgreSQL · P0

**Problème.** Le TDD du lot 4 a validé « pas d'écriture sur `GET /tickets/{id}` » sur SQLite en
mémoire uniquement, car `PG_TEST_URL` n'était pas disponible (`docs/tdd/lot4-lecture-sans-ecriture.tdd.md`,
section « Limites de vérification »). Le `SELECT … FOR UPDATE` subsiste dans `_persist_forecasts`
(`app/services/eta_service.py`), appelé par le scheduler d'un côté et par les chemins d'écriture
de l'autre. Tant qu'un test PostgreSQL ne le prouve pas, la garantie principale du lot 4 n'est
pas démontrée sur la base réellement utilisée.

**À faire.**
- Ajouter un test d'intégration PostgreSQL (marqué comme les autres tests PG, skip si `PG_TEST_URL` absent)
  qui vérifie qu'aucun verrou de ligne n'est posé et qu'aucun `INSERT`/`UPDATE` n'est émis lors de
  lectures répétées de `GET /tickets/{id}` sur un ticket `WAITING`, avec un scheduler actif.
- Vérifier que `_persist_forecasts` n'est plus accessible depuis un handler de lecture.
- Mettre à jour `docs/tdd/lot4-lecture-sans-ecriture.tdd.md` avec la preuve PG.

**Critères d'acceptation.**
- Le test passe sur PostgreSQL 15 avec `PG_TEST_URL` défini et est ignoré proprement sans lui.
- La suite existante reste verte.
- Aucun changement de contrat HTTP.

**Fichiers.** `tests/test_lot4_lecture_sans_ecriture.py`, `app/services/eta_service.py`, `app/services/ticket_service.py`, doc TDD.

**Vérification.** `PG_TEST_URL=... pytest tests/test_lot4_lecture_sans_ecriture.py -q`

---

### B-02 — Ticket WebSocket éphémère à la place du JWT en query string · P0

**Problème.** Les connexions WebSocket transportent encore le JWT dans l'URL (`?token=`).
Les journaux des proxys, des serveurs HTTP et l'historique navigateur conservent les URL :
un jeton d'accès fuit facilement. Le backlog prévoit un ticket WS éphémère.

**À faire.**
- Ajouter une route authentifiée `POST /api/v1/.../ws-ticket` (ou équivalent) qui émet un
  jeton aléatoire, à usage unique, lié à l'utilisateur, au type de connexion (ticket, guichet,
  écran, dashboard) et à l'`org_id`, valable quelques secondes, stocké dans Redis avec TTL.
- Modifier `app/websocket/queue_ws.py` (et les dépendances d'authentification WS) pour accepter
  ce ticket à la place du JWT. Refuser un ticket expiré, réutilisé ou d'un autre périmètre.
- Coordonner la livraison avec les clients : desktop (D-06 / `WebSocketManager`), mobile,
  web (`/tv`). Prévoir une période de compatibilité ou une bascule simultanée, à décider dans la PR.
- Mettre à jour les tests WS et la documentation (`README`, `docs/tdd`).

**Critères d'acceptation.**
- Plus aucun JWT n'apparaît dans une URL WebSocket des clients mis à jour.
- Un ticket WS réutilisé ou expiré est refusé (`4401`/`4403`).
- Les tests temps réel existants passent après adaptation du helper de connexion.

**Fichiers.** `app/websocket/queue_ws.py`, `app/routers/` (route WS ticket), `app/core/redis.py`, tests WS, clients concernés.

---

### B-03 — Rate limiting WebSocket par utilisateur/guichet, plus par IP · P1

**Problème.** La limite de connexions WS est comptée par IP. Toute une agence derrière un NAT
partage la même IP : soit la limite est trop haute (inefficace), soit elle bloque une salle
entière. À coupler avec B-02 (identité portée par le ticket WS).

**À faire.**
- Limiter par utilisateur authentifié (et par guichet pour les postes), avec un plafond global par IP
  seulement comme garde-fou de dernier recours.
- Prévoir le cas de l'écran public (`/branches/{id}/display/ws`) qui n'a pas d'utilisateur : limite
  par `branch_id` + IP.
- Journaliser les rejets et exposer un compteur (format Prometheus de `app/core/metrics.py` si utile).

**Critères d'acceptation.**
- Un test vérifie que N connexions depuis une même IP avec des utilisateurs différents ne sont pas bloquées.
- Un test vérifie qu'un même utilisateur au-delà du plafond est refusé.
- Le comportement en cas de Redis indisponible reste un repli explicite, pas un crash.

**Fichiers.** `app/websocket/queue_ws.py`, `app/core/` (limiter), tests temps réel.

---

### B-04 — Découper `TicketService` par domaine · P1 · 🔵 En cours

**Problème.** `app/services/ticket_service.py` faisait ~4 300 lignes au départ. C'est le point
unique de complexité du backend : toute évolution touche le même fichier, la revue est difficile
et le risque de régression élevé.

**Règle absolue.** `app/services/ticket_service.py` n'est JAMAIS supprimé. Il devient une façade
qui réexporte les noms publics des modules (`from app.services.tickets.X import Y`). Les routers,
le scheduler et les tests continuent d'importer `app.services.ticket_service`. Un module extrait
ne se branche qu'après vérification : tests verts, imports publics identiques.

**Déjà livré.**
- Lot 1 — `app/services/tickets/time_rules.py` : `BURUNDI_TZ`, `WEEKDAYS`, `as_utc`, `iso_utc`,
  `to_epoch_ms`, `is_within_window`, `is_branch_open_now`. Réexportés par `ticket_service.py`.
  Vérifié : `pytest tests/test_branch_hours.py tests/test_mobile_ux_contract.py` → 16 passés,
  5 ignorés ; `pytest tests/test_ticket_service.py tests/test_queue_listing.py
  tests/test_queue_engine_features.py tests/test_phase0_corrections.py
  tests/test_phase7_absence_recovery.py` → 74 passés, 40 ignorés.
- Lot 2 — `app/services/tickets/presentation.py` : `presentation_deadline`, `queue_entry`,
  `to_response`. Les méthodes statiques de `TicketService` délèguent. Vérifié : suite complète
  `pytest -q` → 989 passés, 43 ignorés.
- Lot 3 — `app/services/tickets/statuses.py` (`ACTIVE_STATUSES`) et
  `app/services/tickets/lookups.py` (`TicketLookupsMixin` : `_get_agency_for_creation`,
  `_get_agency`, `_get_service`, `_get_service_row`, `_get_ticket_by_id`,
  `_get_ticket_for_owner`, `_get_ticket_for_staff`, `_find_ticket`, `_find_by_client_action`,
  `_get_active_ticket`). `TicketService` hérite du mixin. Vérifié : suite complète `pytest -q` →
  989 passés, 43 ignorés.
- Lot 4 — `app/services/tickets/access.py` (`ANY_COUNTER_ROLES` et `TicketAccessMixin` :
  `_get_callable_counter`, `_verify_agent_assignment`, `_assert_counter_free`,
  `_assert_staff_can_handle`, `_assert_staff_in_branch`). `TicketService` hérite du mixin.
  Vérifié : suite complète `pytest -q` → 989 passés, 43 ignorés.
- Lot 5 — `app/services/tickets/responses.py` (`TicketResponsesMixin` : `_build_response`,
  `_fill_eta_metadata`, `_fill_context_names`, `_fill_context_names_bulk`, `_fill_client_identity`).
  `TicketService` hérite du mixin. Les appels Redis de `_build_response` passent par la façade
  pour rester compatibles avec les tests qui patchent `app.services.ticket_service.<redis>`.
  Vérifié : suite complète `pytest -q` → 989 passés, 43 ignorés.

- Lot 6 — `app/services/tickets/reading.py` (`TicketReadingMixin` : `get_ticket`,
  `get_active_ticket`, `get_history`, `get_ws_snapshot`, `list_queue`, `list_held_tickets`,
  `HELD_TICKETS_MAX_AGE`). `TicketService` hérite du mixin. `get_history` lit Redis via la façade
  pour rester compatible avec les tests qui patchent `app.services.ticket_service.<redis>`.
  Vérifié : `pytest tests/test_ticket_service.py tests/test_queue_listing.py
  tests/test_ticket_visibility.py tests/test_queue_degradation.py
  tests/test_lot4_lecture_sans_ecriture.py` → 68 passés ; suite complète → 988 passés,
  43 ignorés, 1 échec non lié (`test_qape_rate_limiter.py`, test de timing) qui repasse vert
  seul.

Taille de `ticket_service.py` après le lot 6 : ~3 236 lignes (4 318 au départ).

- Lot 7 — `app/services/tickets/creation.py` (`TicketCreationMixin` : `create_ticket`,
  `_create_ticket`, `_create_qape_ticket`, `_replay_qape_committed`, `issue_paper_ticket`,
  `claim_paper_ticket`, `_enforce_daily_limit`). `TicketService` hérite du mixin. Les appels
  Redis, QAPE et services (`add_to_queue`, `get_queue_size`,
  `acquire_ticket_creation_lock`, `release_ticket_creation_lock`, `OutboxService`,
  `AuditService`, `QapeDecisionEngine`) passent par la façade pour rester compatibles avec
  les tests qui patchent `app.services.ticket_service.<nom>`. Vérifié : `pytest` sur 13
  fichiers du domaine → 105 passés, 33 ignorés ; suite complète → 989 passés, 43 ignorés,
  366 warnings.

Taille de `ticket_service.py` après le lot 7 : ~2 530 lignes (4 318 au départ).

- Lot 8 — `app/services/tickets/calling.py` (`TicketCallingMixin` : `call_next`, `_pop_and_call`,
  `recall`, `start_serving`, `complete_ticket`, `mark_absent`, `mark_incomplete`,
  `auto_mark_absent`, `send_absent_warning`, `_grace_deadline`, ainsi que leurs helpers
  `_schedule_absent_deadlines` et `_set_absent`, et la constante `MAX_STALE_QUEUE_ENTRIES`).
  `TicketService` hérite du mixin ; la façade réexporte `MAX_STALE_QUEUE_ENTRIES`. Les appels
  Redis et `publish_event` passent par la façade pour rester compatibles avec les tests qui
  patchent `app.services.ticket_service.<nom>`. Vérifié : `pytest` sur 6 fichiers du domaine →
  121 passés ; suite complète → 989 passés, 43 ignorés, 366 warnings.

Taille de `ticket_service.py` après le lot 8 : 1 792 lignes (4 318 au départ).

- Lot 9 — `app/services/tickets/lifecycle.py` (`TicketLifecycleMixin` : `cancel_ticket`,
  `return_to_queue`, `_recovery_deadline`, `requeue_after_counter_close`, `transfer_ticket`,
  `decide_priority`, `requeue_ticket`, `close_ticket`, `_transition`, `_leave_queue`,
  `_release_counter`, et la constante `STATUS_TO_LOG_ACTION` réexportée par la façade).
  `TicketService` hérite du mixin. Les appels Redis et `publish_event` passent par la façade
  pour rester compatibles avec les tests qui patchent `app.services.ticket_service.<nom>`.
  Vérifié : `pytest` sur 9 fichiers du domaine → 168 passés ; suite complète → 989 passés,
  43 ignorés, 366 warnings.

Taille de `ticket_service.py` après le lot 9 : 1 108 lignes (4 318 au départ).

- Lot 10 — `app/services/tickets/maintenance.py` (`TicketMaintenanceMixin` :
  `expire_stale_tickets`, `_expire_waiting_of_closed_branches`, `_notify_expired`,
  `alert_long_waits`, `alert_eta_milestones`, `rebuild_queue`, `repair_open_branches`,
  `rebuild_deadlines`). `TicketService` hérite du mixin. Les appels Redis
  (`publish_event`, `mark_once`, `add_to_queue_if_absent`, `set_deadline`) passent par la
  façade pour rester compatibles avec les tests qui patchent
  `app.services.ticket_service.<nom>`. Vérifié : `pytest` sur 10 fichiers du domaine →
  165 passés ; suite complète → 989 passés, 43 ignorés, 366 warnings.

Taille de `ticket_service.py` après le lot 10 : 757 lignes (4 318 au départ).

- Lot 11 — `app/services/tickets/estimation.py` (`TicketEstimationMixin` :
  `estimate_service_queues`, `estimate_ticket_wait_minutes`, `_avg_service_seconds`,
  `avg_service_seconds_batch`, `_count_waiting_in_db`). `TicketService` hérite du mixin.
  Vérifié : `pytest` sur 9 fichiers du domaine → 123 passés ; suite complète → 989 passés,
  43 ignorés, 366 warnings.

Taille de `ticket_service.py` après le lot 11 : 643 lignes (4 318 au départ).

**Découpage terminé.** Les méthodes restantes dans `ticket_service.py` sont les helpers
transverses (atomiques) de la façade : `_publish_queue_snapshot`, `_queue_front_key`,
`_mark_queue_front_known`, `_notify_queue_front`, `_publish_counter_activity`, `_log_action`,
`_announce_queue_change`, `_to_response`, `presentation_deadline`, `_current_called_number`,
`current_called_numbers`, `_next_queue_sequence`, `_get_next_sequence`, `_queue_entry`,
`_eligible_service_ids`, `_resolve_dispatch_service`, ainsi que les constantes
`QUEUE_FRONT_SIZE`, `QUEUE_FRONT_TTL_SECONDS`, `ETA_MILESTONES_MINUTES` et
`STATUS_TO_LOG_ACTION` (réexportée). Le fichier reste le point d'entrée public.

**Modules livrés.** `time_rules.py`, `presentation.py`, `statuses.py`, `lookups.py`,
`access.py`, `responses.py`, `reading.py`, `creation.py`, `calling.py`, `lifecycle.py`,
`maintenance.py`, `estimation.py`.

**Méthode pour chaque lot.**
- Copier le code tel quel dans le nouveau module (pas de réécriture, pas de renommage).
- Soit un mixin (les méthodes gardent `self.db`), soit une fonction pure réexportée.
- Vérifier : `python -c "import app.main"`, `pytest -q` sur les tests du domaine touché, puis
  **la suite complète** (`pytest -q`, ~10 min). Rien n'est validé sans un test vert.
- Supprimer l'ancien code seulement quand les tests passent. Le fichier, lui, reste.

**Critères d'acceptation.**
- Le comportement et les signatures publiques ne changent pas.
- La suite complète passe sans modifier les tests de contrat.
- Chaque module fait moins de ~1 000 lignes et a un rôle nommé.
- `ticket_service.py` existe toujours et reste le point d'entrée importé par les routers.

**Fichiers.** `app/services/ticket_service.py`, nouveaux modules sous `app/services/tickets/`, tests existants inchangés.

**Vérification.** `pytest -q` plus `python -c "import app.main"`.

---

### B-05 — Remontée d'erreurs externe (Sentry ou équivalent) · P1

**Problème.** `/metrics` existe maintenant (PR #19) et expose compteurs + horodatage du dernier
incident. Il manque une alerte et une trace exploitable hors de l'instance : si un 500 arrive la
nuit, personne n'est prévenu et la stack n'est visible que dans les logs Render. Ce point ne fait
pas partie de la livraison `/metrics` (voir `docs/tdd/observabilite-metrics.tdd.md`, « pas de
webhook/Sentry »).

**À faire.**
- Intégrer un service de remontée d'erreurs (Sentry ou autre) derrière une variable d'environnement
  optionnelle (`SENTRY_DSN`), sans casser le démarrage si elle est vide.
- Définir la politique : pas de PII (téléphone, nom, e-mail) dans les événements ; filtrage des
  exceptions attendues (HTTPException, 404 métier) ; taux d'échantillonnage.
- Relier les erreurs aux handlers existants de `app/main.py` (`unhandled`, `rate_limit`, `not_found`).
- Justifier la dépendance dans la PR (règle 5). Documenter dans `.env.example` et `.env.production.example`.

**Critères d'acceptation.**
- Sans DSN : aucun comportement ne change, aucun appel réseau.
- Avec DSN : une exception non gérée génère un événement sans données personnelles.
- Tests couvrant l'absence de DSN et le filtrage.

**Fichiers.** `app/main.py`, `app/core/config.py`, `requirements.txt`, `.env*.example`.

---

### B-06 — Disponibilité mensuelle des créneaux + champ `published` · P1

**Problème.** Deux informations manquent au contrat des créneaux (déclarées côté mobile dans
`D:/TONDE/tonde-mobile/docs/LOT-B-BACKLOG-STATUS.md`, section « Bloqueurs de contrat ») :
1. aucune route ne liste les jours disponibles d'un mois, seulement le listing journalier ;
2. le contrat n'expose ni champ `published` ni filtre, alors que le web et le mobile en ont besoin
   pour distinguer un créneau publié/visible.

**À faire.**
- Ajouter une route de disponibilité mensuelle (par ex. `GET /organizations/{org}/branches/{branch}/slots/availability/month?service_id=...&month=YYYY-MM`)
  retournant les jours ayant au moins un créneau réservable, sans boucle jour par jour côté client.
- Exposer le champ `published` (ou le statut correspondant) dans les schémas `Slot` et ajouter le
  filtre dans le listing ; documenter la visibilité publique (déjà restreinte aux statuts `open`/`closed`).
- Mettre à jour les schémas, les tests et la collection OpenAPI/contrat (voir B-08).
- Prévenir l'équipe mobile pour brancher M-06.

**Critères d'acceptation.**
- Un seul appel renvoie les jours disponibles d'un mois ; un mois sans créneau renvoie une liste vide, jamais `null`.
- Les tests RBAC/isolation `org_id` sont couverts comme pour les routes existantes.
- Les tests mobile et web de contrat peuvent être écrits sans `null` de complaisance.

**Fichiers.** `app/routers/slots.py`, `app/services/slot_service.py`, `app/schemas/slot.py`, tests.

---

### B-07 — Endpoint de rappel de ticket pour le guichet · P1

**Problème.** Le poste guichetier ne peut pas rappeler un client depuis l'API réelle : la touche
`R` est masquée hors mode mock (README desktop, « pas d'endpoint de rappel »). Le backend envoie
déjà des rappels d'absence (`absent_warning`, compteur limité), mais il n'y a pas de route dédiée
au rappel manuel par l'agent.

**À faire.**
- Vérifier d'abord l'existant (routes tickets/notifications, `docs/AUDIT-*`) pour ne pas dupliquer.
- Si absent : ajouter `POST /api/v1/organizations/{org}/tickets/{ticket_id}/remind` (ou route
  conforme au style existant), réservé à l'agent du guichet ou au staff autorisé, avec :
  - limite par ticket (compteur et fenêtre anti-spam, ex. 1 rappel toutes les X secondes) ;
  - notification push/SMS via `notification_service.py` ;
  - événement WebSocket éventuel pour le poste (`reminder_sent`) ;
  - trace dans `audit_logs`.
- Autoriser le desktop à réactiver la touche `R` (voir D-04).

**Critères d'acceptation.**
- Un agent d'une autre branch reçoit `403`.
- Un dépassement de limite renvoie `429` avec un code explicite.
- Un client sans appareil enregistré ne fait pas échouer l'appel.
- Tests d'intégration + contrat.

**Fichiers.** `app/routers/tickets.py` (ou router voisin), `app/services/ticket_service.py` ou module dédié, `app/services/notification_service.py`, tests.

---

### B-08 — Contrat OpenAPI versionné et génération des types clients · P1

**Problème.** Aucun contrat partagé n'est généré : chaque client réécrit ses DTO à la main
(desktop `mapTicket`, mobile `ticketFromBackend`, web `types/tonde.ts`). Les dérives sont déjà
visibles (priorités, statut `transferred`, URLs). `/openapi.json` est désactivé en production,
ce qui est correct, mais aucune source n'est publiée pour les clients.

**À faire.**
- Générer `openapi.json` en CI (à partir de l'app FastAPI, sans l'exposer en production) et le
  publier comme artefact ou fichier versionné (`docs/openapi.json` ou `contracts/`).
- Ajouter un job CI qui échoue si le contrat généré diffère de celui versionné (détection de changement).
- Documenter la commande de génération des types pour desktop (TypeScript), web (TypeScript) et
  mobile (Dart, ex. générateur OpenAPI ou script).
- Prévoir la version du contrat (`info.version` alignée sur la version majeure d'API).

**Critères d'acceptation.**
- `openapi.json` est régénérable par une commande documentée.
- La CI détecte une modification non versionnée du contrat.
- Les clients savent où lire le contrat et comment régénérer leurs types.

**Fichiers.** `.github/workflows/ci.yml`, script de génération, `docs/openapi.json` (ou `contracts/`), README.

---

### B-09 — Ne plus bloquer le démarrage sur Redis · P2

**Problème.** Le `lifespan` de `app/main.py` fait un `ping()` Redis bloquant. Si Redis est lent
ou absent, l'API met du temps à démarrer ou refuse de démarrer, alors que les chemins de lecture
savent déjà se replier (position inconnue, base de données).

**À faire.**
- Rendre le ping initial borné (timeout court) et non fatal : symptôme visible dans `/health/ready`
  et les logs, pas un crash du démarrage.
- Vérifier que le listener Redis et le scheduler démarrent correctement en mode dégradé et se
  reconnectent quand Redis revient.
- Ne pas masquer la panne : `/health/ready` doit rester non prêt tant que Redis manque si le
  déploiement l'exige (décider et documenter dans la PR).

**Critères d'acceptation.**
- Démarrage réussi avec Redis injoignable (dans la limite du timeout) et lectures HTTP qui
  répondent en mode dégradé.
- Tests existants de dégradation Redis passent ; nouveau test sur le démarrage.

**Fichiers.** `app/main.py`, `app/core/redis.py`, `app/core/config.py`, tests.

---

### B-10 — Assainir l'historique Alembic sans réécrire le passé · P2

**Problème.** L'historique Alembic a deux racines fusionnées et un nommage hétérogène. Réécrire
des révisions déjà appliquées en production est dangereux ; le sujet est surtout documentaire et
préventif tant que la base est jeune.

**À faire.**
- Documenter dans `migrations/README` (ou équivalent) la fusion des deux racines et la convention
  de nommage (`NNN_description.py`) attendue pour les nouvelles migrations.
- Ajouter un test ou un contrôle CI simple : tête unique (`alembic heads` = 1), noms conformes,
  `alembic upgrade head` puis `downgrade -1` sur base vide (déjà fait en CI, vérifier la couverture).
- Ne pas réécrire les révisions existantes appliquées.

**Critères d'acceptation.**
- `alembic heads` renvoie une seule tête.
- Une migration mal nommée est signalée en CI.
- Aucune révision historique modifiée.

**Fichiers.** `migrations/`, `tests/` (test de structure), `.github/workflows/ci.yml`.

---

### B-11 — Réaligner le README backend sur l'état réel · P2

**Problème.** Le README cite encore `tonde-web-admin`, un README mobile daté, et ne mentionne ni
`/metrics`, ni `METRICS_TOKEN`, ni le lot B (RBAC, créneaux, réservations, tickets papier, rétention,
légal), ni le dispatch serveur. Le backlog du 26/11 est partiellement dépassé.

**À faire.**
- Mettre à jour la liste des projets liés (`tonde-desktop`, `tonde-mobile`, `tonde-web`).
- Documenter `/metrics` et `METRICS_TOKEN` (obligatoire en prod/staging, 32 caractères minimum).
- Ajouter une section « état actuel » renvoyant vers `TACHES.md` et signalant que
  `docs/BACKLOG-BACKEND-2026-11-26.md` est partiellement livré.
- Vérifier les commandes de lancement et de test (Python 3.12, Redis 6380, `PG_TEST_URL`).

**Critères d'acceptation.**
- Aucune référence morte (`tonde-web-admin`, URL périmée) ne reste dans le README.
- Un nouvel arrivant peut démarrer, migrer, lancer les tests et lire `/metrics` avec le README seul.

**Fichiers.** `README.md`.

---

### B-12 — Figer la sémantique priorités et statut `TRANSFERRED` · P2

**Problème.** Le serveur définit quatre priorités, le desktop n'en affiche que trois (VIP et
urgence fusionnés) et mappe le statut `transferred` en `CANCELLED`. Ces choix sont peut-être
voulus, mais ils ne sont écrits nulle part : chaque client risque d'en inventer un autre.

**À faire.**
- Documenter dans le contrat (B-08) et dans `docs/` la sémantique exacte des priorités (valeurs,
  ordre de passage, poids dans la file) et du statut `TRANSFERRED`.
- Décider pour chaque client : afficher les quatre niveaux, ou publier un mapping officiel.
- Côté backend : vérifier que l'API expose un libellé ou un code stable, pas seulement un score.

**Critères d'acceptation.**
- Le contrat OpenAPI décrit les valeurs et leur signification.
- Desktop et mobile appliquent le même mapping documenté.

**Fichiers.** `app/schemas/ticket.py`, `docs/`, `docs/openapi.json` (selon B-08), clients concernés.

---

### B-13 — Verrou de réservation : empêcher la double prise du dernier créneau · P0

**Problème.** Scénario « deux clients réservent le dernier créneau simultanément » :
`BookingService.create_booking` (`app/services/booking_service.py:24-63`) lit le créneau puis
l'écrit sans verrou (`SELECT … FOR UPDATE` absent), sans compare-and-set et sans contrainte unique
en base. Deux transactions concurrentes peuvent réserver le même créneau. Aucun test ne couvre
`BookingService`.

**À faire.**
- Poser un verrou de ligne sur le créneau (`SELECT … FOR UPDATE` en PostgreSQL) OU un
  `UPDATE slots SET status='booked' WHERE id=:id AND status='available'` avec contrôle du nombre de
  lignes affectées (compare-and-set), et vérifier le résultat dans tous les cas.
- Ajouter une contrainte d'unicité en base (index unique partiel sur `slot_id` des réservations
  actives) comme garde-fou, avec migration.
- Renvoyer un code métier explicite (`409 SLOT_TAKEN`) au perdant, jamais un 500.
- Tests : deux réservations concurrentes sur un créneau à une place → une seule réussit ;
  test PostgreSQL si `PG_TEST_URL` est défini.

**Critères d'acceptation.**
- Sous concurrence, un seul `Booking` actif par créneau.
- Le perdant reçoit `409` et peut choisir un autre créneau.
- La suite existante reste verte.

**Fichiers.** `app/services/booking_service.py`, `app/models/booking.py`, migration, `tests/`.

**Vérification.** `pytest tests/ -q -k booking` (à créer) et, avec `PG_TEST_URL`, le test de concurrence.

---

### B-14 — Règle de passage RDV / sans RDV · P0

**Problème.** Scénario « RDV et clients sans RDV arrivent simultanément » : `Ticket` ne porte aucun
`booking_id`, les rendez-vous n'entrent jamais dans la file, et le seul ordre est
`priority` puis ancienneté (`queue_score`). Aucune règle ne dit qui passe d'abord : deux agences
feront deux choix différents, et un client avec RDV peut attendre derrière toute la file.

**À faire.**
- Écrire la règle dans `docs/` et la faire valider par l'équipe : ordre entre RDV à l'heure, RDV en
  retard et clients sans RDV (fenêtre de tolérance, remise en file normale après X minutes).
- Implémenter : lier le ticket au rendez-vous (`booking_id`), calculer un score qui applique la
  règle au moment de l'appel, sans casser l'ordre priorité puis ancienneté pour les sans RDV.
- Exposer le motif dans la réponse ticket (`waiting_reason` ou équivalent) pour que desktop et
  mobile expliquent l'attente.
- Tests : RDV à l'heure + file pleine, RDV en retard au-delà de la tolérance, RDV annulé.

**Critères d'acceptation.**
- Un ticket de RDV est appelé selon la règle documentée, jamais au hasard.
- Un RDV annulé ne bloque pas la file.
- La règle est la même côté desktop et mobile (contrat B-08).

**Fichiers.** `app/models/ticket.py`, `app/services/ticket_service.py`, `app/services/booking_service.py`, `docs/`, tests.

---

### B-15 — Fermeture exceptionnelle d'un établissement · P1

**Problème.** Scénario « un établissement ferme exceptionnellement » : seul l'interrupteur
`branch.is_open` et les horaires hebdomadaires existent. Les tickets `WAITING` d'une agence fermée
sont annulés à la maintenance (60 s) avec notification
(`app/services/ticket_service.py:2629-2673`), mais : pas de calendrier de fermeture daté, les RDV du
jour ne sont ni annulés ni notifiés, et les tickets `CALLED`/`SERVING` ne sont pas traités.

**À faire.**
- Ajouter une fermeture datée (table ou champ : date, motif, plage horaire) sur la branche.
- À la fermeture : annuler ou décaler les RDV concernés et notifier chaque client ; remettre en
  file ou clôturer proprement les `CALLED`/`SERVING`.
- Refuser la création de ticket et de réservation sur une plage fermée (`409` explicite).
- Journaliser l'action dans `audit_logs`.

**Critères d'acceptation.**
- Un client avec RDV le jour de la fermeture reçoit une notification et son créneau est libéré.
- Aucun ticket `WAITING` ne reste bloqué sur une branche fermée.
- Un ticket `SERVING` n'est pas perdu : il est clôturé avec un motif, pas supprimé.

**Fichiers.** `app/models/branch.py`, `app/services/branch_service.py`, `app/services/ticket_service.py`, `app/services/booking_service.py`, `app/services/notification_service.py`, migration, tests.

---

### B-16 — No-show automatique des rendez-vous · P1

**Problème.** Scénario « un client ne se présente pas » : sans RDV, le traitement est automatique
(avertissement à 120 s, `ABSENT` à 180 s, 2 absences maximum, retour après 30 min ; tests
`tests/test_queue_engine_features.py`, `tests/test_phase7_absence_recovery.py`). Avec RDV, l'absence
est **manuelle** uniquement (`POST /bookings/{id}/mark-absent`) : un client absent reste « confirmé »
indéfiniment et le créneau n'est jamais libéré tout seul.

**À faire.**
- Ajouter l'absence automatique des RDV : après l'heure du créneau plus une tolérance configurable,
  passer le rendez-vous en `ABSENT`/`NO_SHOW`, libérer le créneau et notifier le client.
- Compter les absences par client et appliquer la politique existante (mêmes limites que les tickets
  sans RDV, ou politique documentée si elle diffère).
- Exposer le délai de tolérance dans la configuration et dans le contrat.

**Critères d'acceptation.**
- Un RDV non honoré passe en no-show sans action manuelle, dans le délai configuré.
- Le créneau redevient disponible.
- Un test couvre le no-show et le cas « client arrive juste après la tolérance ».

**Fichiers.** `app/services/booking_service.py`, `app/services/queue_scheduler.py`, `app/models/slot.py`, tests.
