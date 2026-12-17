# Preuve TDD — Rétention et purge (section 8, CHARLE-TACHES.md)

Branche : `feat/retention-purge` (créée depuis `origin/main` à jour, commit de base `9882323`).
Source : `docs/CHARLE-TACHES.md` §8 (pas de `*.plan.md` fourni ; les user journeys sont dérivées du document).

## User journeys

1. En tant qu'exploitant, je veux **voir ce qui serait purgé** sans rien supprimer, pour décider en connaissance de cause.
2. En tant qu'exploitant, je veux **purger par lots bornés** `queue_logs`, `audit_logs` et `notifications` au-delà d'une date, sans verrou long sur les tables chaudes.
3. En tant qu'exploitant, je veux que le mode écriture **refuse sans confirmation explicite du nom de base**, pour ne jamais purger la mauvaise base.
4. En tant qu'exploitant, je veux un **rapport JSON par lot** (candidats, supprimés, curseur) traçable.

## Mapping tâche → test → RED → GREEN

| Tâche | Test cible | RED | GREEN |
|-------|-----------|-----|-------|
| Service de purge | `tests/test_purge_service.py` | `ModuleNotFoundError: app.services.purge_service` (commit `1bb07b4`) | 11 passés (commit `fa093f0`) |
| Garde-fous CLI | `tests/test_purge_cli.py` | `ModuleNotFoundError: scripts.purge` (commit `4eece32`) | 6 passés (commit en cours) |

## Détail des garanties

| # | Garantie | Test | Type | Résultat | Preuve |
|---|----------|------|------|----------|--------|
| 1 | Le dry-run ne supprime aucune ligne éligible, sur les 3 tables | `test_purge_dry_run_preserves_rows` (paramétré ×3) | Intégration DB | PASS | `pytest tests/test_purge_service.py -q` |
| 2 | Seules les lignes `created_at < cutoff` sont supprimées | `test_purge_deletes_only_expired_rows` (×3) | Intégration DB | PASS | idem |
| 3 | Un lot ne dépasse pas `batch_size` et signale `has_more` | `test_purge_respects_batch_size` | Intégration DB | PASS | idem |
| 4 | Le rapport compte tous les candidats, même au-delà du lot | `test_purge_reports_candidates_without_deleting_beyond_batch` | Intégration DB | PASS | idem |
| 5 | `--apply` sans `confirm_database` refuse avant toute écriture | `test_apply_requires_explicit_database_confirmation` | Intégration DB | PASS | idem |
| 6 | Un nom de base erroné refuse la suppression | `test_apply_refuses_wrong_database_name` | Intégration DB | PASS | idem |
| 7 | Le rapport est sérialisable en JSON | `test_purge_report_is_json_serializable` | Unité | PASS | idem |
| 8 | `--apply` sans `--confirm-database` refusé | `test_apply_requires_confirm_database` | CLI | PASS | `pytest tests/test_purge_cli.py -q` |
| 9 | `--confirm-database` erroné refusé | `test_apply_refuses_wrong_confirm_database` | CLI | PASS | idem |
| 10 | Nom de base correspondant accepté | `test_apply_accepts_matching_database` | CLI | PASS | idem |
| 11 | `--table` hors liste refusé par argparse | `test_unknown_table_is_rejected` | CLI | PASS | idem |
| 12 | Dry-run est le défaut | `test_dry_run_is_default` | CLI | PASS | idem |
| 13 | `--batch-size 0` refusé | `test_batch_size_rejects_zero` | CLI | PASS | idem |

## Commandes réellement exécutées

```bash
# RED service
.venv/bin/python -m pytest tests/test_purge_service.py -q --tb=line
# → ModuleNotFoundError: No module named 'app.services.purge_service'

# GREEN service
.venv/bin/python -m pytest tests/test_purge_service.py -q --tb=short
# → 11 passed

# RED CLI
.venv/bin/python -m pytest tests/test_purge_cli.py -q --tb=line
# → 5 failed, ModuleNotFoundError: scripts.purge

# GREEN CLI (après correction des tests pour refléter CHARLE-TACHES.md)
.venv/bin/python -m pytest tests/test_purge_cli.py tests/test_purge_service.py -q --tb=short
# → 17 passed
```

Note de méthode : les tests CLI initiaux exigeaient un `--cutoff` obligatoire, ce que le document ne demande pas. Ils ont été **corrigés pour refléter le document**, pas l'implémentation (règle 8 de CHARLE-TACHES.md : ne pas deviner en silence). `--cutoff` est donc optionnel avec un défaut conservatif de 90 jours affiché dans le rapport.

## Décision de conception à valider en PR

Les modèles `queue_log.py` et `audit_log.py` portent « ces lignes ne sont jamais modifiées ni supprimées ». Le backlog §8 demande pourtant leur purge. **Interprétation retenue** : la purge n'est jamais automatique — dry-run par défaut, `--apply` + `--confirm-database` obligatoires, rapport JSON conservé comme preuve. À confirmer par le reviewer (règle 8).

## Couverture et limites

- 17 tests sur le service et le CLI, sans skip.
- `--after-id` n'est pas implémenté : le tri par clé primaire rend chaque lot indépendant (un nouvel appel ne retrouve que les lignes restantes). Documenté dans le docstring du CLI.
- Le défaut de 90 jours est une valeur conservative à remplacer par la politique de rétention validée.
- Aucun test PostgreSQL réel (`PG_TEST_URL`) — la suite CI le fournit ; les tests locaux utilisent SQLite en mémoire comme le reste du projet.

## Checkpoints git

1. `1bb07b4` — `test(retention): ajouter le reproducer du script de purge bornée (RED)`
2. `fa093f0` — `fix(retention): purge bornée et sécurisée des trois tables (GREEN)`
3. `4eece32` — `test(retention): reproducer des garde-fous du CLI de purge (RED)`
4. `5ace0bd` — `feat(retention): CLI de purge dry-run par défaut avec confirmation de base (GREEN)`
5. `d589c02` — `docs(tdd): consigner la preuve RED/GREEN du lot retention-purge`

*Note : l'historique local a été réécrit avant tout push pour retirer `docs/audit_tonde_backend_opencode.md` (document d'audit hors du périmètre du lot) des commits. La branche n'a jamais été poussée.*
