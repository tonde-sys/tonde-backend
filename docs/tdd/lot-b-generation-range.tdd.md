# Preuve TDD — Lot B : génération multi-jours / jours ouvrables

Branche : `feat/lot-b-generation-range` (depuis `origin/main` à jour `e7395ef`, incluant PR #22 mergée).
Source : décision du chef sur la PR #22 (« multi-jours = lot séparé ») + recommandations de l'agent ECC `architect`, appliquées telles quelles.

## User journeys

1. En tant qu'agent, je veux générer les créneaux de toute une semaine en un appel, en choisissant les jours ouvrables.
2. En tant que mobile, je veux que `POST /generate` (une date) reste **strictement inchangé**.
3. En tant qu'exploitant, je veux qu'une plage invalide ou trop grosse soit refusée avant toute écriture.
4. En tant qu'équipe, je veux que la génération soit atomique (pas de demi-grille) et idempotente (pas de doublons, même sous concurrence).

## Décisions (recommandations validées)

- **Route dédiée** `POST /generate-range` + schéma `SlotGridGenerateRequest` : `/generate` et `SlotGenerateRequest` (contrat mobile) restent intacts.
- **`weekdays`** = `list[StrictInt]` 0=lundi..6=dimanche ; `None`/absent = tous les jours. `StrictInt` refuse les booléens (`True`).
- **Limites** : 31 jours max (`RANGE_TOO_LONG`), 1000 créneaux par requête (`TOO_MANY_SLOTS`), 500/jour (via `_pairs`), dates passées refusées (`PAST_DATE`), plage inversée (`INVALID_DATE_RANGE`).
- **Atomicité** : réutilisation des primitives `_pairs`/`_validate_range` (pas d'appel en boucle à `generate_slots` qui commiterait par jour) → **un seul commit** pour toute la plage.
- **Concurrence** : `uq_slots_grid` (migration 030) + `IntegrityError` limité à `uq_slots_grid` → relecture idempotente ; toute autre panne DB est relancée (fail-closed).
- **Validation `HH:MM`** partagée sur les deux schémas (rejette `99:99`, `9:0`, `25:00`, `09:60` en 422).
- **Réponse** : `data` reste une liste, enrichie de façon additive `{id, date, start_time, end_time, capacity}`, triée par `(date, start_time)`.
- **Aucune migration** : `uq_slots_grid` suffit.

## Mapping RED → GREEN

| Étape | Test | RED | GREEN | Commit |
|-------|------|-----|-------|--------|
| Reproducer | `tests/test_lot_b_generate_range.py` (11) | `ImportError: SlotGridGenerateRequest` | 11 passés | `d6c4090` → `6790f30` |
| Contrat HTTP | +1 test ASGI (`generate-range`) | URL de test erronée (`/slots/generate-range`) | 12 passés | `38e4afe` |
| Revue ECC (2 HIGH) | +3 tests (`service_id` hors branche / hors org, panne DB) | `DID NOT RAISE` | 15 passés | `1844594` → `f5befc2` |

## Garanties

| # | Garantie | Test | Résultat |
|---|----------|------|----------|
| 1 | `weekdays=[0,2,4]` → lundi/mercredi/vendredi, 12 créneaux triés | `test_generate_range_filtre_les_weekdays` | PASS |
| 2 | Sans `weekdays` → tous les jours | `test_generate_range_sans_weekdays_prend_tous_les_jours` | PASS |
| 3 | Plage inversée → 400 `INVALID_DATE_RANGE`, 0 ligne | `test_generate_range_refuse_plage_inversee` | PASS |
| 4 | > 31 jours → `RANGE_TOO_LONG` | `test_generate_range_refuse_plage_trop_longue` | PASS |
| 5 | Date passée → `PAST_DATE`, 0 ligne | `test_generate_range_refuse_date_passee` | PASS |
| 6 | > 1000 créneaux → `TOO_MANY_SLOTS`, 0 ligne | `test_generate_range_refuse_trop_de_creneaux` | PASS |
| 7 | Relance → mêmes ID, pas de doublon | `test_generate_range_est_idempotent` | PASS |
| 8 | Un seul commit pour 3 jours | `test_generate_range_fait_un_seul_commit` | PASS |
| 9 | Ancien appel `date` seul inchangé | `test_ancien_appel_date_seul_reste_compatible` | PASS |
| 10 | `weekdays` invalides (`[]`, `[7]`, `[-1]`, `[True]`) → 422 | `test_weekdays_invalides_rejetes` | PASS |
| 11 | `HH:MM` invalides → 422 | `test_heures_invalides_rejetees` | PASS |
| 12 | `POST /generate-range` HTTP : 201, liste enrichie triée, idempotente | `test_contrat_http_generate_range` | PASS |
| 13 | `service_id` d'une autre branche refusé (`SERVICE_NOT_FOUND`) | `test_generate_range_refuse_service_hors_branche` | PASS |
| 14 | `service_id` d'une autre org refusé (`SERVICE_NOT_FOUND`) | `test_generate_range_refuse_service_hors_org` | PASS |
| 15 | Panne DB au commit relancée, jamais 201 vide | `test_panne_db_au_commit_ne_renvoie_pas_succes` | PASS |

## Commandes

```bash
.venv/bin/python -m pytest tests/test_lot_b_generate_range.py tests/test_lot_b_generate.py -q  # 26 passed
.venv/bin/python -m pytest -q --tb=short                                                        # 808 passed, 263 skipped, 0 failed (188 s)
```

Base `e7395ef` : 793 passés. Branche : **808 passés** (+15), zéro skip ajouté.

## Fichiers

- Modifiés : `app/schemas/slot.py`, `app/services/slot_service.py`, `app/routers/slots.py`.
- Créé : `tests/test_lot_b_generate_range.py`, `docs/tdd/lot-b-generation-range.tdd.md`.
- Aucune migration, aucune dépendance, moteur de file intact, `/generate` inchangé.
