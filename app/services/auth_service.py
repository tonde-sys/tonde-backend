"""
Service d'authentification — toute la logique de connexion/inscription.

Flux principal :
  1. register_phone(phone) → envoie OTP SMS
  2. verify_otp(phone, otp) → retourne JWT

Flux secondaire :
  - register_email / login_email pour les agents et admins
  - refresh_token pour renouveler l'access token
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timezone, timedelta
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select, update
from fastapi import HTTPException, status

from app.models.audit_log import AuditLog, AuditAction
from app.models.user import User
from app.models.user_device import UserDevice
from app.models.employee import Employee, EmployeeStatus
from app.models.refresh_token import RefreshToken
from app.services.audit_service import AuditService
from app.core.security import (
    hash_password, verify_password,
    create_access_token, create_refresh_token,
    generate_otp, verify_token, DEV_OTP,
)
from app.core.redis import (
    save_otp, get_otp, delete_otp,
    increment_otp_attempts, _hash_otp,
    is_phone_blocked, block_phone,
    increment_register_attempts, PHONE_REGISTER_MAX, PHONE_BLOCK_SECONDS,
    get_login_block, register_login_failure, clear_login_failures,
    LOGIN_MAX_ATTEMPTS,
    save_password_reset_token, get_password_reset_user,
    consume_password_reset_token, invalidate_password_reset_tokens,
)
from app.core.config import settings
from app.services.email_gateway import EmailDeliveryError, send_password_reset_email
from app.services.sms_gateway import SmsDeliveryError, send_sms
from app.schemas.auth import (
    RegisterPhoneRequest, VerifyOtpRequest,
    RegisterEmailRequest, LoginEmailRequest,
    AuthResponse, UserInToken, RefreshResponse, MembershipInfo,
    DeleteAccountRequest,
)

logger = logging.getLogger(__name__)


def _deleted_email_hmac(email: str) -> str:
    """
    Empreinte d'un email supprimé, calculée avec le secret serveur.

    Un SHA-256 nu ne suffit pas : les emails ont un espace de recherche petit
    et sont testables par dictionnaire. Le HMAC empêche de retrouver l'adresse
    à partir de la colonne si la base est compromise. Le préfixe distingue le
    nouveau format des anciens hashes SHA-256 déjà stockés.
    """
    digest = hmac.new(
        settings.JWT_SECRET_KEY.encode(),
        email.lower().strip().encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"hmac:{digest}"


def _deleted_email_candidates(email: str) -> list[str]:
    """Formats acceptés à la lecture : HMAC courant + SHA-256 historique."""
    return [
        _deleted_email_hmac(email),
        hashlib.sha256(email.lower().strip().encode()).hexdigest(),
    ]


class AuthService:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ── Étape 1 : Inscription par téléphone ───────────────────────────────────
    async def register_phone(self, data: RegisterPhoneRequest) -> dict:
        """
        L'utilisateur entre son numéro → reçoit un OTP par SMS.

        Protections :
          - Max 3 demandes SMS par numéro par minute (anti-spam SMS)
          - Numéro bloqué si trop d'échecs OTP précédents

        En développement (ENVIRONMENT=development) :
          - L'OTP est toujours 123456
          - Aucun SMS n'est envoyé

        Returns:
            Dict avec success, message, expires_in_seconds
            En développement : inclut dev_otp pour les tests

        Raises:
            HTTPException 429: Trop de demandes SMS ou numéro bloqué
        """
        phone = data.phone

        # Couche 1 — Numéro bloqué suite à trop d'échecs OTP ?
        blocked, seconds_left = await is_phone_blocked(phone)
        if blocked:
            minutes_left = (seconds_left + 59) // 60
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "PHONE_BLOCKED",
                    "message": (
                        f"Ce numéro est temporairement bloqué suite à trop de tentatives incorrectes. "
                        f"Réessayez dans {minutes_left} minute(s)."
                    ),
                    "retry_after_seconds": seconds_left,
                },
            )

        # Couche 2 — Trop de demandes de SMS sur ce numéro ?
        sms_count = await increment_register_attempts(phone)
        if sms_count > PHONE_REGISTER_MAX:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "SMS_RATE_LIMIT",
                    "message": (
                        f"Trop de demandes de code pour ce numéro. "
                        f"Vous pouvez demander au maximum {PHONE_REGISTER_MAX} codes par minute. "
                        f"Attendez avant de réessayer."
                    ),
                    "retry_after_seconds": 60,
                },
            )

        # Générer l'OTP
        otp = DEV_OTP if settings.is_development else generate_otp()

        # Stocker dans Redis avec TTL (réinitialise aussi le compteur d'échecs)
        await save_otp(phone, otp)

        # Envoyer le SMS
        await self._send_otp_sms(phone, otp)

        response: dict = {
            "success": True,
            "message": "Code OTP envoyé par SMS",
            "otp_sent": True,
            "expires_in_seconds": settings.OTP_EXPIRE_MINUTES * 60,
        }

        # Exposer l'OTP UNIQUEMENT en développement local
        # Ne jamais exposer en staging ou production
        if settings.ENVIRONMENT == "development":
            response["dev_otp"] = otp
            logger.debug(f"[DEV] OTP pour {phone}: {otp}")

        return response

    # ── Étape 2 : Vérification OTP ────────────────────────────────────────────
    async def verify_otp(self, data: VerifyOtpRequest) -> AuthResponse:
        """
        Vérifie l'OTP et retourne les tokens JWT.
        Crée automatiquement le compte si c'est le premier login.

        Protections :
          - Numéro bloqué si déjà trop d'échecs → 429 immédiat
          - Max OTP_MAX_ATTEMPTS tentatives par code (défaut 5)
          - Blocage 15 min du numéro après épuisement des tentatives

        Args:
            data: phone + otp saisi par l'utilisateur

        Returns:
            AuthResponse avec access_token, refresh_token, user

        Raises:
            HTTPException 400: OTP expiré ou invalide
            HTTPException 429: Numéro bloqué ou trop de tentatives
        """
        phone = data.phone
        otp = data.otp

        # Couche 1 — Numéro déjà bloqué ?
        blocked, seconds_left = await is_phone_blocked(phone)
        if blocked:
            minutes_left = (seconds_left + 59) // 60
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "PHONE_BLOCKED",
                    "message": (
                        f"Ce numéro est temporairement bloqué suite à trop de tentatives incorrectes. "
                        f"Réessayez dans {minutes_left} minute(s)."
                    ),
                    "retry_after_seconds": seconds_left,
                },
            )

        # Couche 2 — OTP existe encore dans Redis ?
        stored_otp = await get_otp(phone)
        if not stored_otp:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "OTP_EXPIRED",
                    "message": "Le code OTP a expiré. Demandez un nouveau code en renvoyant votre numéro.",
                },
            )

        # Couche 3 — Incrémenter et vérifier le compteur de tentatives
        attempts = await increment_otp_attempts(phone)
        if attempts > settings.OTP_MAX_ATTEMPTS:
            # Épuisement total → bloquer le numéro 15 minutes
            await block_phone(phone)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "PHONE_BLOCKED",
                    "message": (
                        "Trop de tentatives incorrectes. "
                        "Ce numéro est bloqué pendant 15 minutes. "
                        "Si vous n'avez pas demandé ce code, ignorez ce message."
                    ),
                    "retry_after_seconds": PHONE_BLOCK_SECONDS,
                },
            )

        # Couche 4 — Comparer les hash SHA-256 (jamais les valeurs en clair)
        if _hash_otp(otp) != stored_otp:
            remaining = settings.OTP_MAX_ATTEMPTS - attempts
            if remaining > 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "INVALID_OTP",
                        "message": (
                            f"Code incorrect. Il vous reste {remaining} tentative(s) "
                            f"avant le blocage temporaire du numéro."
                        ),
                        "attempts_remaining": remaining,
                    },
                )
            else:
                # Dernière tentative épuisée → bloquer maintenant
                await block_phone(phone)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail={
                        "code": "PHONE_BLOCKED",
                        "message": (
                            "Code incorrect. Vous avez épuisé toutes vos tentatives. "
                            "Ce numéro est bloqué pendant 15 minutes."
                        ),
                        "retry_after_seconds": PHONE_BLOCK_SECONDS,
                    },
                )

        # OTP correct → supprimer de Redis
        await delete_otp(phone)

        # Chercher ou créer l'utilisateur
        user = await self._get_or_create_user_by_phone(phone)
        user.is_verified = True
        user.last_login = datetime.now(timezone.utc)
        await self.db.flush()

        # Créer la réponse avec tokens
        access_token = create_access_token(user.id)
        refresh_token_str = create_refresh_token(user.id)

        # Persister le refresh token en DB
        await self._persist_refresh_token(
            user_id=user.id,
            token=refresh_token_str,
            device_id=data.device_id if hasattr(data, "device_id") else None,
        )
        await self.db.commit()
        await self.db.refresh(user)

        logger.info(f"Connexion réussie par OTP: {phone} | user_id={user.id}")

        return AuthResponse(
            access_token=access_token,
            refresh_token=refresh_token_str,
            user=await self.build_user_token(user),
        )

    # ── Inscription par email ─────────────────────────────────────────────────
    async def register_email(self, data: RegisterEmailRequest) -> AuthResponse:
        """
        Inscription directe par email/mot de passe.
        Utilisé principalement par les agents et admins.
        """
        result = await self.db.execute(
            select(User).where(User.email == data.email)
        )
        if result.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "EMAIL_EXISTS", "message": "Cet email est déjà utilisé"},
            )

        user = User(
            email=data.email,
            name=data.name,
            hashed_password=hash_password(data.password),
            is_verified=True,
        )
        self.db.add(user)
        await self.db.flush()

        # Persister le refresh token
        auth_response = await self._create_auth_response(user, device_id=data.device_id if hasattr(data, "device_id") else None)
        await self._persist_refresh_token(user_id=user.id, token=auth_response.refresh_token)
        await self.db.commit()
        await self.db.refresh(user)

        logger.info(f"Nouveau compte email: {data.email} | user_id={user.id}")

        return auth_response

    # ── Connexion par email ───────────────────────────────────────────────────
    async def login_email(
        self,
        data: LoginEmailRequest,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> AuthResponse:
        """
        Connexion email + mot de passe.

        Deux protections distinctes s'appliquent :
          - le rate limit du routeur, indexé sur l'IP (10/minute) ;
          - le verrouillage par COMPTE ci-dessous, indexé sur l'email.

        Sans la seconde, un attaquant disposant de plusieurs IP contourne la
        première : 100 IP × 10 tentatives = 1 000 essais par minute sur le même
        compte. Les comptes staff (agent, admin_org) sont précisément la cible.

        Redis indisponible = pas de verrouillage, mais la connexion reste
        possible : couper l'accès de toute une agence parce que le cache est
        tombé serait pire que le risque couvert.

        Chaque tentative est journalisée dans `audit_logs` (constat P3-17) :
        « qui s'est connecté, quand, depuis où » doit être une requête, pas une
        reconstitution à partir des logs applicatifs — qui ne sont ni immuables
        ni interrogeables.

        Args:
            data: Email + mot de passe
            ip: Adresse IP de l'appelant (X-Forwarded-For compris)
            user_agent: En-tête User-Agent, tronqué

        Raises:
            HTTPException 429: Compte temporairement bloqué
            HTTPException 401: Credentials invalides
            HTTPException 403: Compte désactivé
        """
        email = str(data.email)
        try:
            await self._assert_login_not_blocked(email)
        except HTTPException:
            await self._audit_login(
                action=AuditAction.LOGIN_BLOCKED,
                email=email, ip=ip, user_agent=user_agent,
                reason="account_locked",
            )
            raise

        result = await self.db.execute(
            select(User).where(User.email == data.email)
        )
        user = result.scalar_one_or_none()

        if user is None:
            # Vérifier si cet email appartenait à un compte supprimé (anonymisé)
            # afin de répondre avec un code métier explicite (Lot 1)
            deleted_result = await self.db.execute(
                select(User).where(
                    User.deleted_email_hash.in_(_deleted_email_candidates(email)),
                    User.deleted_at.is_not(None),
                )
            )
            deleted_user = deleted_result.scalar_one_or_none()
            if deleted_user:
                await self._audit_login(
                    action=AuditAction.LOGIN_FAILED,
                    email=email, ip=ip, user_agent=user_agent,
                    user=deleted_user,
                    reason="account_deleted",
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "ACCOUNT_DELETED", "message": "Ce compte a été supprimé"},
                )

        if not user or not verify_password(data.password, user.hashed_password or ""):
            await self._record_login_failure(email)
            await self._audit_login(
                action=AuditAction.LOGIN_FAILED,
                email=email, ip=ip, user_agent=user_agent,
                user=user,
                reason="unknown_account" if user is None else "bad_password",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "INVALID_CREDENTIALS", "message": "Email ou mot de passe incorrect"},
            )

        if not user.is_active:
            reason = "account_deleted" if user.deleted_at is not None else "account_disabled"
            code = "ACCOUNT_DELETED" if user.deleted_at is not None else "ACCOUNT_DISABLED"
            msg = "Ce compte a été supprimé" if user.deleted_at is not None else "Ce compte est désactivé"
            await self._audit_login(
                action=AuditAction.LOGIN_FAILED,
                email=email, ip=ip, user_agent=user_agent,
                user=user,
                reason=reason,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": code, "message": msg},
            )

        await self._clear_login_failures(email)

        user.last_login = datetime.now(timezone.utc)
        await self.db.flush()

        # Persister le refresh token
        auth_response = await self._create_auth_response(user, device_id=data.device_id if hasattr(data, "device_id") else None)
        await self._persist_refresh_token(user_id=user.id, token=auth_response.refresh_token)

        # commit=False : la ligne d'audit fait partie de la MÊME transaction que
        # `last_login` et le refresh token. Une connexion réussie sans trace, ou
        # une trace sans connexion, serait un journal faux.
        await self._audit_login(
            action=AuditAction.LOGIN_SUCCEEDED,
            email=email, ip=ip, user_agent=user_agent,
            user=user,
            commit=False,
        )
        await self.db.commit()

        logger.info(f"Connexion email: {data.email} | user_id={user.id}")

        return auth_response

    async def _audit_login(
        self,
        *,
        action: str,
        email: str,
        ip: str | None,
        user_agent: str | None,
        user: User | None = None,
        reason: str | None = None,
        commit: bool = True,
    ) -> None:
        """
        Journalise une tentative de connexion. **Ne lève jamais.**

        Une panne du journal d'audit ne doit pas empêcher un agent de se
        connecter et donc de servir des clients : le journal est une exigence de
        conformité, pas une dépendance du chemin critique. L'échec est tracé dans
        les logs applicatifs, avec le niveau ERROR pour être alertable.
        """
        extra: dict[str, Any] = {"email": email, "ip": ip, "user_agent": user_agent}
        if reason:
            extra["reason"] = reason
        try:
            await AuditService(self.db).log(
                org_id=user.org_id if user else None,
                action=action,
                actor_id=user.id if user else None,
                actor_role=user.role.value if user else None,
                target_type="session",
                extra=extra,
                commit=commit,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Journal d'audit indisponible pour {action} ({email}) : {exc}")
            # La session peut être inutilisable après l'échec : on la remet en
            # état pour que la connexion puisse aboutir malgré tout.
            if commit:
                try:
                    await self.db.rollback()
                except Exception:  # noqa: BLE001
                    pass

    # ── Verrouillage par compte — helpers ─────────────────────────────────────
    async def _assert_login_not_blocked(self, email: str) -> None:
        """
        Refuse la tentative avant même de vérifier le mot de passe.

        Vérifier d'abord évite de payer le coût du bcrypt sur une tentative
        vouée à l'échec, et empêche l'attaquant de distinguer « mot de passe
        faux » de « compte bloqué » par le temps de réponse.
        """
        try:
            remaining = await get_login_block(email)
        except Exception as exc:
            logger.warning(f"Verrouillage de connexion indisponible (Redis) pour {email} : {exc}")
            return
        if remaining > 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "ACCOUNT_LOCKED",
                    "message": (
                        f"Trop de tentatives échouées. Réessayez dans {remaining} seconde(s)."
                    ),
                    "retry_after_seconds": remaining,
                },
                headers={"Retry-After": str(remaining)},
            )

    async def _record_login_failure(self, email: str) -> None:
        """Comptabilise l'échec et signale au client combien d'essais restent."""
        try:
            attempts, blocked_for = await register_login_failure(email)
        except Exception as exc:
            logger.warning(f"Compteur d'échecs de connexion indisponible (Redis) pour {email} : {exc}")
            return
        if blocked_for > 0:
            logger.warning(f"[SECURITY] Blocage de {blocked_for}s activé pour {email}")
        elif attempts == LOGIN_MAX_ATTEMPTS - 1:
            logger.info(f"[SECURITY] Dernier essai avant blocage pour {email}")

    async def _clear_login_failures(self, email: str) -> None:
        try:
            await clear_login_failures(email)
        except Exception as exc:
            logger.warning(f"Compteur d'échecs de connexion non remis à zéro (Redis) pour {email} : {exc}")

    # ── Changement de mot de passe ────────────────────────────────────────────
    async def change_password(
        self,
        user: User,
        current_password: str,
        new_password: str,
    ) -> dict:
        """
        Change le mot de passe de l'utilisateur connecté.

        Pourquoi cette méthode existe : avant elle, le seul moyen de changer un
        mot de passe était de relancer le bootstrap avec `--reset-passwords`
        depuis un shell Render. Un agent ne pouvait donc pas changer le mot de
        passe transmis à la main par son administrateur — inacceptable dès lors
        qu'une organisation tierce reçoit des comptes.

        Sécurité :
          - l'ancien mot de passe est exigé (un access token volé ne suffit pas) ;
          - toutes les sessions sont révoquées (un mot de passe changé doit
            invalider les refresh tokens émis avant le changement) ;
          - le compteur d'échecs de connexion est remis à zéro.

        Raises:
            HTTPException 400: Ancien mot de passe faux, ou nouveau identique
            HTTPException 409: Compte sans mot de passe (inscription par OTP)
        """
        if not user.hashed_password:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "PASSWORD_NOT_SET",
                    "message": (
                        "Ce compte n'a pas de mot de passe (inscription par SMS). "
                        "Aucun mot de passe à modifier."
                    ),
                },
            )

        if not verify_password(current_password, user.hashed_password):
            logger.warning(f"Changement de mot de passe refusé (ancien incorrect) : user_id={user.id}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_CURRENT_PASSWORD",
                    "message": "Le mot de passe actuel est incorrect",
                },
            )

        if verify_password(new_password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "PASSWORD_UNCHANGED",
                    "message": "Le nouveau mot de passe doit être différent de l'actuel",
                },
            )

        user.hashed_password = hash_password(new_password)
        await self.db.flush()

        revoked = await self._revoke_all_sessions(user.id)
        await self.db.commit()

        if user.email:
            await self._clear_login_failures(str(user.email))

        logger.info(f"Mot de passe changé : user_id={user.id} | {revoked} session(s) révoquée(s)")

        return {
            "success": True,
            "message": (
                "Mot de passe modifié. Toutes vos sessions ont été fermées, "
                "reconnectez-vous avec le nouveau mot de passe."
            ),
            "revoked_sessions": revoked,
        }

    # ── Mot de passe oublié ───────────────────────────────────────────────────

    async def request_password_reset(
        self,
        email: str,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict:
        """
        Envoie un lien de réinitialisation si le compte existe.

        **Réponse identique dans tous les cas.** Un endpoint qui répondrait
        « compte inconnu » transformerait le formulaire en outil d'énumération
        des comptes d'une banque — et les emails staff suivent un motif
        devinable (prenom.nom@banque.bi). On répond donc toujours la même chose,
        avec un délai comparable.

        Un compte sans mot de passe (inscription par OTP) reçoit lui aussi la
        même réponse, mais aucun email : il n'y a rien à réinitialiser, et le
        lui dire révélerait son mode d'inscription.

        Args:
            email: Adresse saisie dans le formulaire
            ip: Adresse IP de l'appelant
            user_agent: User-Agent, tronqué

        Returns:
            Toujours {"success": True, "message": …}
        """
        normalized = email.strip().lower()
        result = await self.db.execute(select(User).where(User.email == normalized))
        user = result.scalar_one_or_none()

        if user is None or not user.is_active or not user.hashed_password:
            logger.info(
                f"Réinitialisation demandée pour un compte inexistant/inutilisable ({normalized}) "
                "— réponse neutre renvoyée"
            )
            await self._audit_login(
                action=AuditAction.PASSWORD_RESET_REQUESTED,
                email=normalized, ip=ip, user_agent=user_agent,
                user=None,
                reason="no_deliverable_account",
            )
            return self._neutral_reset_response()

        token = secrets.token_urlsafe(32)
        ttl_seconds = settings.PASSWORD_RESET_TTL_MINUTES * 60
        await save_password_reset_token(user.id, token, ttl_seconds)

        link = f"{settings.PASSWORD_RESET_URL}?token={token}"
        try:
            await send_password_reset_email(
                user.email, user.name or "cher utilisateur", link,
                settings.PASSWORD_RESET_TTL_MINUTES,
            )
        except EmailDeliveryError as exc:
            # L'utilisateur ne doit pas apprendre que l'envoi a échoué (cela
            # confirmerait l'existence du compte) : on journalise et on répond
            # la même chose. L'exploitant, lui, voit l'erreur.
            logger.error(f"Email de réinitialisation non envoyé pour {normalized} : {exc}")

        await self._audit_login(
            action=AuditAction.PASSWORD_RESET_REQUESTED,
            email=normalized, ip=ip, user_agent=user_agent,
            user=user,
        )
        return self._neutral_reset_response()

    @staticmethod
    def _neutral_reset_response() -> dict:
        """Réponse unique de `forgot-password` — aucune information exploitable."""
        return {
            "success": True,
            "message": (
                "Si un compte existe pour cette adresse, un lien de réinitialisation "
                "vient d'être envoyé. Pensez à vérifier vos indésirables."
            ),
        }

    async def reset_password(
        self,
        token: str,
        new_password: str,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict:
        """
        Réinitialise le mot de passe à partir d'un jeton reçu par email.

        Le jeton est à usage unique et expirant (Redis). Après succès :
          - toutes les sessions sont révoquées (un lien intercepté ne doit pas
            laisser l'attaquant connecté) ;
          - le compteur d'échecs de connexion est remis à zéro ;
          - les autres jetons de l'utilisateur sont invalidés.

        Raises:
            HTTPException 400: Jeton invalide ou expiré
            HTTPException 409: Compte sans mot de passe (inscription par OTP)
        """
        user_id = await get_password_reset_user(token)
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_RESET_TOKEN",
                    "message": (
                        "Ce lien de réinitialisation est invalide ou expiré. "
                        "Demandez-en un nouveau."
                    ),
                },
            )

        user = (
            await self.db.execute(select(User).where(User.id == user_id))
        ).scalar_one_or_none()
        if user is None or not user.is_active:
            # Compte supprimé ou désactivé entre-temps : le jeton ne doit pas
            # ressusciter un accès.
            await consume_password_reset_token(token, user_id)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_RESET_TOKEN",
                    "message": "Ce lien de réinitialisation n'est plus valable.",
                },
            )

        if not user.hashed_password:
            await consume_password_reset_token(token, user_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "PASSWORD_NOT_SET",
                    "message": "Ce compte n'utilise pas de mot de passe (inscription par SMS).",
                },
            )

        user.hashed_password = hash_password(new_password)
        await self.db.flush()
        revoked = await self._revoke_all_sessions(user.id)
        await self.db.commit()

        # Le jeton est consommé APRÈS le commit : si la base échoue, le lien
        # reste utilisable et l'utilisateur peut réessayer.
        await consume_password_reset_token(token, user_id)
        await invalidate_password_reset_tokens(user.id)

        if user.email:
            await self._clear_login_failures(str(user.email))

        await self._audit_login(
            action=AuditAction.PASSWORD_RESET,
            email=user.email or "",
            ip=ip, user_agent=user_agent,
            user=user,
        )

        logger.info(
            f"Mot de passe réinitialisé par lien : user_id={user.id} | "
            f"{revoked} session(s) révoquée(s)"
        )
        return {
            "success": True,
            "message": "Mot de passe réinitialisé. Connectez-vous avec le nouveau.",
            "revoked_sessions": revoked,
        }

    async def _revoke_all_sessions(self, user_id: str) -> int:
        """Révoque les refresh tokens actifs sans committer (l'appelant décide)."""
        result = await self.db.execute(
            select(RefreshToken).where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
        )
        tokens = result.scalars().all()
        now = datetime.now(timezone.utc)
        for token in tokens:
            token.revoked_at = now
        return len(tokens)

    # ── Refresh Token avec rotation ───────────────────────────────────────────
    async def refresh_token(self, refresh_token_str: str) -> RefreshResponse:
        """
        Rotation sécurisée du refresh token.

        - Vérifie la signature JWT
        - Vérifie que le token existe en DB et n'est pas révoqué
        - Révoque l'ancien token
        - Émet un nouveau token et le persiste en DB

        Args:
            refresh_token_str: Le refresh token JWT envoyé par le client

        Returns:
            RefreshResponse avec access_token et refresh_token renouvelés

        Raises:
            HTTPException 401: Token invalide, expiré, révoqué ou user inactif
        """
        user_id = verify_token(refresh_token_str, token_type="refresh")
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "INVALID_REFRESH_TOKEN", "message": "Token de rafraîchissement invalide ou expiré"},
            )

        # Si le compte a été supprimé, lever immédiatement ACCOUNT_DELETED plutôt que TOKEN_REVOKED
        res_u = await self.db.execute(select(User).where(User.id == user_id))
        user_opt = res_u.scalar_one_or_none()
        if user_opt and user_opt.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "ACCOUNT_DELETED", "message": "Ce compte a été supprimé"},
            )

        # Vérifier en DB que le token n'est pas révoqué
        token_hash = hashlib.sha256(refresh_token_str.encode()).hexdigest()
        result = await self.db.execute(
            select(RefreshToken).where(
                RefreshToken.token_hash == token_hash,
                RefreshToken.revoked_at.is_(None),
            )
        )
        stored_token = result.scalar_one_or_none()
        if not stored_token or not stored_token.is_valid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "TOKEN_REVOKED", "message": "Cette session a été révoquée. Reconnectez-vous."},
            )

        # Vérifier que le user est toujours actif
        result = await self.db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if not user or not user.is_active:
            if user and user.deleted_at is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "ACCOUNT_DELETED", "message": "Ce compte a été supprimé"},
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "ACCOUNT_DISABLED", "message": "Ce compte a été désactivé"},
            )

        # Rotation : révoquer l'ancien token
        stored_token.revoked_at = datetime.now(timezone.utc)
        await self.db.flush()

        # Émettre et persister le nouveau token
        new_access_token = create_access_token(user.id)
        new_refresh_token = create_refresh_token(user.id)
        await self._persist_refresh_token(
            user_id=user.id,
            token=new_refresh_token,
            device_id=stored_token.device_id,
        )
        await self.db.commit()

        logger.info(f"Rotation refresh token: user_id={user.id}")

        return RefreshResponse(
            access_token=new_access_token,
            refresh_token=new_refresh_token,
        )

    # ── Logout — révoquer la session courante ─────────────────────────────────
    async def logout(self, refresh_token_str: str) -> dict:
        """
        Révoque le refresh token fourni.
        N'affecte pas les autres sessions du même utilisateur.

        Args:
            refresh_token_str: Le refresh token à révoquer

        Returns:
            Dict success

        Raises:
            HTTPException 401: Token introuvable ou déjà révoqué
        """
        token_hash = hashlib.sha256(refresh_token_str.encode()).hexdigest()
        result = await self.db.execute(
            select(RefreshToken).where(
                RefreshToken.token_hash == token_hash,
                RefreshToken.revoked_at.is_(None),
            )
        )
        stored_token = result.scalar_one_or_none()
        if not stored_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "TOKEN_NOT_FOUND", "message": "Session introuvable ou déjà révoquée"},
            )

        stored_token.revoked_at = datetime.now(timezone.utc)
        await self.db.commit()

        logger.info(f"Logout: token révoqué pour user_id={stored_token.user_id}")
        return {"success": True, "message": "Déconnexion réussie"}

    # ── Logout All — révoquer toutes les sessions ──────────────────────────────
    async def logout_all(self, user_id: str) -> dict:
        """
        Révoque toutes les sessions actives de l'utilisateur.
        Utile en cas de compromission de compte ou déconnexion de tous les appareils.

        Args:
            user_id: ID de l'utilisateur dont révoquer toutes les sessions

        Returns:
            Dict avec le nombre de sessions révoquées
        """
        now = datetime.now(timezone.utc)
        result = await self.db.execute(
            select(RefreshToken).where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
        )
        active_tokens = result.scalars().all()
        count = len(active_tokens)

        for token in active_tokens:
            token.revoked_at = now

        await self.db.commit()

        logger.info(f"Logout all: {count} session(s) révoquée(s) pour user_id={user_id}")
        return {
            "success": True,
            "message": f"{count} session(s) révoquée(s). Tous vos appareils ont été déconnectés.",
            "revoked_count": count,
        }

    # ── Helpers privés ────────────────────────────────────────────────────────
    async def _get_or_create_user_by_phone(self, phone: str) -> User:
        """
        Retourne l'utilisateur existant ou en crée un nouveau.
        C'est le mécanisme d'inscription implicite de TONDE :
        la première connexion par OTP crée automatiquement le compte.
        """
        result = await self.db.execute(
            select(User).where(User.phone == phone)
        )
        user = result.scalar_one_or_none()

        if not user:
            user = User(phone=phone)
            self.db.add(user)
            await self.db.commit()
            await self.db.refresh(user)
            logger.info(f"Nouveau compte créé par OTP: {phone} | user_id={user.id}")

        return user

    async def get_memberships(self, user: User) -> list[MembershipInfo]:
        """
        Rattachements staff ACTIFS de l'utilisateur (org, branche, guichet, rôle).

        Permet au poste guichet de se configurer seul : sans ces informations, il
        fallait saisir l'organisation et le guichet à la main, et un agent pouvait
        choisir un guichet auquel il n'était pas affecté (COUNTER_NOT_ASSIGNED).

        Un utilisateur peut appartenir à plusieurs organisations : on renvoie une
        liste, le client choisit.

        Args:
            user: Utilisateur authentifié

        Returns:
            Liste (éventuellement vide pour un client) des rattachements actifs.
        """
        result = await self.db.execute(
            select(Employee).where(
                Employee.user_id == user.id,
                Employee.status == EmployeeStatus.ACTIVE,
            )
        )
        return [
            MembershipInfo(
                employee_id=employee.id,
                org_id=employee.org_id,
                branch_id=employee.agency_id,
                counter_id=employee.counter_id,
                role=employee.role.value,
                status=employee.status.value,
            )
            for employee in result.scalars().all()
        ]

    async def build_user_token(self, user: User) -> UserInToken:
        """Construit le profil exposé au client, rattachements inclus."""
        return UserInToken(
            id=user.id,
            name=user.name,
            phone=user.phone,
            email=user.email,
            role=user.role.value,
            language=user.language,
            is_verified=user.is_verified,
            org_id=user.org_id,
            memberships=await self.get_memberships(user),
        )

    async def _create_auth_response(self, user: User, device_id: str | None = None) -> AuthResponse:
        """Construit la réponse JWT standard après connexion réussie."""
        return AuthResponse(
            access_token=create_access_token(user.id),
            refresh_token=create_refresh_token(user.id),
            user=await self.build_user_token(user),
        )

    async def _persist_refresh_token(
        self,
        user_id: str,
        token: str,
        device_id: str | None = None,
        ip_address: str | None = None,
    ) -> RefreshToken:
        """
        Persiste le hash SHA-256 du refresh token en DB.

        Args:
            user_id: Propriétaire du token
            token: Le JWT brut (jamais stocké — seulement son hash)
            device_id: Identifiant du device pour le tracking multi-device
            ip_address: IP du client pour l'audit

        Returns:
            L'enregistrement RefreshToken créé
        """
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=settings.REFRESH_TOKEN_EXPIRE_DAYS
        )
        token_record = RefreshToken(
            user_id=user_id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            device_id=device_id,
            ip_address=ip_address,
            expires_at=expires_at,
        )
        self.db.add(token_record)
        return token_record

    async def _send_otp_sms(self, phone: str, otp: str) -> None:
        """
        Envoie l'OTP par SMS via la passerelle (httpx async, non bloquant).

        En développement, log seulement — aucun SMS envoyé.
        Si l'envoi échoue, l'OTP stocké est supprimé et une erreur 503 est renvoyée :
        répondre « code envoyé » alors que rien n'est parti laisserait l'utilisateur
        attendre un SMS qui n'arrivera jamais.

        Raises:
            HTTPException 503: La passerelle SMS n'a pas accepté le message
        """
        message = (
            f"TONDE: Votre code de vérification est {otp}. "
            f"Valide {settings.OTP_EXPIRE_MINUTES} minutes. "
            f"Ne le partagez jamais."
        )
        try:
            await send_sms(phone, message)
        except SmsDeliveryError as exc:
            logger.error(f"Échec envoi SMS OTP vers {phone}: {exc}")
            await delete_otp(phone)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "SMS_UNAVAILABLE",
                    "message": "Impossible d'envoyer le SMS pour le moment. Réessayez dans quelques instants.",
                },
            ) from exc

    # ── Profil ────────────────────────────────────────────────────────────────
    async def update_profile(self, user: User, name: str | None, language: str | None) -> User:
        """
        Met à jour le nom et/ou la langue de l'utilisateur connecté.

        Args:
            user: Utilisateur connecté
            name: Nouveau nom (None = inchangé)
            language: Nouvelle langue (None = inchangée)

        Returns:
            L'utilisateur mis à jour
        """
        if name is not None:
            user.name = name
        if language is not None:
            user.language = language
        await self.db.commit()
        await self.db.refresh(user)
        return user

    async def set_fcm_token(
        self,
        user: User,
        fcm_token: str | None,
        *,
        device_token: str | None = None,
        platform: str | None = None,
        device_model: str | None = None,
        app_version: str | None = None,
    ) -> None:
        """
        Enregistre (ou retire) un appareil de notification.

        Un jeton identifie UNE installation : s'il était associé à un autre
        compte (téléphone partagé, changement de compte), il est déplacé vers
        ce compte plutôt que dupliqué — les appels d'un utilisateur ne doivent
        jamais arriver chez un autre.

        Args:
            user: Utilisateur connecté
            fcm_token: Jeton à enregistrer, ou None pour désinscrire l'appareil
            device_token: Jeton à retirer lors d'une désinscription. Les clients
                antérieurs à B1bis ne l'envoient pas ; on retombe alors sur
                `users.fcm_token`, qui ne connaît qu'un appareil.
            platform: `android` / `ios`
            device_model: modèle ou version du système
            app_version: version de l'application
        """
        now = datetime.now(timezone.utc)

        if fcm_token:
            # Le jeton quitte l'ancien compte avant d'être rattaché au nouveau.
            await self.db.execute(
                delete(UserDevice).where(
                    UserDevice.token == fcm_token,
                    UserDevice.user_id != user.id,
                )
            )
            await self.db.execute(
                update(User)
                .where(User.fcm_token == fcm_token, User.id != user.id)
                .values(fcm_token=None)
            )

            device = (
                await self.db.execute(
                    select(UserDevice).where(UserDevice.token == fcm_token)
                )
            ).scalar_one_or_none()

            if device is None:
                self.db.add(
                    UserDevice(
                        user_id=user.id,
                        token=fcm_token,
                        platform=platform,
                        device_model=device_model,
                        app_version=app_version,
                    )
                )
            else:
                # Déjà connue : on rafraîchit ce que l'appareil nous dit de lui.
                device.user_id = user.id
                device.last_seen_at = now
                if platform:
                    device.platform = platform
                if device_model:
                    device.device_model = device_model
                if app_version:
                    device.app_version = app_version

            # Colonne historique : le dernier appareil enregistré. Les clients
            # qui ne lisent que `users.fcm_token` continuent de fonctionner.
            user.fcm_token = fcm_token
        else:
            token = device_token or user.fcm_token
            if token:
                await self.db.execute(
                    delete(UserDevice).where(
                        UserDevice.token == token,
                        UserDevice.user_id == user.id,
                    )
                )
            if user.fcm_token == token or token is None:
                user.fcm_token = None

        await self.db.commit()

    # ── Suppression et export de compte (Lot 1) ───────────────────────────────

    async def _verify_otp_for_phone(self, phone: str, otp: str) -> None:
        """
        Valide l'OTP d'un utilisateur par téléphone lors d'une action sensible.

        Protège contre les attaques par force brute (paliers de tentatives et blocage
        temporaire) et contre l'utilisation de codes périmés.
        """
        blocked, seconds_left = await is_phone_blocked(phone)
        if blocked:
            minutes_left = (seconds_left + 59) // 60
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "PHONE_BLOCKED",
                    "message": (
                        f"Ce numéro est temporairement bloqué suite à trop de tentatives incorrectes. "
                        f"Réessayez dans {minutes_left} minute(s)."
                    ),
                    "retry_after_seconds": seconds_left,
                },
            )

        stored_otp = await get_otp(phone)
        is_dev = settings.ENVIRONMENT == "development"

        # En développement, DEV_OTP (123456) est accepté par convention si aucun OTP n'est en cache
        if not stored_otp and not (is_dev and otp == DEV_OTP):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "OTP_EXPIRED",
                    "message": "Le code OTP a expiré ou n'a pas été demandé. Veuillez renvoyer une demande de code.",
                },
            )

        attempts = await increment_otp_attempts(phone)
        if attempts > settings.OTP_MAX_ATTEMPTS:
            await block_phone(phone)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "PHONE_BLOCKED",
                    "message": "Trop de tentatives incorrectes. Ce numéro est bloqué pendant 15 minutes.",
                    "retry_after_seconds": PHONE_BLOCK_SECONDS,
                },
            )

        otp_valid = False
        if is_dev and otp == DEV_OTP:
            otp_valid = True
        elif stored_otp and _hash_otp(otp) == stored_otp:
            otp_valid = True

        if not otp_valid:
            remaining = settings.OTP_MAX_ATTEMPTS - attempts
            if remaining > 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "INVALID_OTP",
                        "message": f"Code incorrect. Il vous reste {remaining} tentative(s).",
                        "attempts_remaining": remaining,
                    },
                )
            else:
                await block_phone(phone)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail={
                        "code": "PHONE_BLOCKED",
                        "message": "Code incorrect. Numéro bloqué pendant 15 minutes.",
                        "retry_after_seconds": PHONE_BLOCK_SECONDS,
                    },
                )

        await delete_otp(phone)

    async def delete_account(
        self,
        user: User,
        data: DeleteAccountRequest,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict:
        """
        Supprime le compte de l'utilisateur par anonymisation (Lot 1).

        Pourquoi l'anonymisation plutôt qu'un DELETE SQL :
        `tickets.user_id` porte une contrainte ForeignKey avec `ondelete="CASCADE"`.
        Une suppression brute de la ligne utilisateur entraînerait la disparition en
        cascade de tous ses tickets, faussant irrémédiablement l'historique d'accueil,
        les rapports d'affluence et les indicateurs de performance des agences
        (qui appartiennent à l'institution et non à l'individu).
        En anonymisant les champs personnels et en désactivant le compte, l'intégrité
        analytique de l'institution est préservée tout en respectant l'effacement RGPD.

        Pourquoi une seule transaction SQL :
        Si l'annulation de ticket, l'anonymisation du profil, le nettoyage des appareils
        ou la révocation des jetons échouait à mi-parcours, l'utilisateur se retrouverait
        dans un état incohérent (par exemple sans mot de passe mais avec ses appareils
        toujours notifiés, ou avec un ticket fantôme bloquant un guichet). Tout doit
        être validé ensemble ou annulé en bloc.
        """
        # Protection contre les clics accidentels ou appels non confirmés
        if not data.confirm or data.confirm != "SUPPRIMER":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "CONFIRMATION_REQUIRED",
                    "message": "Confirmation obligatoire : vous devez saisir exactement 'SUPPRIMER'.",
                },
            )

        # Authentification renforcée : exige le mot de passe si existant, sinon l'OTP par SMS
        if user.hashed_password:
            if not data.password:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "PASSWORD_REQUIRED",
                        "message": "Le mot de passe actuel est requis pour confirmer la suppression du compte.",
                    },
                )
            if not verify_password(data.password, user.hashed_password):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={
                        "code": "INVALID_PASSWORD",
                        "message": "Mot de passe incorrect.",
                    },
                )
        else:
            if not data.otp:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "OTP_REQUIRED",
                        "message": "Un code OTP est requis pour confirmer la suppression de ce compte.",
                    },
                )
            if not user.phone:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "NO_PHONE_ASSOCIATED",
                        "message": "Aucun numéro de téléphone n'est associé à ce compte pour la vérification OTP.",
                    },
                )
            await self._verify_otp_for_phone(user.phone, data.otp)

        # Annulation du ticket actif pour ne pas laisser un ticket orphelin dans la file Redis
        from app.models.ticket import Ticket, TicketStatus
        from app.services.ticket_service import TicketService, ACTIVE_STATUSES

        result = await self.db.execute(
            select(Ticket).where(
                Ticket.user_id == user.id,
                Ticket.status.in_(ACTIVE_STATUSES),
            )
        )
        # Un index unique partiel garantit normalement un seul ticket actif par
        # utilisateur, mais des données héritées peuvent violer l'invariant.
        # `scalar_one_or_none()` lèverait MultipleResultsFound et transformerait
        # la suppression en 500 : on traite donc explicitement chaque ligne.
        active_tickets = list(result.scalars().all())

        if active_tickets:
            ticket_service = TicketService(self.db)

            for ticket in active_tickets:
                # Chaque état actif doit rejoindre CANCELLED par une transition
                # autorisée par ALLOWED_TRANSITIONS (ticket.py). Une transition
                # interdite ferait échouer toute la suppression en 400.
                if ticket.status == TicketStatus.WAITING:
                    await ticket_service._transition(
                        ticket, TicketStatus.CANCELLED,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._leave_queue(ticket)
                elif ticket.status == TicketStatus.CALLED:
                    # CALLED → ABSENT → CANCELLED : le passage direct à CANCELLED
                    # est interdit par la machine à états.
                    await ticket_service._transition(
                        ticket, TicketStatus.ABSENT,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._transition(
                        ticket, TicketStatus.CANCELLED,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._leave_queue(ticket)
                elif ticket.status == TicketStatus.SERVING:
                    # Clôture propre du service interrompu.
                    await ticket_service._transition(
                        ticket, TicketStatus.INCOMPLETE,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._transition(
                        ticket, TicketStatus.CANCELLED,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._leave_queue(ticket)
                elif ticket.status == TicketStatus.ABSENT:
                    await ticket_service._transition(
                        ticket, TicketStatus.CANCELLED,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._leave_queue(ticket)
                elif ticket.status == TicketStatus.TRANSFERRED:
                    # TRANSFERRED n'a qu'une sortie : WAITING. On repasse par la
                    # file avant d'annuler, pour ne pas bloquer le service cible.
                    await ticket_service._transition(
                        ticket, TicketStatus.WAITING,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._transition(
                        ticket, TicketStatus.CANCELLED,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._leave_queue(ticket)
                elif ticket.status == TicketStatus.INCOMPLETE:
                    await ticket_service._transition(
                        ticket, TicketStatus.CANCELLED,
                        actor_id=user.id, actor_role=user.role.value,
                    )
                    await ticket_service._leave_queue(ticket)

        now = datetime.now(timezone.utc)

        # Calcul de l'empreinte non réversible pour refuser poliment une future connexion
        # sans garder l'email en clair dans la table
        if user.email:
            user.deleted_email_hash = _deleted_email_hmac(user.email)

        # Anonymisation irréversible des données d'identité
        user.is_active = False
        user.hashed_password = None
        user.email = None
        user.phone = None
        user.name = "Compte supprimé"
        user.photo_url = None
        user.fcm_token = None
        user.deleted_at = now
        await self.db.flush()

        # Suppression des appareils de notification pour ne plus leur acheminer de messages
        await self.db.execute(
            delete(UserDevice).where(UserDevice.user_id == user.id)
        )

        # Un agent ou superviseur qui supprime son compte laisserait sinon un
        # rattachement ACTIF dans son organisation : les écrans de guichet et
        # les listes de personnel continueraient à l'afficher comme disponible.
        await self.db.execute(
            update(Employee)
            .where(
                Employee.user_id == user.id,
                Employee.status == EmployeeStatus.ACTIVE,
            )
            .values(status=EmployeeStatus.INACTIVE, updated_at=now)
        )

        # Révocation immédiate de toutes les sessions actives (téléphones, tablettes, web)
        revoked_count = await self._revoke_all_sessions(user.id)

        # Un jeton de réinitialisation encore valide permettrait de remettre un
        # mot de passe sur le compte anonymisé et de le réactiver via la connexion.
        await invalidate_password_reset_tokens(user.id)

        # Enregistrement dans les logs d'audit pour traçabilité de conformité RGPD
        audit_log = AuditLog(
            org_id=user.org_id,
            actor_id=user.id,
            actor_role=user.role.value,
            action=AuditAction.ACCOUNT_DELETED,
            target_type="user",
            target_id=user.id,
            extra_data={
                "reason": "user_deletion_request",
                "revoked_sessions": revoked_count,
                "had_active_ticket": bool(active_tickets),
                "ip": ip,
                "user_agent": user_agent,
            },
        )
        self.db.add(audit_log)

        # Clôture atomique de la transaction
        await self.db.commit()

        logger.info(f"Compte anonymisé avec succès : user_id={user.id}")
        return {
            "success": True,
            "message": "Votre compte a été supprimé avec succès.",
        }

    async def export_user_data(self, user: User) -> dict:
        """
        Exporte les données personnelles du compte (droit à la portabilité).

        Ne contient aucune donnée d'un tiers, aucun secret (mot de passe ou hash)
        ni aucun jeton d'authentification ou de notification push.
        """
        from app.models.ticket import Ticket
        from app.models.feedback import Feedback
        from app.models.notification import Notification
        from sqlalchemy import func

        profile = {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "phone": user.phone,
            "role": user.role.value,
            "language": user.language,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "last_login": user.last_login.isoformat() if user.last_login else None,
        }

        # Restreint strictement aux tickets appartenant à cet utilisateur
        ticket_res = await self.db.execute(
            select(Ticket)
            .where(Ticket.user_id == user.id)
            .order_by(Ticket.created_at.desc())
        )
        tickets = [
            {
                "id": t.id,
                "number": t.number,
                "status": t.status.value,
                "priority": t.priority.value,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "called_at": t.called_at.isoformat() if t.called_at else None,
                "served_at": t.served_at.isoformat() if t.served_at else None,
                "completed_at": t.done_at.isoformat() if t.done_at else None,
            }
            for t in ticket_res.scalars().all()
        ]

        # Restreint strictement aux retours soumis par cet utilisateur
        fb_res = await self.db.execute(
            select(Feedback)
            .where(Feedback.user_id == user.id)
            .order_by(Feedback.created_at.desc())
        )
        feedbacks = [
            {
                "id": f.id,
                "category": f.category.value if hasattr(f.category, "value") else str(f.category),
                "rating": f.rating,
                "message": f.message,
                "status": f.status.value if hasattr(f.status, "value") else str(f.status),
                "created_at": f.created_at.isoformat() if f.created_at else None,
            }
            for f in fb_res.scalars().all()
        ]

        # Décompte total des notifications sans exposer les corps de messages pouvant être obsolètes
        notif_count_res = await self.db.execute(
            select(func.count(Notification.id)).where(Notification.user_id == user.id)
        )
        notifications_count = notif_count_res.scalar() or 0

        # Traçabilité de l'export dans audit_logs
        audit_log = AuditLog(
            org_id=user.org_id,
            actor_id=user.id,
            actor_role=user.role.value,
            action=AuditAction.ACCOUNT_EXPORTED,
            target_type="user",
            target_id=user.id,
            extra_data={"tickets_count": len(tickets), "feedbacks_count": len(feedbacks)},
        )
        self.db.add(audit_log)
        await self.db.commit()

        return {
            "profile": profile,
            "tickets": tickets,
            "feedbacks": feedbacks,
            "notifications_count": notifications_count,
        }
