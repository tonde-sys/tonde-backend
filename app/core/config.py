"""
Configuration centrale de TONDE Backend.
Toutes les variables d'environnement sont lues et validées ici.
Pydantic-settings garantit qu'une variable manquante fait crasher
l'app au démarrage plutôt qu'en cours d'exécution.

En production, la configuration est en plus AUDITÉE au démarrage : une valeur
dangereuse (secret JWT par défaut, DEBUG actif, tables auto-créées…) empêche
l'application de démarrer au lieu de tourner silencieusement en mode vulnérable.
"""
import logging
from typing import List

from pydantic import ConfigDict, field_validator, model_validator
from pydantic_settings import BaseSettings

VALID_ENVIRONMENTS = ("development", "staging", "production")

# Valeurs de JWT_SECRET_KEY qui ne doivent JAMAIS tourner hors développement
_INSECURE_JWT_SECRETS = {
    "", "x", "secret", "changeme", "change_this_in_production",
    "ci-test-secret-key-not-for-production",
}

# Même principe pour le token de scrape : un placeholder copié depuis un
# exemple ne doit jamais protéger /metrics en staging ou en production.
_INSECURE_METRICS_SECRETS = {
    # "" n'est PAS ici : en développement, un token vide est autorisé et
    # pratique. Hors development, la règle de longueur (≥ 32) le refuse déjà.
    "change_me_token_scrape", "token", "changeme",
    "token-de-scrape-pour-la-ci-uniquement",
}


class Settings(BaseSettings):
    # ── App ───────────────────────────────────────────────────
    APP_NAME: str = "Tonde API"
    APP_VERSION: str = "1.0.0"
    APP_PORT: int = 8000
    # Valeurs : development | staging | production
    ENVIRONMENT: str = "development"
    DEBUG: bool = True

    # Token de scrape pour /metrics. Un token dédié évite de donner un JWT
    # utilisateur (15 min, lié à une personne) à un scrapeur automatique.
    METRICS_TOKEN: str = ""

    # ── Base de données ───────────────────────────────────────
    DATABASE_URL: str

    # URL dédiée aux migrations. Facultative : si elle est vide, Alembic
    # réutilise DATABASE_URL.
    #
    # Elle n'existe que pour un cas précis : une base servie derrière un pooler
    # en mode transaction (Neon `-pooler`, PgBouncer, Supabase pooler). Les
    # migrations de schéma demandent des fonctionnalités de session que le mode
    # transaction ne conserve pas, et Neon recommande explicitement la connexion
    # directe pour `alembic upgrade`, `pg_dump` et `pg_restore`. On peut donc
    # pointer DATABASE_URL sur le pooler pour l'API et garder cette variable sur
    # l'endpoint direct pour les migrations.
    MIGRATION_DATABASE_URL: str = ""

    # ── Migrations ────────────────────────────────────────────
    # True uniquement en développement pour créer les tables sans Alembic.
    # En production, toujours False — utiliser 'alembic upgrade head'.
    CREATE_TABLES_ON_STARTUP: bool = False

    # ── Redis ─────────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379"

    # ── JWT ───────────────────────────────────────────────────
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # ── OTP / SMS ─────────────────────────────────────────────
    AFRICAS_TALKING_USERNAME: str = "sandbox"
    AFRICAS_TALKING_API_KEY: str = ""
    AFRICAS_TALKING_SENDER_ID: str = "TONDE"
    OTP_EXPIRE_MINUTES: int = 5
    OTP_MAX_ATTEMPTS: int = 3

    # ── Email sortant (SMTP) ──────────────────────────────────
    # Aucun fournisseur imposé : n'importe quel SMTP (OVH, Gandi, Brevo,
    # SendGrid en mode SMTP, serveur interne d'une banque) convient.
    # En développement, l'envoi est SIMULÉ (journalisé) — comme le SMS.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "TONDE <no-reply@tonde.app>"
    # 587 = STARTTLS (recommandé) ; 465 = TLS implicite, géré automatiquement.
    SMTP_USE_TLS: bool = True
    SMTP_TIMEOUT_SECONDS: float = 15.0
    # En développement, l'envoi est simulé (journalisé). Ce drapeau force
    # l'envoi réel même en dev : sans lui, configurer un SMTP sur un poste de
    # développement ne servait à rien, ce qui est contre-intuitif.
    SMTP_SEND_IN_DEV: bool = False
    # Adresse affichée dans les emails (support, réponses).
    SUPPORT_EMAIL: str = "support@tonde.app"
    # Boîte qui reçoit les retours envoyés depuis l'application mobile.
    # Distincte de SUPPORT_EMAIL : celle-ci est affichée au public, celle-là
    # est la boîte de travail du support — on ne veut pas que les deux se
    # confondent le jour où l'une change.
    FEEDBACK_INBOX: str = "vitalzagabe156@gmail.com"
    # Durée de vie d'un lien de réinitialisation de mot de passe.
    PASSWORD_RESET_TTL_MINUTES: int = 30
    # URL de base du front qui affiche le formulaire de réinitialisation.
    PASSWORD_RESET_URL: str = "https://app.tonde.app/reset-password"

    # ── Rapport quotidien ─────────────────────────────────────
    # Décalage horaire des agences par rapport à UTC (Burundi : UTC+2, sans
    # heure d'été). Il sert à deux choses, toutes deux visibles par le client :
    #   - délimiter la « journée » du rapport : 14 novembre = 22:00 UTC la
    #     veille → 22:00 UTC, et non 00:00→00:00 UTC, qui couperait la journée
    #     de travail en deux ;
    #   - exprimer l'heure de pointe en heure locale. Un pic à 10h locales est
    #     stocké à 08h UTC : l'annoncer « 8h » au gérant serait faux.
    # Offset entier uniquement : un fuseau à demi-heure demanderait un vrai
    # fuseau (zoneinfo), pas un décalage.
    REPORT_LOCAL_UTC_OFFSET_HOURS: int = 2

    # ── Firebase Cloud Messaging (API HTTP v1) ────────────────
    # L'ancienne API « legacy » (clé serveur) est arrêtée par Google.
    # FIREBASE_SERVICE_ACCOUNT_JSON : contenu JSON du compte de service,
    # OU chemin vers le fichier JSON.
    FIREBASE_PROJECT_ID: str = ""
    FIREBASE_SERVICE_ACCOUNT_JSON: str = ""

    # ── IA (Coarena, API compatible OpenAI) ──────────────────
    AI_BASE_URL: str = "https://coarena.ai/api/v1"
    AI_API_KEY: str = ""
    AI_MODEL: str = "claude-sonnet-5-5"
    AI_TIMEOUT_SECONDS: float = 30.0

    # ── Queue Engine : délais ─────────────────────────────────
    # Délai laissé au client appelé pour se présenter avant d'être ABSENT.
    ABSENT_TIMEOUT_SECONDS: int = 180
    # Avertissement « dépêchez-vous » envoyé avant l'expiration.
    ABSENT_WARNING_SECONDS: int = 120
    # Délai de GRÂCE : pendant ces secondes après l'appel, l'agent ne peut pas
    # encore déclarer le client absent — il vient de l'appeler, laissons-lui le
    # temps de regarder la salle. À l'échéance, le bouton « Client absent »
    # s'ouvre. Au-delà, `ABSENT_TIMEOUT_SECONDS` reste le filet : si l'agent a
    # quitté son poste, le système rattrape, sinon le ticket CALLED bloquerait
    # `call_next` (COUNTER_BUSY) et figerait toute la file de ce guichet.
    # Doit rester STRICTEMENT inférieur à ABSENT_TIMEOUT_SECONDS.
    GRACE_PERIOD_SECONDS: int = 90
    # Nombre d'absences au-delà duquel la reprise est refusée. Sans plafond, un
    # client pouvait revenir indéfiniment : deux SMS et 180 s de guichet par cycle.
    MAX_MISSED_COUNT: int = 2
    # Nombre de tickets déjà en attente qui doivent passer avant un ticket repris.
    # C'est une CIBLE MINIMALE, pas une position absolue : la reprise place le
    # ticket en fin de sa tranche de priorité, donc derrière TOUS les tickets de
    # même priorité déjà en file — ce qui satisfait la cible par construction.
    # Le paramètre documente l'intention ; il n'est pas utilisé pour déplacer
    # d'autres tickets.
    REQUEUE_AHEAD_COUNT: int = 2
    # Nombre de RELANCES autorisées pour un ticket déjà appelé.
    # Une relance renvoie un SMS au client : sans plafond, un agent qui s'acharne
    # sur le bouton « Rappeler » fait exploser la facture SMS et harcèle un client
    # qui a peut-être simplement tourné les talons. 2 relances = 3 annonces en
    # tout, largement suffisant pour une salle d'attente.
    MAX_RECALLS_PER_TICKET: int = 2
    # Un client ABSENT peut revenir en file pendant cette fenêtre, ensuite son ticket est clos.
    ABSENT_RETURN_WINDOW_MINUTES: int = 30
    # Filet de sécurité — PAS la règle d'expiration.
    # Un ticket WAITING est normalement clos à la FERMETURE de son agence (voir
    # TicketService.expire_stale_tickets). Ce délai ne sert qu'à rattraper un
    # ticket oublié sur une agence qui ne ferme jamais (horaires mal configurés) :
    # il doit donc être large, sinon il annule des tickets en pleine journée.
    WAITING_TICKET_TTL_HOURS: int = 72
    # Un ticket SERVING oublié par l'agent passe INCOMPLETE après ce délai.
    SERVING_TICKET_TTL_HOURS: int = 6
    # Un ticket INCOMPLETE non résolu est clos après ce délai.
    INCOMPLETE_TICKET_TTL_HOURS: int = 24

    # ── Scheduler (tâches de fond) ────────────────────────────
    SCHEDULER_ENABLED: bool = True
    SCHEDULER_INTERVAL_SECONDS: int = 5
    MAINTENANCE_INTERVAL_SECONDS: int = 60

    # ── Offline sync / QR / exports ───────────────────────────
    SYNC_WINDOW_DAYS: int = 7
    SYNC_MAX_ACTIONS: int = 50
    QR_TICKET_TTL_HOURS: int = 24
    EXPORT_MAX_ROWS: int = 100_000
    EXPORT_BATCH_SIZE: int = 1_000

    # ── WebSocket ─────────────────────────────────────────────
    # Connexions WebSocket max. par IP et par minute (DÉCISION 6 : 10). 0 = désactivé.
    # Attention : une salle d'attente dont tous les clients partagent le Wi-Fi (même IP
    # publique) peut atteindre cette limite — à relever si besoin.
    WS_CONNECT_LIMIT_PER_MINUTE: int = 10
    # Capacité des écrans publics actuellement connectés, par processus API.
    # Le rate-limit Redis reste partagé entre instances; ces plafonds bornent
    # également la mémoire et le fan-out de chaque worker.
    WS_MAX_DISPLAY_CONNECTIONS_PER_AGENCY: int = 40
    WS_MAX_DISPLAY_CONNECTIONS_PER_IP: int = 10
    # Un client lent ne doit pas bloquer le listener Redis et les autres WS.
    WS_SEND_TIMEOUT_SECONDS: float = 2.0

    # ── CORS ──────────────────────────────────────────────────
    ALLOWED_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    # ── Propriétés dérivées ───────────────────────────────────
    @field_validator("DATABASE_URL", "MIGRATION_DATABASE_URL", mode="before")
    @classmethod
    def _normalize_database_url(cls, value: str) -> str:
        """
        Accepte les URLs fournies par les plateformes managées.

        Render (et Heroku) injectent ``postgres://`` ou ``postgresql://`` ;
        SQLAlchemy async a besoin du driver explicite ``postgresql+asyncpg://``.
        Une URL déjà qualifiée est laissée intacte.

        La query string n'est PAS touchée ici : database.py a besoin de voir les
        paramètres d'origine (``sslmode``) pour décider d'activer TLS, avant de
        les retirer pour asyncpg. Voir Settings.adapt_url_for_asyncpg().
        """
        if not isinstance(value, str):
            return value
        url = value.strip()
        if not url:
            return url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+asyncpg://" + url[len("postgresql://"):]
        return url

    @property
    def MIGRATION_URL(self) -> str:
        """
        URL utilisée par Alembic.

        Retourne ``MIGRATION_DATABASE_URL`` si elle est définie, sinon
        ``DATABASE_URL``. Permet d'utiliser le pooler pour l'API tout en gardant
        une connexion directe pour les migrations, comme le recommande Neon.
        """
        return self.MIGRATION_DATABASE_URL or self.DATABASE_URL

    @staticmethod
    def url_requires_ssl(url: str) -> bool:
        """
        True si cette URL de connexion impose TLS.

        Neon, Supabase et Render PostgreSQL managé refusent les connexions non
        chiffrées. On le détecte avant de retirer ``sslmode`` de l'URL.

        Args:
            url: URL SQLAlchemy brute (avant adaptation asyncpg)

        Returns:
            True si TLS est requis, False sinon.
        """
        if not isinstance(url, str):
            return False
        lowered = url.lower()
        if "sslmode=require" in lowered or "sslmode=verify" in lowered:
            return True
        if "ssl=true" in lowered or "ssl=require" in lowered:
            return True
        return ".neon.tech" in lowered or ".supabase." in lowered

    @staticmethod
    def pg_ssl_connect_arg(url: str) -> bool | str | None:
        """Valeur de ``connect_args['ssl']`` pour asyncpg selon l'URL.

        ``ssl=True`` demande à asyncpg une vérification complète par le magasin
        de CA système. Le pooler Supabase (Supavisor) présente une chaîne avec
        une autorité privée (« self-signed certificate in certificate chain »),
        ce qui casse le démarrage de l'app et des migrations Alembic. Avec
        ``sslmode=require`` (et par défaut), on exige donc TLS chiffré (``"require"``)
        sans vérification de CA ; ``sslmode=verify-full`` / ``verify-ca`` conserve
        la vérification stricte.
        """
        if not Settings.url_requires_ssl(url):
            return None
        lowered = url.lower()
        if "sslmode=verify-full" in lowered or "sslmode=verify-ca" in lowered:
            return "verify-full"
        return "require"

    @staticmethod
    def adapt_url_for_asyncpg(url: str) -> str:
        """
        Retire de la query string les paramètres que seul libpq comprend.

        asyncpg ne comprend ni ``sslmode`` ni ``channel_binding`` : il lève
        « connect() got an unexpected keyword argument 'sslmode' » au premier
        SELECT. Le TLS est appliqué par database.py via connect_args.

        Args:
            url: URL SQLAlchemy ``postgresql+asyncpg://…?sslmode=require``, ou
                 une URL brute ``postgresql://`` / ``postgres://`` (normalisée
                 ici). Une URL non PostgreSQL est renvoyée inchangée.

        Returns:
            URL sans ``sslmode`` ni ``channel_binding`` ; les autres paramètres
            (``application_name``, ``options``…) sont préservés.
        """
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        if not isinstance(url, str):
            return url

        # Tolérer une URL brute : sans cette normalisation, un appel avec
        # ``postgresql://…?sslmode=require`` renverrait l'URL inchangée et
        # asyncpg planterait au premier SELECT. Idempotent sur une URL déjà
        # qualifiée.
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+asyncpg://" + url[len("postgresql://"):]

        if not url.startswith("postgresql+asyncpg://"):
            return url  # sqlite et autres drivers : rien à retirer

        parts = urlsplit(url)
        if not parts.query:
            return url

        libpq_only = {"sslmode", "channel_binding"}
        original = parse_qsl(parts.query, keep_blank_values=True)
        kept = [(k, v) for k, v in original if k not in libpq_only]
        if len(kept) == len(original):
            return url  # rien à retirer
        return urlunsplit(parts._replace(query=urlencode(kept)))

    @property
    def is_development(self) -> bool:
        """True en développement (OTP de test 123456, SMS simulés)."""
        return self.ENVIRONMENT == "development"

    @property
    def is_production(self) -> bool:
        """True en production (audit de configuration strict, docs désactivées)."""
        return self.ENVIRONMENT == "production"

    def get_allowed_origins(self) -> List[str]:
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]

    def configure_logging(self) -> None:
        """Configure le logging structuré selon l'environnement."""
        level = logging.DEBUG if self.DEBUG else logging.INFO
        logging.basicConfig(
            level=level,
            format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    # ── Audit de configuration ────────────────────────────────
    @model_validator(mode="after")
    def _audit_configuration(self) -> "Settings":
        """
        Refuse de démarrer avec une configuration dangereuse.

        - ENVIRONMENT doit être development, staging ou production.
        - Hors développement : secret JWT fort (≥ 32 caractères, pas une valeur connue).
        - En production : DEBUG désactivé et création auto des tables interdite.
        """
        if self.ENVIRONMENT not in VALID_ENVIRONMENTS:
            raise ValueError(
                f"ENVIRONMENT invalide : '{self.ENVIRONMENT}'. "
                f"Valeurs acceptées : {', '.join(VALID_ENVIRONMENTS)}"
            )

        if self.ENVIRONMENT != "development":
            secret = self.JWT_SECRET_KEY
            if len(secret) < 32 or secret.lower() in _INSECURE_JWT_SECRETS:
                raise ValueError(
                    "JWT_SECRET_KEY trop faible pour cet environnement : "
                    "utilisez au moins 32 caractères aléatoires (openssl rand -hex 32)."
                )

        if self.ENVIRONMENT != "development" and len(self.METRICS_TOKEN) < 32:
            raise ValueError(
                "METRICS_TOKEN trop court : utiliser au moins 32 caractères "
                "aléatoires (openssl rand -hex 32). C'est un secret d'accès à "
                "/metrics, pas un mot de passe de confort."
            )
        if self.METRICS_TOKEN.lower() in _INSECURE_METRICS_SECRETS:
            raise ValueError(
                "METRICS_TOKEN utilise une valeur connue (placeholder) : "
                "générer une valeur aléatoire avant déploiement."
            )

        if self.ENVIRONMENT == "production":
            problems = []
            if self.DEBUG:
                problems.append("DEBUG doit être false")
            if self.CREATE_TABLES_ON_STARTUP:
                problems.append("CREATE_TABLES_ON_STARTUP doit être false (utiliser Alembic)")
            if "*" in self.get_allowed_origins():
                problems.append(
                    "ALLOWED_ORIGINS ne peut pas contenir '*' "
                    "(incompatible avec allow_credentials=True)"
                )
            if problems:
                raise ValueError("Configuration de production dangereuse : " + " ; ".join(problems))

        if self.ABSENT_WARNING_SECONDS >= self.ABSENT_TIMEOUT_SECONDS:
            raise ValueError(
                "ABSENT_WARNING_SECONDS doit être inférieur à ABSENT_TIMEOUT_SECONDS"
            )
        # Si la grâce dépassait le filet automatique, le bouton « Client absent »
        # s'ouvrirait APRÈS que le système a déjà déclaré l'absence : la grâce ne
        # servirait à rien, et le refus `GRACE_PERIOD_NOT_ELAPSED` deviendrait
        # inatteignable. On refuse la configuration au démarrage plutôt que de
        # découvrir l'incohérence en production.
        if self.GRACE_PERIOD_SECONDS >= self.ABSENT_TIMEOUT_SECONDS:
            raise ValueError(
                "GRACE_PERIOD_SECONDS doit être strictement inférieur à "
                "ABSENT_TIMEOUT_SECONDS (sinon la grâce n'a aucun effet)"
            )
        if self.WS_MAX_DISPLAY_CONNECTIONS_PER_AGENCY < 1:
            raise ValueError("WS_MAX_DISPLAY_CONNECTIONS_PER_AGENCY doit être ≥ 1")
        if self.WS_MAX_DISPLAY_CONNECTIONS_PER_IP < 1:
            raise ValueError("WS_MAX_DISPLAY_CONNECTIONS_PER_IP doit être ≥ 1")
        if self.WS_SEND_TIMEOUT_SECONDS <= 0:
            raise ValueError("WS_SEND_TIMEOUT_SECONDS doit être strictement positif")
        return self

    model_config = ConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",  # ignore HOST, PORT et toute variable .env non déclarée
    )


# Instance unique partagée dans tout le projet
settings = Settings()

# Configurer le logging dès l'import
settings.configure_logging()
