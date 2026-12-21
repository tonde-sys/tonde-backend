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

## Mapping RED → GREEN

| Étape | Test | RED | GREEN | Commit |
|-------|------|-----|-------|--------|
| Reproducer | `tests/test_lot_b_generate.py` (7) | `ValidationError: duration_minutes` + route encore dépréciée | 7 passés | `1019062` → `22907c5` |
| Compléments | +2 tests (compatibilité mobile, limite 500) | — | 9 passés | `c2f569b` |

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

## Commandes

```bash
.venv/bin/python -m pytest tests/test_lot_b_generate.py -q   # RED puis 9 passed
.venv/bin/python -m pytest -q --tb=short                      # 791 passed, 263 skipped, 0 failed (271 s)
```

Base `bc9e7f2` : 784 passés. Branche : **791 passés** (+7 nets), zéro skip ajouté.

## Fichiers

- Modifiés : `app/schemas/slot.py`, `app/services/slot_service.py`, `app/routers/slots.py`.
- Modifié : `tests/test_lot_b_generate.py`.
- Aucune migration (pas de colonne ajoutée). Moteur de file intact. Aucune dépendance ajoutée.

## Questions pour la PR (règle 8)

1. Concurrence : deux appels simultanés peuvent créer des doublons (idempotence applicative, pas de contrainte DB). Accepter ou ajouter une contrainte unique + migration ?
2. Plages multi-jours / jours ouvrables : une seule date pour l'instant ; un lot séparé si besoin ?
3. Refus des dates passées : à imposer ou laissé au métier ?
