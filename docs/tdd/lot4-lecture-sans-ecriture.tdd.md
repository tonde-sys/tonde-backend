# Preuve TDD — Lot 4 : sortir l'écriture du chemin de lecture

Branche : `perf/lecture-sans-ecriture` (base `origin/main` @ `9192019`).
Document source : `docs/CHARLE-TACHES.md` §4 lot 4 et `docs/BACKLOG-BACKEND-2026-11-26.md` §4.

## Parcours utilisateur

- As a client polling my ticket, I want my wait estimate computed on read, so that my screen never serializes the agency's queue on a row lock.
- As an operator, I want forecasts persisted independently of reads, so that a Friday-morning load does not produce ~2 writes/second/service.

## Étapes et preuves

| Étape | Commande | Résultat | Preuve |
|---|---|---|---|
| Baseline | `.venv/bin/python -m pytest --tb=short -q` | 679 passed, 261 skipped | avant toute modification |
| RED | `.venv/bin/python -m pytest tests/test_lot4_lecture_sans_ecriture.py --tb=short -q` | 1 failed, 4 passed | `INSERT INTO eta_predictions ...` émis pendant `get_ticket` ; commit `bb81013` |
| RED (scheduler) | idem, test `test_scheduler_persiste_les_previsions_en_tache_de_fond` | 1 failed (0 == 1) | aucune prévision persistée par la tâche de fond |
| GREEN | idem, suite ciblée | 7 passed | commits `49872c9`, `5ea048e`, `0835878`, `f0be04f` |
| Contrats existants | `pytest tests/test_eta_production.py tests/test_eta_pause_contract.py tests/test_eta_milestones.py tests/test_queue_degradation.py tests/test_ticket_visibility.py tests/test_phase5_branch_display.py tests/test_phase9_mobile_contract.py tests/test_security_gateways_realtime.py` | 120 passed, 21 skipped | aucun test existant modifié |
| Suite complète | `.venv/bin/python -m pytest --tb=short -q` | 685 passed, 261 skipped, 0 failed | après tous les commits |

## Garanties couvertes

| # | Garantie | Test | Type | Résultat |
|---|---|---|---|---|
| 1 | `GET /tickets/{id}` sur un ticket WAITING n'émet aucun `INSERT`/`UPDATE` | `tests/test_lot4_lecture_sans_ecriture.py::test_get_ticket_ne_declenche_aucune_ecriture_sql` | intégration (compteur SQL) | PASS |
| 2 | Deux lectures successives ne créent pas de prévision | `::test_deux_lectures_ne_creent_pas_de_nouvelle_prediction` | intégration | PASS |
| 3 | La valeur renvoyée reste celle du calcul en mémoire | `::test_lecture_recalcule_quand_la_file_change` | intégration | PASS |
| 4 | `null` signifie « pas de prévision fiable », jamais `0` | `::test_absence_de_capacite_donne_null_pas_zero` | intégration | PASS |
| 5 | Les métadonnées viennent du calcul, même sans ligne persistée | `::test_metadata_viennent_du_calcul_en_memoire` | intégration | PASS |
| 6 | La persistance est exécutée par une tâche de fond dédiée | `::test_scheduler_persiste_les_previsions_en_tache_de_fond` | intégration | PASS |
| 7 | Un calcul interrompu fait un rollback explicite | `::test_persistance_rollback_si_calcul_interrompu` | intégration | PASS |

## Décision de conception

`eta_version` sur GET **garde sa sémantique historique** : numéro de séquence issu de `EtaPrediction`. La revue de code avait signalé (M1) que le timestamp ms de `ServiceQueueEstimate.version`, cohérent avec les routes publiques/WebSocket, casserait la comparaison de ce champ entre deux lectures mobiles. Ce risque a été écarté : seuls `estimated_wait_confidence` et `eta_calculated_at` viennent du calcul en mémoire. Le test `::test_metadata_viennent_du_calcul_en_memoire` vérifie explicitement que `eta_version` reste la séquence persistée.

## Limites de vérification

- `PG_TEST_URL` n'était pas connectable dans l'environnement de travail (PostgreSQL local présent mais identifiants inconnus ; Docker absent). Les 261 tests PostgreSQL ont donc été skippés, comme dans la baseline. Aucun nouveau skip n'a été introduit.
- Le test d'absence d'écriture repose sur `before_cursor_execute` (SQLite en mémoire), perceptible aux ordres `INSERT`/`UPDATE` émis par l'ORM. Le `SELECT ... FOR UPDATE` restant est sur `_persist_forecasts`, chemins d'écriture uniquement ; un test PostgreSQL avec `PG_TEST_URL` confirmé serait nécessaire pour prouver l'absence de verrou sur une vraie base.
