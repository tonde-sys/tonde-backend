"""
Lot 2 — File de traitement des retours (vue admin SUPER_ADMIN).

Ce que ces tests protègent, dans l'ordre d'importance :

1. La vue de traitement est réservée à l'équipe TONDE (SUPER_ADMIN). Un client,
   un agent ou un ADMIN_ORG ne doivent pas pouvoir lire les retours de tous —
   les messages sont des données personnelles.
2. Le statut n'évolue QUE par des transitions métier autorisées. Une transition
   interdite doit répondre 409 avec un code métier, pas une exception SQL.
3. `read_at` est renseigné au premier passage en READ, une seule fois : c'est
   la base du délai de traitement affiché dans les statistiques.
4. La liste est paginée et filtrable (statut, catégorie, org, période) sans
   exposer les retours d'une autre organisation à un acteur non autorisé.
5. `/feedback/mine` garde exactement sa forme : le mobile la consomme déjà.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.models.audit_log import AuditLog
from app.models.feedback import Feedback, FeedbackCategory, FeedbackStatus
from app.models.user import User, UserRole
from tests.http_helpers import api, auth, make_org, make_user  # noqa: F401
from tests.test_queue_atomicity import real_redis  # noqa: F401  (fixture requise par api)


# ── Aides ─────────────────────────────────────────────────────────────────────

async def _seed_feedback(
    db_session,
    *,
    status: FeedbackStatus = FeedbackStatus.RECEIVED,
    category: FeedbackCategory = FeedbackCategory.REVIEW,
    org_id: str | None = None,
    user_id: str | None = None,
    created_at: datetime | None = None,
    read_at: datetime | None = None,
) -> Feedback:
    """Crée un retour directement en base, sans passer par le quota horaire."""
    if user_id is None:
        user = await make_user(db_session, role=UserRole.CLIENT, org_id=org_id)
        user_id = user.id
    feedback = Feedback(
        user_id=user_id,
        org_id=org_id,
        category=category,
        message="Le guichet trois etait ferme ce matin, personne pour me servir",
        rating=4,
        status=status,
        read_at=read_at,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db_session.add(feedback)
    await db_session.commit()
    await db_session.refresh(feedback)
    return feedback


# ── 1. Garde de rôle ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.CLIENT, UserRole.AGENT, UserRole.ADMIN_ORG])
async def test_les_roles_non_super_admin_sont_refuses(api, db_session, role):
    """Un client, un agent ou un admin d'org ne peuvent pas ouvrir la file admin."""
    org = await make_org(db_session)
    intrus = await make_user(db_session, role=role, org_id=org.id)

    for path in (
        "/api/v1/feedback",
        f"/api/v1/feedback?org_id={org.id}",
        "/api/v1/feedback/stats",
    ):
        resp = await api.get(path, headers=auth(intrus))
        assert resp.status_code == 403

    uid = str(uuid.uuid4())
    resp = await api.patch(
        f"/api/v1/feedback/{uid}",
        headers=auth(intrus),
        json={"status": "read"},
    )
    assert resp.status_code == 403

    # La tentative refusée n'a rien créé ni modifié en base.
    assert (await db_session.execute(select(func.count(Feedback.id)))).scalar() == 0


@pytest.mark.asyncio
async def test_super_admin_peut_lire_la_file(api, db_session):
    """L'équipe TONDE voit tous les retours, y compris ceux sans organisation."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    await _seed_feedback(db_session)

    resp = await api.get("/api/v1/feedback", headers=auth(admin))
    assert resp.status_code == 200
    assert resp.json()["data"]["total"] == 1


@pytest.mark.asyncio
async def test_responsable_organisation_voit_uniquement_ses_retours(api, db_session):
    """Le desktop lit cette route : le périmètre vient du jeton, pas du client."""
    org = await make_org(db_session)
    other_org = await make_org(db_session)
    admin = await make_user(db_session, role=UserRole.ADMIN_ORG, org_id=org.id)
    own = await _seed_feedback(db_session, org_id=org.id)
    await _seed_feedback(db_session, org_id=other_org.id)
    await _seed_feedback(db_session, org_id=org.id, status=FeedbackStatus.READ)

    resp = await api.get(
        "/api/v1/feedback/organization?page_size=50", headers=auth(admin)
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 2
    assert data["counts"] == {"received": 1, "read": 1, "resolved": 0}
    assert own.id in {item["id"] for item in data["items"]}
    assert all(item["org_id"] == org.id for item in data["items"])

    # Un agent du guichet ne peut pas ouvrir la file même pour sa propre org.
    agent = await make_user(db_session, role=UserRole.AGENT, org_id=org.id)
    denied = await api.get("/api/v1/feedback/organization", headers=auth(agent))
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_responsable_organisation_ne_traite_pas_un_retour_etranger(api, db_session):
    """Le PATCH org-scoped protège le tenant_other via un 404 neutre."""
    org = await make_org(db_session)
    other_org = await make_org(db_session)
    admin = await make_user(db_session, role=UserRole.ADMIN_ORG, org_id=org.id)
    own = await _seed_feedback(db_session, org_id=org.id)
    foreign = await _seed_feedback(db_session, org_id=other_org.id)

    denied = await api.patch(
        f"/api/v1/feedback/organization/{foreign.id}",
        headers=auth(admin),
        json={"status": "read"},
    )
    assert denied.status_code == 404
    assert denied.json()["detail"]["code"] == "FEEDBACK_NOT_FOUND"
    await db_session.refresh(foreign)
    assert foreign.status == FeedbackStatus.RECEIVED

    ok = await api.patch(
        f"/api/v1/feedback/organization/{own.id}",
        headers=auth(admin),
        json={"status": "read"},
    )
    assert ok.status_code == 200
    assert ok.json()["data"]["status"] == "read"


# ── 2. Transitions ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("avant,apres", [
    (FeedbackStatus.RECEIVED, FeedbackStatus.READ),
    (FeedbackStatus.READ, FeedbackStatus.RESOLVED),
    (FeedbackStatus.RECEIVED, FeedbackStatus.RESOLVED),
])
async def test_transitions_autorisees(api, db_session, avant, apres):
    """Chaque transition autorisée met à jour le statut et trace l'action."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session, status=avant)

    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": apres.value},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == apres.value

    await db_session.refresh(feedback)
    assert feedback.status == apres


@pytest.mark.asyncio
@pytest.mark.parametrize("avant,apres", [
    (FeedbackStatus.RESOLVED, FeedbackStatus.READ),
    (FeedbackStatus.RESOLVED, FeedbackStatus.RECEIVED),
    (FeedbackStatus.READ, FeedbackStatus.RECEIVED),
    (FeedbackStatus.RECEIVED, FeedbackStatus.RECEIVED),
])
async def test_transitions_interdites_renvoient_409(api, db_session, avant, apres):
    """Une transition inverse ou depuis un état terminal est refusée proprement."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session, status=avant)

    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": apres.value},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "FEEDBACK_INVALID_TRANSITION"

    await db_session.refresh(feedback)
    assert feedback.status == avant


@pytest.mark.asyncio
async def test_statut_inconnu_renvoie_422(api, db_session):
    """Un statut hors énumération est rejeté par la validation, pas par le service."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session)

    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": "inconnu"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_retour_inexistant_renvoie_404(api, db_session):
    """Un identifiant inconnu ne doit pas lever d'exception SQL."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)

    resp = await api.patch(
        f"/api/v1/feedback/{uuid.uuid4()}",
        headers=auth(admin),
        json={"status": "read"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_read_at_renseigne_une_seule_fois(api, db_session):
    """Le premier passage en READ date la lecture ; les suivants ne l'écrasent pas."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session)

    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": "read"},
    )
    assert resp.status_code == 200
    first_read_at = resp.json()["data"]["read_at"]
    assert first_read_at is not None

    # Repasser en READ est idempotent : la date initiale est conservée.
    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": "read"},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["read_at"] == first_read_at

    await db_session.refresh(feedback)
    assert feedback.read_at is not None

    # Un second clic n'est pas une transition : aucune ligne d'audit en plus,
    # sinon un acteur pourrait saturer le journal en bouclant sur la route.
    audits = (await db_session.execute(
        select(func.count(AuditLog.id)).where(AuditLog.target_id == feedback.id)
    )).scalar()
    assert audits == 1

    await db_session.refresh(feedback)
    after_second = feedback.read_at
    assert after_second is not None


@pytest.mark.asyncio
async def test_transition_tracee_dans_audit_sans_secret(api, db_session):
    """Toute transition est tracée : qui, quand, avant/après — sans secret."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session)

    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": "resolved"},
    )
    assert resp.status_code == 200

    entry = (await db_session.execute(
        select(AuditLog).where(
            AuditLog.target_id == feedback.id,
            AuditLog.action == "feedback_status_changed",
        )
    )).scalar_one()
    assert entry.actor_id == admin.id
    assert entry.extra_data["from"] == "received"
    assert entry.extra_data["to"] == "resolved"
    # Les seules clés autorisées : aucune donnée personnelle ne doit fuir.
    assert set(entry.extra_data) == {"from", "to"}


# ── 3. Liste, pagination et filtres ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_liste_paginee_et_filtree(api, db_session):
    """Les filtres se combinent et la pagination ne dépasse pas la taille max."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    org1 = await make_org(db_session)
    org2 = await make_org(db_session)

    for i in range(3):
        await _seed_feedback(
            db_session,
            org_id=org1.id,
            category=FeedbackCategory.REVIEW if i < 2 else FeedbackCategory.BUG,
            status=FeedbackStatus.READ if i == 0 else FeedbackStatus.RECEIVED,
        )
    await _seed_feedback(db_session, org_id=org2.id, category=FeedbackCategory.REVIEW)

    base = "/api/v1/feedback"
    h = auth(admin)

    resp = await api.get(base, headers=h, params={"page": 1, "page_size": 2})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 4 and len(data["items"]) == 2 and data["has_next"] is True

    resp = await api.get(base, headers=h, params={
        "org_id": org1.id, "category": "review", "status": "read",
    })
    data = resp.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["org_id"] == org1.id
    assert data["items"][0]["status"] == "read"

    # Une organisation qui n'a aucun retour ne doit pas en voir d'une autre.
    resp = await api.get(base, headers=h, params={"org_id": org2.id, "status": "read"})
    assert resp.json()["data"]["total"] == 0

    # Filtre de période : seul le retour dans la fenêtre est compté.
    now = datetime.now(timezone.utc)
    await _seed_feedback(db_session, created_at=now - timedelta(days=10))
    resp = await api.get(base, headers=h, params={
        "date_from": (now - timedelta(days=1)).isoformat(),
    })
    assert resp.json()["data"]["total"] == 4


@pytest.mark.asyncio
async def test_tri_par_date_decroissante_par_defaut(api, db_session):
    """Le support traite d'abord le retour le plus récent."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    now = datetime.now(timezone.utc)
    ancien = await _seed_feedback(db_session, created_at=now - timedelta(days=1))
    recent = await _seed_feedback(db_session, created_at=now)

    resp = await api.get("/api/v1/feedback", headers=auth(admin))
    ids = [item["id"] for item in resp.json()["data"]["items"]]
    assert ids[0] == recent.id and ids[1] == ancien.id


# ── 4. Statistiques ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_statistiques_volume_et_delai_median(api, db_session):
    """Volume par catégorie/statut et délai médian calculé sur un jeu connu."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    now = datetime.now(timezone.utc)

    # Deux retours lus : délais de 1 h et 3 h -> médiane 2 h.
    await _seed_feedback(
        db_session, category=FeedbackCategory.REVIEW, status=FeedbackStatus.READ,
        created_at=now - timedelta(hours=5), read_at=now - timedelta(hours=4),
    )
    await _seed_feedback(
        db_session, category=FeedbackCategory.BUG, status=FeedbackStatus.READ,
        created_at=now - timedelta(hours=5), read_at=now - timedelta(hours=2),
    )
    # Un retour non lu ne doit pas entrer dans le délai médian.
    await _seed_feedback(db_session, category=FeedbackCategory.BUG)

    resp = await api.get("/api/v1/feedback/stats", headers=auth(admin))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 3
    assert data["by_category"]["review"] == 1
    assert data["by_category"]["bug"] == 2
    assert data["by_status"]["read"] == 2
    assert data["by_status"]["received"] == 1
    assert data["median_read_delay_hours"] == 2.0


# ── 5. Contrat mobile inchangé ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_mine_reflete_le_changement_de_statut(api, db_session):
    """Le client voit le statut évoluer dans /mine sans redéploiement."""
    client = await make_user(db_session, role=UserRole.CLIENT, org_id=None)
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session, user_id=client.id)

    avant = await api.get("/api/v1/feedback/mine", headers=auth(client))
    assert avant.status_code == 200
    item_avant = avant.json()["data"]["items"][0]
    assert item_avant["status"] == "received"
    assert set(item_avant) == {
        "id", "category", "rating", "message", "status", "org_id",
        "ticket_id", "app_version", "created_at", "read_at",
    }

    resp = await api.patch(
        f"/api/v1/feedback/{feedback.id}",
        headers=auth(admin),
        json={"status": "read"},
    )
    assert resp.status_code == 200

    apres = await api.get("/api/v1/feedback/mine", headers=auth(client))
    item = apres.json()["data"]["items"][0]
    assert item["status"] == "read"
    assert item["read_at"] is not None
    # La forme publique ne doit pas changer : ces clés sont consommées par le mobile.
    assert set(item) == {
        "id", "category", "rating", "message", "status", "org_id",
        "ticket_id", "app_version", "created_at", "read_at",
    }
    assert set(item_avant) == set(item)


# ── 6. Cas limites identifiés en revue ────────────────────────────────────────

@pytest.mark.asyncio
async def test_date_sans_offset_est_acceptee(api, db_session):
    """Une date saisie sans `Z` ne doit pas produire 500 (naive vs aware)."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    await _seed_feedback(db_session)

    resp = await api.get(
        "/api/v1/feedback",
        headers=auth(admin),
        params={"date_from": "2020-01-01T00:00:00"},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["total"] == 1


@pytest.mark.asyncio
async def test_echec_audit_annule_la_transition(api, db_session, monkeypatch):
    """Si l'écriture de l'audit échoue, le statut et read_at sont rollbackés."""
    from app.services import feedback_service as module

    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    feedback = await _seed_feedback(db_session)

    async def _audit_qui_echoue(*args, **kwargs):
        raise RuntimeError("audit indisponible")

    monkeypatch.setattr(module.AuditService, "log", _audit_qui_echoue)

    # Le service laisse remonter l'erreur : c'est get_db (ou FastAPI) qui la
    # transforme en 500. Ce qui compte ici, c'est le rollback des données.
    with pytest.raises(RuntimeError, match="audit indisponible"):
        await module.FeedbackService(db_session).change_status(
            feedback.id, FeedbackStatus.READ, admin
        )

    await db_session.refresh(feedback)
    assert feedback.status == FeedbackStatus.RECEIVED
    assert feedback.read_at is None
    assert (await db_session.execute(
        select(func.count(AuditLog.id)).where(AuditLog.target_id == feedback.id)
    )).scalar() == 0


@pytest.mark.asyncio
async def test_mediane_impaire_et_aucun_retour_lu(api, db_session):
    """La médiane gère les effectifs impairs et renvoie None si rien n'est lu."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    now = datetime.now(timezone.utc)

    stats = await api.get("/api/v1/feedback/stats", headers=auth(admin))
    assert stats.json()["data"]["median_read_delay_hours"] is None

    for hours in (1, 2, 3):
        await _seed_feedback(
            db_session,
            created_at=now - timedelta(hours=hours + 1),
            read_at=now - timedelta(hours=1),
        )
    stats = await api.get("/api/v1/feedback/stats", headers=auth(admin))
    assert stats.json()["data"]["median_read_delay_hours"] == 2.0


@pytest.mark.asyncio
async def test_statistiques_pour_une_organisation(api, db_session):
    """Les stats acceptent le même filtre org_id que la liste."""
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN, org_id=None)
    org = await make_org(db_session)
    await _seed_feedback(db_session, org_id=org.id)
    await _seed_feedback(db_session)

    stats = await api.get(
        "/api/v1/feedback/stats", headers=auth(admin), params={"org_id": org.id}
    )
    assert stats.status_code == 200
    assert stats.json()["data"]["total"] == 1
