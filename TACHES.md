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
| B-04 | Découper `TicketService` par domaine | P1 | ⬜ À faire | — | — | — | — |
| B-05 | Remontée d'erreurs externe (Sentry ou équivalent) | P1 | ⬜ À faire | — | — | — | `/metrics` déjà livré |
| B-06 | Disponibilité mensuelle des créneaux + champ `published` | P1 | ⬜ À faire | — | — | — | Bloque M-06 |
| B-07 | Endpoint de rappel de ticket pour le guichet | P1 | ⬜ À faire | — | — | — | Bloque D-04 |
| B-08 | Contrat OpenAPI versionné et génération des types clients | P1 | ⬜ À faire | — | — | — | Bloque D-06, M-13, W-06 |
| B-09 | Ne plus bloquer le démarrage sur Redis | P2 | ⬜ À faire | — | — | — | — |
| B-10 | Assainir l'historique Alembic sans réécrire le passé | P2 | ⬜ À faire | — | — | — | — |
| B-11 | Réaligner le README backend sur l'état réel | P2 | ⬜ À faire | — | — | — | — |
| B-12 | Figer la sémantique priorités et statut `TRANSFERRED` | P2 | ⬜ À faire | — | — | — | Lié D-06 |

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

### B-04 — Découper `TicketService` par domaine · P1

**Problème.** `app/services/ticket_service.py` fait 4 318 lignes. C'est le point unique de
complexité du backend : toute évolution touche le même fichier, la revue est difficile et le
risque de régression élevé.

**À faire.**
- Découper par domaine sans changer le comportement : lecture/position, création/QAPE, appel et
  fin de service (call-next, serve, done), absence et repli, transfert, annulation, ETA/métadonnées.
- Garder `TicketService` comme façade qui compose les modules internes, pour ne pas casser les
  imports des routers, du scheduler et des tests.
- Faire des PR successives et petites, une par découpage, pas une PR de 4 000 lignes.
- Ne pas toucher aux invariants du moteur de file (règle 6 de `docs/CHARLE-TACHES.md`).

**Critères d'acceptation.**
- Le comportement et les signatures publiques ne changent pas.
- La suite complète passe sans modifier les tests de contrat.
- Chaque module découpé fait moins de ~1 000 lignes et a un rôle nommé.

**Fichiers.** `app/services/ticket_service.py`, nouveaux modules sous `app/services/tickets/`, tests existants inchangés.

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
