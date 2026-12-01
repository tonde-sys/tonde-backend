"""
Tests — Lot 1 : Suppression de compte par anonymisation et export des données.

Conformité avec les règles de `docs/CHARLE-TACHES.md` :
- `tickets.user_id` porte une contrainte CASCADE : la suppression réelle effacerait
  l'historique et les statistiques d'agence qui appartiennent à l'institution.
  L'approche retenue est donc l'anonymisation intégrale dans une seule transaction.
- Mot de confirmation ("SUPPRIMER") obligatoire pour parer aux appels accidentels.
- Authentification supplémentaire : mot de passe si existant, sinon OTP SMS.
- Annulation propre du ticket actif s'il y en a un (file Redis cohérente).
- Rejet explicite lors d'une reconnexion (ACCOUNT_DELETED, pas "identifiants invalides").
- Portabilité des données : export complet sans aucun jeton ni donnée d'un tiers.
"""
import hashlib
import uuid
from datetime import datetime, timezone
import pytest
from sqlalchemy import select, func

from app.core.redis import save_otp
from app.core.security import hash_password, create_access_token
from app.services.auth_service import _deleted_email_hmac
from app.models.audit_log import AuditLog, AuditAction
from app.models.feedback import Feedback, FeedbackCategory, FeedbackStatus
from app.models.notification import Notification, NotificationChannel, NotificationStatus
from app.models.refresh_token import RefreshToken
from app.models.ticket import Ticket, TicketPriority, TicketStatus
from app.models.user import User, UserRole
from app.models.user_device import UserDevice
from app.schemas.auth import DeleteAccountRequest, LoginEmailRequest, RefreshTokenRequest
from app.services.auth_service import AuthService
from tests.http_helpers import api, auth, real_redis  # noqa: F401


# ── 1. Suppression avec mot de passe ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_suppression_compte_avec_mot_de_passe(api, db_session):
    """
    Suppression d'un compte avec mot de passe :
    - Anonymisation de tous les champs sensibles dans une seule transaction ;
    - user_devices supprimés, refresh_tokens révoqués ;
    - AuditLog enregistré ;
    - Email et téléphone en clair totalement absents.
    """
    user = User(
        name="Jean Dupont",
        email="jean.dupont@tonde.bi",
        phone="+25779111222",
        hashed_password=hash_password("Secret1234"),
        role=UserRole.CLIENT,
        is_active=True,
        fcm_token="fcm_token_initial_1234567890",
    )
    db_session.add(user)
    await db_session.flush()

    # Appareil et session active
    device = UserDevice(user_id=user.id, token="device_token_jean_1234567890")
    db_session.add(device)
    token = RefreshToken(
        user_id=user.id,
        token_hash="hash_session_active_jean_1234567890123456789012345678901234567890",
        device_id="dev-1",
        expires_at=datetime.now(timezone.utc),
    )
    db_session.add(token)
    await db_session.commit()

    headers = auth(user)
    payload = {
        "confirm": "SUPPRIMER",
        "password": "Secret1234",
    }
    resp = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True

    # Vérifications en base : anonymisation stricte
    await db_session.refresh(user)
    assert user.is_active is False
    assert user.hashed_password is None
    assert user.email is None
    assert user.phone is None
    assert user.name == "Compte supprimé"
    assert user.photo_url is None
    assert user.fcm_token is None
    assert user.deleted_at is not None
    # HMAC avec secret serveur : un SHA-256 nu serait testable par dictionnaire.
    assert user.deleted_email_hash == _deleted_email_hmac("jean.dupont@tonde.bi")
    assert user.deleted_email_hash != hashlib.sha256("jean.dupont@tonde.bi".encode()).hexdigest()

    # Table user_devices nettoyée
    devices_count = (await db_session.execute(
        select(func.count(UserDevice.id)).where(UserDevice.user_id == user.id)
    )).scalar()
    assert devices_count == 0

    # Refresh tokens révoqués
    tokens = (await db_session.execute(
        select(RefreshToken).where(RefreshToken.user_id == user.id)
    )).scalars().all()
    assert len(tokens) == 1
    assert tokens[0].revoked_at is not None

    # Audit log
    audit_entry = (await db_session.execute(
        select(AuditLog).where(
            AuditLog.actor_id == user.id,
            AuditLog.action == AuditAction.ACCOUNT_DELETED,
        )
    )).scalar_one_or_none()
    assert audit_entry is not None


# ── 2. Suppression avec OTP (client SMS sans mot de passe) ────────────────────

@pytest.mark.asyncio
async def test_suppression_compte_avec_otp_et_liberation_telephone(api, db_session):
    """
    Un compte créé par téléphone (sans mot de passe) exige l'OTP pour suppression.
    Le numéro libéré doit pouvoir servir à créer un NOUVEAU compte.
    """
    phone = "+25779333444"
    user = User(
        name="Client Sans Pass",
        phone=phone,
        hashed_password=None,
        role=UserRole.CLIENT,
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    # Stocke un OTP dans Redis
    await save_otp(phone, "654321")

    headers = auth(user)
    payload = {
        "confirm": "SUPPRIMER",
        "otp": "654321",
    }
    resp = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json=payload)
    assert resp.status_code == 200

    # Vérifier que le compte est anonymisé et phone == None
    await db_session.refresh(user)
    assert user.phone is None
    assert user.is_active is False
    assert user.deleted_at is not None

    # Critère d'acceptation : Le téléphone libéré peut servir à créer un nouveau compte
    auth_service = AuthService(db_session)
    new_user = await auth_service._get_or_create_user_by_phone(phone)
    assert new_user.id != user.id
    assert new_user.phone == phone
    assert new_user.is_active is True


# ── 3. Garde-fou confirm absent ou incorrect (400) ────────────────────────────

@pytest.mark.asyncio
async def test_suppression_confirm_absent_ou_invalide_renvoie_400(api, db_session):
    """L'absence de 'confirm' ou une confirmation erronée renvoie 400."""
    user = User(
        email="test.confirm@tonde.bi",
        hashed_password=hash_password("Pass1234"),
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    headers = auth(user)

    # 1. confirm absent
    resp1 = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json={"password": "Pass1234"})
    assert resp1.status_code == 400
    assert resp1.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"

    # 2. confirm incorrect (minuscules ou mot différent)
    resp2 = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json={"confirm": "supprimer", "password": "Pass1234"})
    assert resp2.status_code == 400
    assert resp2.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"


# ── 4. Mot de passe faux (401) ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_suppression_mot_de_passe_faux_renvoie_401(api, db_session):
    """Un mauvais mot de passe est rejeté avec 401."""
    user = User(
        email="test.badpass@tonde.bi",
        hashed_password=hash_password("VraiMotDePasse1"),
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    headers = auth(user)
    payload = {
        "confirm": "SUPPRIMER",
        "password": "FauxMotDePasse2",
    }
    resp = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json=payload)
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "INVALID_PASSWORD"

    # Le compte reste actif
    await db_session.refresh(user)
    assert user.is_active is True


# ── 5. OTP manquant ou invalide ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_suppression_otp_invalide_renvoie_400(api, db_session):
    """Un compte par téléphone avec OTP manquant ou erroné est rejeté."""
    # Numéro unique par exécution : les compteurs OTP Redis vivent 5 minutes et
    # une clé partagée entre tests renverrait 429 au lieu de 400 selon l'ordre.
    phone = f"+25779{uuid.uuid4().hex[:8]}"
    user = User(
        phone=phone,
        hashed_password=None,
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    headers = auth(user)

    # 1. OTP absent
    resp1 = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json={"confirm": "SUPPRIMER"})
    assert resp1.status_code == 400
    assert resp1.json()["detail"]["code"] == "OTP_REQUIRED"

    # 2. OTP incorrect
    await save_otp(phone, "111111")
    resp2 = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json={"confirm": "SUPPRIMER", "otp": "999999"})
    assert resp2.status_code == 400
    assert resp2.json()["detail"]["code"] == "INVALID_OTP"


# ── 6. Ticket actif annulé et file cohérente ───────────────────────────────────

@pytest.mark.asyncio
async def test_suppression_annule_ticket_actif_et_maintient_file(api, db_session):
    """
    Le ticket actif de l'utilisateur doit être annulé proprement lors de la suppression.
    L'index partial unique de ticket actif est libéré, mais le ticket reste en base
    pour les statistiques de l'organisation.
    """
    user = User(
        email="ticket.actif@tonde.bi",
        hashed_password=hash_password("Pass1234"),
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()

    ticket = Ticket(
        org_id="org-test-1",
        agency_id="branch-test-1",
        service_id="service-test-1",
        user_id=user.id,
        number="A042",
        sequence=42,
        status=TicketStatus.WAITING,
        priority=TicketPriority.STANDARD,
    )
    db_session.add(ticket)
    await db_session.commit()

    headers = auth(user)
    resp = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json={"confirm": "SUPPRIMER", "password": "Pass1234"})
    assert resp.status_code == 200

    # Le ticket existe TOUJOURS en base (pas de CASCADE accidentelle)
    await db_session.refresh(ticket)
    assert ticket.user_id == user.id
    assert ticket.status == TicketStatus.CANCELLED


@pytest.mark.asyncio
@pytest.mark.parametrize("statut", [TicketStatus.CALLED, TicketStatus.TRANSFERRED])
async def test_suppression_annule_ticket_actif_quel_que_soit_son_statut(api, db_session, statut):
    """
    Tout statut de ACTIVE_STATUSES doit être ramené à CANCELLED par une
    transition autorisée. Un ticket CALLED ou TRANSFERRED laissé actif
    continuerait à bloquer la création d'un nouveau ticket (index partiel).
    """
    user = User(
        email=f"ticket-{statut.value}@tonde.bi",
        hashed_password=hash_password("Pass1234"),
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()

    ticket = Ticket(
        org_id="org-test-1",
        agency_id="branch-test-1",
        service_id="service-test-1",
        user_id=user.id,
        number=f"{statut.value[:2].upper()}-042",
        sequence=42,
        status=statut,
        priority=TicketPriority.STANDARD,
    )
    db_session.add(ticket)
    await db_session.commit()

    resp = await api.request(
        "DELETE", "/api/v1/auth/me",
        headers=auth(user),
        json={"confirm": "SUPPRIMER", "password": "Pass1234"},
    )
    assert resp.status_code == 200

    await db_session.refresh(ticket)
    assert ticket.status == TicketStatus.CANCELLED


def test_statuts_actifs_couvrent_tous_les_etats_non_terminaux():
    """
    La suppression ne doit oublier aucun statut actif : un ticket TRANSFERRED
    laissé tel quel continuerait à bloquer la création d'un nouveau ticket
    (index partiel `uq_tickets_active_per_user`).
    """
    from app.services.ticket_service import ACTIVE_STATUSES
    from app.models.ticket import ALLOWED_TRANSITIONS

    terminaux = {s for s, sorties in ALLOWED_TRANSITIONS.items() if not sorties}
    assert set(ACTIVE_STATUSES) == set(ALLOWED_TRANSITIONS) - terminaux


# ── 7. Connexion impossible après suppression ─────────────────────────────────

@pytest.mark.asyncio
async def test_connexion_impossible_apres_suppression(api, db_session):
    """
    Après suppression, toute tentative de connexion doit échouer avec un code métier
    explicite ('ACCOUNT_DELETED'), et NON 'INVALID_CREDENTIALS' ni une erreur 500.
    """
    raw_email = "connexion.refusee@tonde.bi"
    user = User(
        email=raw_email,
        hashed_password=hash_password("MonPassSecurise1"),
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()

    # Création d'une session et d'un refresh token
    auth_service = AuthService(db_session)
    auth_resp = await auth_service._create_auth_response(user)
    await auth_service._persist_refresh_token(user.id, auth_resp.refresh_token)
    await db_session.commit()

    headers = auth(user)
    resp = await api.request("DELETE", "/api/v1/auth/me", headers=headers, json={"confirm": "SUPPRIMER", "password": "MonPassSecurise1"})
    assert resp.status_code == 200

    # 1. Tentative de login avec l'email et le mot de passe
    login_resp = await api.post(
        "/api/v1/auth/login",
        json={"email": raw_email, "password": "MonPassSecurise1"},
    )
    assert login_resp.status_code == 403
    assert login_resp.json()["detail"]["code"] == "ACCOUNT_DELETED"
    assert "Ce compte a été supprimé" in login_resp.json()["detail"]["message"]

    # 2. Tentative de renouvellement du refresh token
    refresh_resp = await api.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": auth_resp.refresh_token},
    )
    assert refresh_resp.status_code == 403
    assert refresh_resp.json()["detail"]["code"] == "ACCOUNT_DELETED"

    # 3. Requête authentifiée avec l'ancien access token
    me_resp = await api.get("/api/v1/auth/me", headers=headers)
    assert me_resp.status_code == 401
    assert me_resp.json()["detail"]["code"] == "ACCOUNT_DELETED"


# ── 8. Export de données personnelles ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_export_donnees_personnelles_isole_et_sans_secrets(api, db_session):
    """
    GET /api/v1/auth/me/export :
    - Retourne le profil, tickets, retours et compte de notifications ;
    - N'inclut aucun mot de passe, hash, fcm_token ni donnée d'un autre utilisateur.
    """
    user1 = User(
        name="Alice Export",
        email="alice@tonde.bi",
        phone="+25779888999",
        hashed_password=hash_password("SuperSecret"),
        role=UserRole.CLIENT,
        language="rn",
        is_active=True,
    )
    user2 = User(
        name="Bob Autre",
        email="bob@tonde.bi",
        phone="+25779000111",
        role=UserRole.CLIENT,
        is_active=True,
    )
    db_session.add_all([user1, user2])
    await db_session.flush()

    # Tickets
    t1 = Ticket(
        org_id="org-1", agency_id="b-1", service_id="s-1",
        user_id=user1.id, number="A001", sequence=1, status=TicketStatus.DONE, priority=TicketPriority.STANDARD,
    )
    t2 = Ticket(
        org_id="org-1", agency_id="b-1", service_id="s-1",
        user_id=user2.id, number="B002", sequence=2, status=TicketStatus.WAITING, priority=TicketPriority.VIP,
    )
    db_session.add_all([t1, t2])

    # Retours (Feedback)
    f1 = Feedback(
        user_id=user1.id, org_id="org-1", ticket_id=t1.id,
        category=FeedbackCategory.REVIEW, rating=5, message="Très bon accueil",
        status=FeedbackStatus.RESOLVED,
    )
    f2 = Feedback(
        user_id=user2.id, org_id="org-1", ticket_id=t2.id,
        category=FeedbackCategory.BUG, message="Problème d'affichage",
        status=FeedbackStatus.RECEIVED,
    )
    db_session.add_all([f1, f2])

    # Notifications
    n1 = Notification(
        org_id="org-1", user_id=user1.id, ticket_id=t1.id,
        channel=NotificationChannel.SMS, body="Votre ticket A001 est appelé",
        status=NotificationStatus.SENT,
    )
    n2 = Notification(
        org_id="org-1", user_id=user2.id, ticket_id=t2.id,
        channel=NotificationChannel.SMS, body="Votre ticket B002 est appelé",
        status=NotificationStatus.SENT,
    )
    db_session.add_all([n1, n2])
    await db_session.commit()

    resp = await api.get("/api/v1/auth/me/export", headers=auth(user1))
    assert resp.status_code == 200
    res_data = resp.json()["data"]

    # 1. Profil
    profile = res_data["profile"]
    assert profile["id"] == user1.id
    assert profile["name"] == "Alice Export"
    assert profile["email"] == "alice@tonde.bi"
    assert profile["phone"] == "+25779888999"
    assert profile["language"] == "rn"
    # Aucun secret
    assert "password" not in profile
    assert "hashed_password" not in profile
    assert "fcm_token" not in profile

    # 2. Tickets (strictement ceux d'Alice)
    tickets = res_data["tickets"]
    assert len(tickets) == 1
    assert tickets[0]["number"] == "A001"
    assert tickets[0]["status"] == "done"

    # 3. Feedbacks (strictement ceux d'Alice)
    feedbacks = res_data["feedbacks"]
    assert len(feedbacks) == 1
    assert feedbacks[0]["message"] == "Très bon accueil"
    assert feedbacks[0]["rating"] == 5

    # 4. Nombre de notifications (strictement Alice)
    assert res_data["notifications_count"] == 1


# ── 9. Migration 024 réversible ───────────────────────────────────────────────

def test_migration_024_reversible():
    """
    Vérifie qu'Alembic génère correctement l'upgrade et le downgrade
    pour la migration 024 (satisfait la règle 4 du document de collaboration).
    """
    from io import StringIO
    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", "postgresql://u:p@localhost/db")

    # Test upgrade SQL
    buf_up = StringIO()
    cfg.output_buffer = buf_up
    command.upgrade(cfg, "023_user_devices:024_user_account_deletion", sql=True)
    sql_up = buf_up.getvalue()
    assert "deleted_at" in sql_up
    assert "deleted_email_hash" in sql_up
    assert "ix_users_deleted_email_hash" in sql_up

    # Test downgrade SQL
    buf_down = StringIO()
    cfg.output_buffer = buf_down
    command.downgrade(cfg, "024_user_account_deletion:023_user_devices", sql=True)
    sql_down = buf_down.getvalue()
    assert "DROP INDEX" in sql_down
    assert "DROP COLUMN" in sql_down
