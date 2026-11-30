"""
Schémas Pydantic pour l'authentification.
Ces schémas valident les données qui entrent et sortent de l'API.
"""
from pydantic import BaseModel, EmailStr, field_validator, ConfigDict
import re


# ── Contrainte commune sur les mots de passe ─────────────────────────────────
# bcrypt tronque silencieusement au-delà de 72 octets : deux mots de passe qui
# partagent les 72 premiers octets sont équivalents. On refuse donc la saisie
# plutôt que de laisser croire que les caractères suivants comptent.
PASSWORD_MAX_BYTES = 72


def _check_password_bytes(v: str) -> str:
    if len(v.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValueError(
            f"Le mot de passe ne doit pas dépasser {PASSWORD_MAX_BYTES} octets"
        )
    return v


# ── Inscription par téléphone ─────────────────────────────────────────────────
class RegisterPhoneRequest(BaseModel):
    phone: str
    country_code: str = "BI"  # Burundi par défaut

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v):
        # Nettoyer le numéro (enlever espaces, tirets)
        phone = re.sub(r"[\s\-\(\)]", "", v)
        # Vérifier le format
        if not re.match(r"^\+?[1-9]\d{7,14}$", phone):
            raise ValueError("Numéro de téléphone invalide")
        return phone


class RegisterPhoneResponse(BaseModel):
    success: bool = True
    message: str = "Code OTP envoyé par SMS"
    otp_sent: bool = True
    expires_in_seconds: int = 300  # 5 minutes


# ── Vérification OTP ──────────────────────────────────────────────────────────
class VerifyOtpRequest(BaseModel):
    phone: str
    otp: str
    device_id: str | None = None   # identifiant du device pour le multi-device

    @field_validator("otp")
    @classmethod
    def validate_otp(cls, v):
        if not re.match(r"^\d{6}$", v):
            raise ValueError("Le code OTP doit contenir 6 chiffres")
        return v


# ── Inscription par email ─────────────────────────────────────────────────────
class RegisterEmailRequest(BaseModel):
    email: EmailStr
    password: str
    name: str
    device_id: str | None = None   # identifiant du device pour le multi-device

    @field_validator("password")
    @classmethod
    def validate_password(cls, v):
        if len(v) < 8:
            raise ValueError("Le mot de passe doit contenir au moins 8 caractères")
        return _check_password_bytes(v)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v):
        if len(v.strip()) < 2:
            raise ValueError("Le nom doit contenir au moins 2 caractères")
        return v.strip()


# ── Connexion par email ───────────────────────────────────────────────────────
class LoginEmailRequest(BaseModel):
    email: EmailStr
    password: str
    device_id: str | None = None   # identifiant du device pour le multi-device


# ── Refresh Token ─────────────────────────────────────────────────────────────
class RefreshTokenRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    """Body pour POST /auth/logout — révocation d'une session."""
    refresh_token: str


# ── Changement de mot de passe ────────────────────────────────────────────────
class ChangePasswordRequest(BaseModel):
    """
    Changement de mot de passe par l'utilisateur connecté.

    L'ancien mot de passe est exigé : un access token volé ne doit pas suffire
    à verrouiller le propriétaire hors de son compte.
    """
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Le nouveau mot de passe doit contenir au moins 8 caractères")
        return _check_password_bytes(v)


class ForgotPasswordRequest(BaseModel):
    """
    Demande de réinitialisation.

    Volontairement minimal : une adresse. Aucun champ ne permet de distinguer
    un compte existant d'un compte inconnu, et la réponse ne le fait pas non plus.
    """
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    """
    Réinitialisation par jeton reçu par email.

    Mêmes règles de robustesse que `ChangePasswordRequest` : 8 caractères
    minimum et 72 octets maximum (bcrypt tronque silencieusement au-delà, ce qui
    donnerait un mot de passe différent de celui saisi sans le dire).
    """
    token: str
    new_password: str

    @field_validator("token")
    @classmethod
    def validate_token(cls, v: str) -> str:
        if len(v) < 20:
            raise ValueError("Jeton de réinitialisation invalide")
        return v

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Le nouveau mot de passe doit contenir au moins 8 caractères")
        return _check_password_bytes(v)


# ── Réponse après connexion réussie ──────────────────────────────────────────
class MembershipInfo(BaseModel):
    """
    Rattachement d'un utilisateur à une organisation (Employee actif).

    Exposé au poste guichet pour qu'il sache, sans configuration manuelle,
    dans quelle organisation / branche / guichet l'agent travaille. Un
    utilisateur peut en avoir plusieurs (multi-organisations) : c'est une
    liste, et c'est le client qui choisit.
    """
    model_config = ConfigDict(from_attributes=True)

    employee_id: str
    org_id: str
    branch_id: str | None = None
    counter_id: str | None = None
    role: str
    status: str


class UserInToken(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str | None
    phone: str | None
    email: str | None
    role: str
    language: str
    is_verified: bool
    # org_id = None pour un client OTP et pour un SUPER_ADMIN (équipe Tonde,
    # rattachée à aucune organisation). Ne pas en déduire le rôle.
    org_id: str | None = None
    # Rattachements staff actifs. Vide pour un client.
    memberships: list[MembershipInfo] = []


class AuthResponse(BaseModel):
    success: bool = True
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserInToken
    device_id: str | None = None   # device enregistré pour cette session


class RefreshResponse(BaseModel):
    """Réponse de POST /auth/refresh après rotation du token."""
    success: bool = True
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


# ── Profil utilisateur ────────────────────────────────────────────────────────
SUPPORTED_LANGUAGES = ("fr", "en", "rn", "sw")  # français, anglais, kirundi, swahili


class UpdateProfileRequest(BaseModel):
    """Mise à jour partielle du profil : seuls les champs fournis sont modifiés."""
    name: str | None = None
    language: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not 2 <= len(v) <= 100:
            raise ValueError("Le nom doit contenir entre 2 et 100 caractères")
        return v

    @field_validator("language")
    @classmethod
    def validate_language(cls, v: str | None) -> str | None:
        if v is not None and v not in SUPPORTED_LANGUAGES:
            raise ValueError(f"Langue non supportée. Valeurs acceptées : {', '.join(SUPPORTED_LANGUAGES)}")
        return v


class FcmTokenRequest(BaseModel):
    """Jeton de push de l'appareil. `null` = se désinscrire des notifications push."""
    fcm_token: str | None = None
    # Jeton de l'appareil qui se désinscrit. Nécessaire dès qu'un compte peut
    # avoir plusieurs téléphones : `fcm_token: null` seul ne dit pas lequel.
    device_token: str | None = None
    platform: str | None = None
    device_model: str | None = None
    app_version: str | None = None

    @field_validator("fcm_token", "device_token")
    @classmethod
    def validate_token(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not 20 <= len(v) <= 500:
            raise ValueError("Jeton FCM invalide")
        return v


# ── Suppression et export de compte (Lot 1) ──────────────────────────────────
class DeleteAccountRequest(BaseModel):
    """
    Corps pour DELETE /api/v1/auth/me.

    `confirm` est obligatoire (doit valoir exactement "SUPPRIMER") pour
    empêcher tout appel accidentel.
    L'authentification exige `password` si le compte possède un mot de passe,
    ou `otp` si le compte a été créé par SMS sans mot de passe.
    """
    confirm: str | None = None
    password: str | None = None
    otp: str | None = None


class ExportedTicketItem(BaseModel):
    id: str
    number: str
    status: str
    priority: str
    created_at: str
    called_at: str | None = None
    served_at: str | None = None
    completed_at: str | None = None
    cancelled_at: str | None = None


class ExportedFeedbackItem(BaseModel):
    id: str
    category: str
    rating: int | None = None
    message: str | None = None
    status: str
    created_at: str


class ExportedProfile(BaseModel):
    id: str
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    role: str
    language: str
    created_at: str
    last_login: str | None = None


class UserDataExport(BaseModel):
    profile: ExportedProfile
    tickets: list[ExportedTicketItem] = []
    feedbacks: list[ExportedFeedbackItem] = []
    notifications_count: int = 0


# ── Réponse erreur standard ───────────────────────────────────────────────────
class ErrorResponse(BaseModel):
    success: bool = False
    error: dict

    @classmethod
    def create(cls, code: str, message: str):
        return cls(error={"code": code, "message": message})
