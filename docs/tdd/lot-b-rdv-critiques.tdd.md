# Preuve TDD — Lot B : 4 correctifs critiques RDV/slots/bookings

Branche : `fix/lot-b-rdv-critiques` (depuis `origin/main` à jour, commit de base `9d8670a` incluant PR #19).
Source : rapport d'exploration des modules RDV/slots (16 endpoints) + plans de deux agents ECC (`architect`, `tdd-guide`).

## User journeys

1. En tant que client, je veux que mon rendez-vous ne puisse être lu ou annulé que par moi (ou par le staff autorisé).
2. En tant que client, je veux qu'un créneau ne puisse pas être réservé deux fois en parallèle, et que la capacité soit respectée.
3. En tant qu'exploitant, je veux que `POST /slots/generate` ne prétende pas générer une grille alors qu'il crée un seul créneau.
4. En tant qu'équipe, je veux que les erreurs métier aient des codes explicites et qu'une annulation soit atomique.

## Décisions

- **IDOR → 404 unifié** (choix de l'architecte, retenu sur le 403 du tdd-guide) : un 403 confirmerait l'existence du RDV et permettrait d'énumérer les IDs. Même corps `{"code": "BOOKING_NOT_FOUND", ...}` pour un ID inexistant et pour un RDV d'autrui.
- **Concurrence → UPDATE conditionnel** (`WHERE booked_count < capacity` + vérification `rowcount`) plutôt que `SELECT ... FOR UPDATE` : fonctionne sur SQLite **et** PostgreSQL, testable de façon déterministe sans `PG_TEST_URL` ni `sleep`.
- **Statut du slot** : `BOOKED` posé par une UPDATE conditionnelle `WHERE booked_count >= capacity` — un créneau `capacity=3` reste `AVAILABLE` après 1 ou 2 réservations.
- **generate → clarification** (pas de vraie grille dans ce lot) : `SlotGenerateRequest` n'a ni intervalle ni date de fin ; une grille serait une *fonctionnalité* (nouveau schéma), interdite en correctif opportuniste (règle 8). Route marquée `deprecated=True` et résumé explicite. Question posée en PR.
- **Atomicité** : `_release_slot` ne commit plus ; `cancel_booking` et `_transition` ont un seul commit.

## Mapping des lots TDD

| Correctif | Test | RED | GREEN | Commit |
|-----------|------|-----|-------|--------|
| IDOR | `tests/test_lot_b_bookings_idor.py` (5) | `TypeError: unexpected keyword argument 'user_id'` | 5 passés | `d6b0955` → `de9a934` |
| Concurrence/capacité | `tests/test_lot_b_booking_concurrency.py` (2) | 2 bookings au lieu d'1 ; `capacity=3` refusé au 2ᵉ | 2 passés | `006110f` → `c1ff26e` |
| Transitions/atomicité | `tests/test_lot_b_booking_transitions.py` (4) | `404` au lieu de `409` ; 2 commits | 4 passés | (intégré dans `fd467be`) |
| generate | `tests/test_lot_b_generate.py` (2) | route non dépréciée | 2 passés | `e898d6e` → `ccce2e5` |
| Revue sécurité F1/F2 | `tests/test_lot_b_bookings_idor.py` (+2) | `unexpected keyword argument 'branch_id'` ; 409 au lieu de 404 | 2 passés | `a8005ff` → commit GREEN suivant |

## Garanties

| # | Garantie | Test | Résultat |
|---|----------|------|----------|
| 1 | Un client ne lit pas le RDV d'un autre (404, même réponse qu'un ID inexistant) | `test_client_ne_peut_pas_lire_le_rdv_dun_autre_client` | PASS |
| 2 | RDV inexistant et RDV d'autrui → même code/message (anti-énumération) | `test_rdv_inexistant_et_rdv_dautre_client_donnent_la_meme_reponse` | PASS |
| 3 | Le propriétaire lit son RDV | `test_proprietaire_peut_lire_son_rdv` | PASS |
| 4 | Le staff lit un RDV sans limite de propriété | `test_staff_peut_lire_un_rdv_sans_limite_de_propriete` | PASS |
| 5 | Un client ne peut pas annuler le RDV d'autrui (aucun effet de bord) | `test_client_ne_peut_pas_annuler_le_rdv_dun_autre` | PASS |
| 6 | Deux lectures périmées du slot → un seul booking, 409 `SLOT_FULL` | `test_two_stale_reads_produce_exactly_one_booking` | PASS |
| 7 | `capacity=3` accepte 3 réservations, refuse la 4ᵉ | `test_capacity_three_accepts_three_then_refuses` | PASS |
| 8 | Annuler un RDV terminal → 409 `BOOKING_NOT_CANCELLABLE`, slot non libéré | `test_cancel_terminal_booking_is_refused` | PASS |
| 9 | `cancel_booking` fait un seul commit | `test_cancel_fait_un_seul_commit` | PASS |
| 10 | Double annulation → compteur non négatif | `test_double_cancel_ne_libere_pas_deux_fois` | PASS |
| 11 | `generate` renvoie une liste d'un seul créneau et est déprécié | `test_generate_renvoie_exactement_un_creneau`, `test_route_generate_est_depreciee_dans_openapi` | PASS |

## Commandes réellement exécutées

```bash
.venv/bin/python -m pytest tests/test_lot_b_bookings_idor.py -q --tb=short   # RED puis 5 passed
.venv/bin/python -m pytest tests/test_lot_b_booking_concurrency.py -q         # RED puis 2 passed
.venv/bin/python -m pytest tests/test_lot_b_booking_transitions.py -q         # RED puis 4 passed
.venv/bin/python -m pytest tests/test_lot_b_generate.py -q                    # RED puis 2 passed
.venv/bin/python -m pytest -q --tb=short                                      # 782 passed, 263 skipped, 0 failed (261 s)
```

Base `9d8670a` : 769 passés. Branche : **782 passés**, soit **+13 tests**, zéro skip ajouté.

## Fichiers

- Créés : `tests/test_lot_b_bookings_idor.py`, `tests/test_lot_b_booking_concurrency.py`, `tests/test_lot_b_booking_transitions.py`, `tests/test_lot_b_generate.py`.
- Modifiés : `app/services/booking_service.py`, `app/routers/bookings.py`, `app/routers/slots.py`, `app/services/slot_service.py`.
- Moteur de file intact. Aucune dépendance ajoutée.

## Questions pour la PR (règle 8)

1. IDOR : 404 unifié acceptable, ou préférez-vous 403 `BOOKING_FORBIDDEN` ?
2. `generate` : clarification/dépréciation acceptable, ou voulez-vous une vraie grille (lot séparé avec nouveau schéma) ?
3. Les RDV anonymes (`user_id=NULL`) restent lisibles uniquement par le staff — confirmer ?
