# Preuve TDD — Lot B : vraie génération de grille de créneaux

Branche : `feat/lot-b-generation-grille-v2` (créée depuis `origin/main` à jour `bc9e7f2`, qui inclut la PR #21 mergée).
Source : décision du chef sur la PR #21 (question 2) : remplacer l'alias `generate` par une vraie grille. Plan de l'agent ECC `architect`.

## User journeys

1. En tant qu'agent, je veux générer une matinée entière de créneaux en un seul appel (09:00→11:00 par pas de 30 min = 4 créneaux).
2. En tant que mobile, je veux que l'ancien corps (09:00→09:30 sans durée) continue de produire exactement un créneau.
3. En tant qu'exploitant, je veux qu'une plage invalide ou une durée qui ne divise pas la plage soit refusée sans créer de créneau partiel.
4. En tant qu'exploitant, je veux que relancer la même génération ne duplique pas les créneaux (idempotence).

## Décisions

- **Extension de `SlotGenerateRequest`** avec `duration_minutes` (défaut 30) plutôt qu'un nouveau schéma : compatibilité mobile conservée, un seul corps accepté par `/slots` et `/slots/generate`.
- **Refus de la troncature** : une durée qui ne divise pas la plage lève `INVALID_SLOT_RANGE` (400) avant toute écriture.
- **Idempotence applicative** par clé `(start_time, end_time)`, sans migration : pas de nouvelle contrainte DB. Limite documentée en question PR (concurrence).
- **Un seul commit** pour toute la grille ; `deprecated=True` retiré et summary explicite.
- Garde-fou `MAX_SLOTS_PER_REQUEST = 500` (≈ 8 h à 1 min).
- **Décisions du chef sur les 3 questions** :
  1. **Index unique + migration** (`030_slots_unique_grid`, `uq_slots_grid` sur `org_id, branch_id, service_id, date, start_time`) — la base refuse les doublons même en concurrence.
  2. **Multi-jours / jours ouvrables → lot séparé** (pas dans cette PR).
  3. **Dates passées refusées** (`PAST_DATE`, 400) avant toute écriture.

## Mapping RED → GREEN

| Étape | Test | RED | GREEN | Commit |
|-------|------|-----|-------|--------|
| Reproducer | `tests/test_lot_b_generate.py` (7) | `ValidationError: duration_minutes` + route encore dépréciée | 7 passés | `1019062` → `22907c5` |
| Compléments | +2 tests (compatibilité mobile, limite 500) | — | 9 passés | `c2f569b` |
| Décisions chef | +2 tests (`PAST_DATE`, unicité DB) + migration 030 | `DID NOT RAISE` (date passée / doublon) | 11 passés | `14e1299` → `b69387f` |
| Tête migration | `test_la_migration_025_suit_la_024_et_garde_une_seule_tete` | tête `029` attendue | vert | `ccff18f` |

## Garanties

| # | Garantie | Test | Résultat |
|---|----------|------|----------|
| 1 | 09:00→11:00 / 30 min = 4 créneaux sans chevauchement | `test_generate_renvoie_une_grille_de_quatre_creneaux` | PASS |
| 2 | Durée personnalisée (60 min → 2 créneaux) | `test_generate_respecte_la_duree_personnalisee` | PASS |
| 3 | Plage inversée refusée, zéro ligne créée | `test_generate_refuse_une_plage_inversee` | PASS |
| 4 | Durée non-divisible refusée | `test_generate_refuse_une_duree_qui_ne_divise_pas` | PASS |
| 5 | Deux appels donnent les mêmes ID (idempotence) | `test_generate_est_idempotent` | PASS |
| 6 | Un seul commit pour toute la grille | `test_generate_fait_un_seul_commit` | PASS |
| 7 | Route non dépréciée dans OpenAPI | `test_route_generate_nest_plus_depreciee` | PASS |
| 8 | Compatibilité mobile (sans durée → 1 créneau) | `test_compatibilite_mobile_sans_duree_donne_un_creneau` | PASS |
| 9 | Limite 500 créneaux | `test_generate_refuse_trop_de_creneaux` | PASS |
| 10 | Date passée refusée avant toute écriture | `test_generate_refuse_une_date_passee` | PASS |
| 11 | Contrainte d'unicité DB sur `(org, branch, service, date, start_time)` | `test_contrainte_unicite_refuse_un_double_creneau` | PASS |
| 12 | Tête de migration unique mise à jour (030) | `test_la_migration_025_suit_la_024_et_garde_une_seule_tete` | PASS |

## Commandes

```bash
.venv/bin/python -m pytest tests/test_lot_b_generate.py -q   # RED puis 11 passed
.venv/bin/python -m pytest -q --tb=short                      # 793 passed, 263 skipped, 0 failed (185 s)
.venv/bin/python -m alembic heads                             # 030_slots_unique_grid (head) unique
```

Base `bc9e7f2` : 784 passés. Branche : **793 passés** (+9 nets), zéro skip ajouté.

## Fichiers

- Modifiés : `app/schemas/slot.py`, `app/services/slot_service.py`, `app/routers/slots.py`, `app/models/slot.py`.
- Créé : `migrations/versions/030_slots_unique_grid.py` (réversible : `upgrade` crée `uq_slots_grid`, `downgrade` le supprime ; validée par le job PostgreSQL de la CI — SQLite ne supporte pas `ALTER TABLE ADD CONSTRAINT`).
- Modifiés : `tests/test_lot_b_generate.py`, `tests/test_broadcast_paper_tickets.py` (tête de migration).
- Moteur de file intact. Aucune dépendance ajoutée.

## Suivi (lot séparé)

- **Multi-jours / jours ouvrables** (`date_from`, `date_to`, `weekdays`) : lot séparé demandé par le chef, hors de cette PR.
