## Contexte

Vérification des endpoints backend Lot B : 1 écart mineur (`service_id` sur
`list_bookings`) et 4 endpoints RBAC absents. Ces patchs les livrent.

## Patch 0013 — Filtre service_id
- `GET /{org}/agencies/{agency}/bookings` accepte `?service_id=`.
- Router + `BookingService.list_for_agency`.

## Patch 0014 — Endpoints RBAC
- Modules institution : `GET /{org}/modules`, `PATCH /{org}/modules/{id}`.
- Permissions par module : `GET /{org}/users/me/permissions`,
  `GET/PUT /{org}/users/{id}/permissions`.
- CRUD utilisateurs : `GET/POST /{org}/users`, `GET/PATCH/DELETE /{org}/users/{id}`.
- Modèles org_modules + user_module_permissions, migration 029, tests.

## Vérification
- `git apply --check` OK sur 0013 et 0014.
- Chaîne 0013 ? 0014 appliquée (7 nouveaux fichiers + wiring).
