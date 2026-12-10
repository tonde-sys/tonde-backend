"""
Passerelle Firebase Cloud Messaging — API HTTP v1.

L'ancienne API « legacy » (`fcm.googleapis.com/fcm/send` + clé serveur) a été arrêtée
par Google : elle ne fonctionne plus. L'API v1 s'authentifie avec un jeton OAuth2
obtenu à partir d'un compte de service Firebase :

  1. on signe un JWT (RS256) avec la clé privée du compte de service ;
  2. on l'échange contre un jeton d'accès chez Google (valable ~1 h, mis en cache) ;
  3. on envoie le message à /v1/projects/{projet}/messages:send.

Configuration : FIREBASE_PROJECT_ID + FIREBASE_SERVICE_ACCOUNT_JSON (contenu JSON ou
chemin du fichier). En développement : aucun appel réseau, le push est journalisé.
"""
import asyncio
import json
import logging
import random
import time
from pathlib import Path

import httpx
from jose import jwt

from app.core.config import settings

logger = logging.getLogger(__name__)

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_TIMEOUT_SECONDS = 10.0
_TOKEN_REFRESH_MARGIN_SECONDS = 120

# ── Politique de réessai ──────────────────────────────────────────────────────
# FCM limite le débit par projet et répond 429 (QUOTA_EXCEEDED) ou 503
# (UNAVAILABLE) quand la rafale est trop forte. Sans réessai, le message est
# simplement perdu : le client n'apprend jamais que son tour est venu. Ces
# codes sont donc rejoués avec un délai croissant et une gigue aléatoire, pour
# que des centaines d'envois simultanés ne repartent pas tous au même instant.
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3
_BACKOFF_BASE_SECONDS = 0.5
_MAX_RETRY_DELAY_SECONDS = 8.0

# Jeton d'accès en cache : (jeton, timestamp d'expiration)
_cached_token: tuple[str, float] | None = None


class FcmNotConfigured(Exception):
    """Firebase n'est pas configuré (projet ou compte de service manquant)."""


class FcmDeliveryError(Exception):
    """L'envoi du push a échoué (réseau, authentification, message refusé)."""


class FcmTokenInvalid(FcmDeliveryError):
    """Le jeton de l'appareil n'est plus valide (app désinstallée) : à supprimer côté serveur."""


def _load_service_account() -> dict:
    """
    Charge le compte de service depuis FIREBASE_SERVICE_ACCOUNT_JSON.

    La valeur peut être le JSON lui-même ou le chemin d'un fichier JSON.

    Raises:
        FcmNotConfigured: Variable absente ou contenu illisible
    """
    raw = settings.FIREBASE_SERVICE_ACCOUNT_JSON.strip()
    if not raw or not settings.FIREBASE_PROJECT_ID:
        raise FcmNotConfigured("FIREBASE_PROJECT_ID / FIREBASE_SERVICE_ACCOUNT_JSON non configurés")
    try:
        content = raw if raw.startswith("{") else Path(raw).read_text(encoding="utf-8")
        account = json.loads(content)
        if "client_email" not in account or "private_key" not in account:
            raise ValueError("client_email / private_key manquants")
        return account
    except (OSError, ValueError) as exc:
        raise FcmNotConfigured(f"Compte de service Firebase illisible : {exc}") from exc


async def _access_token(client: httpx.AsyncClient) -> str:
    """Retourne un jeton OAuth2 valide (en cache jusqu'à ~2 min avant expiration)."""
    global _cached_token
    now = time.time()
    if _cached_token and _cached_token[1] - _TOKEN_REFRESH_MARGIN_SECONDS > now:
        return _cached_token[0]

    account = _load_service_account()
    assertion = jwt.encode(
        {
            "iss": account["client_email"],
            "scope": _SCOPE,
            "aud": _TOKEN_URL,
            "iat": int(now),
            "exp": int(now) + 3600,
        },
        account["private_key"],
        algorithm="RS256",
    )
    response = await client.post(
        _TOKEN_URL,
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
    )
    response.raise_for_status()
    body = response.json()
    _cached_token = (body["access_token"], now + int(body.get("expires_in", 3600)))
    return _cached_token[0]


def reset_token_cache() -> None:
    """Vide le jeton en cache (utilisé par les tests)."""
    global _cached_token
    _cached_token = None


# ── Présentation du message ───────────────────────────────────────────────────
# FCM ne transmet pas seulement un texte : il décide de l'apparence et du
# comportement de la bannière. Sans ces champs, Android place tout dans un canal
# de repli en importance par défaut — l'appel du guichet arrive alors sans son,
# sans tête d'épingle, et l'usager ne le voit pas.

# Types qui exigent une attention immédiate. Un ticket appelé ou un
# avertissement d'absence ne se rattrapent pas : le guichet passe au suivant.
_URGENT_TYPES = frozenset({"ticket_called", "absent_warning"})

# Identifiants des canaux créés par l'application mobile
# (`LocalNotificationService`). Ils doivent correspondre au caractère près : un
# identifiant inconnu fait créer par Android un canal de repli, et l'appel au
# guichet perd son importance maximale.
#
# Suffixe `_v2` : Android fige les réglages d'un canal à sa création. Les canaux
# d'origine avaient été créés sans sonnerie dédiée ni motif de vibration, et
# aucun appareil déjà installé ne pouvait en hériter. Un nouvel identifiant est
# le seul moyen de livrer les nouveaux réglages sans désinstaller l'application.
CHANNEL_URGENT = "tonde_queue_urgent_v2"
CHANNEL_PROGRESS = "tonde_queue_progress_v2"

# Canal intermédiaire (application mobile >= 1.2) : bannière et son court du
# système, sans la sonnerie d'appel. « Vous êtes le prochain » doit se voir
# application fermée, sans que le client croie être appelé.
CHANNEL_ALERT = "tonde_queue_alerts_v1"
_ALERT_TYPES = frozenset({
    "next_in_line",
    "turn_approaching",
    "absent",
    "expired",
    "cancelled",
    "transferred",
})

# Sonnerie d'appel, livrée dans `android/app/src/main/res/raw/ticket_called.mp3`.
# Le nom est celui de la ressource, sans extension : c'est ce qu'attend FCM.
URGENT_SOUND = "ticket_called"

# Motif de vibration de l'appel, en secondes (format Duration de l'API v1).
# Il reproduit exactement `LocalNotificationService.urgentVibrationPattern` :
# trois impulsions longues, reconnaissables en poche.
URGENT_VIBRATION = ["0s", "0.4s", "0.22s", "0.4s", "0.22s", "0.4s"]

# Petite icône de la barre d'état. Monochrome et dédiée : l'icône de lancement,
# rendue en aplat blanc, apparaîtrait comme un carré.
SMALL_ICON = "ic_stat_tonde"

# Couleur d'accent affichée à côté de l'icône.
BRAND_COLOR = "#1E293B"

# Durée de conservation par FCM quand l'appareil est hors ligne. Un appel garde
# 5 minutes : au-delà, le ticket a été rendu et la notification induirait en
# erreur. La progression, elle, reste utile plus longtemps.
URGENT_TTL_SECONDS = 300
DEFAULT_TTL_SECONDS = 3600


def build_message(
    token: str, title: str, body: str, data: dict[str, str] | None = None
) -> dict:
    """
    Construit le message FCM v1 complet pour un appareil.

    Séparé de l'envoi pour être vérifiable sans réseau : la forme du message
    est un contrat avec l'application mobile, pas un détail d'implémentation.
    """
    payload = {k: str(v) for k, v in (data or {}).items()}
    urgent = payload.get("type") in _URGENT_TYPES
    alert = not urgent and payload.get("type") in _ALERT_TYPES
    ticket_id = payload.get("ticket_id")
    # Un fil par ticket : les notifications d'une même file se remplacent au
    # lieu de s'empiler (« encore 5 personnes », puis « 4 », puis « 3 »…).
    thread = f"ticket-{ticket_id}" if ticket_id else "tonde"

    android_notification: dict = {
        "channel_id": (
            CHANNEL_URGENT if urgent else CHANNEL_ALERT if alert else CHANNEL_PROGRESS
        ),
        "icon": SMALL_ICON,
        "color": BRAND_COLOR,
        # Lisible sans déverrouiller : le numéro et le guichet ne sont pas
        # sensibles, et devoir déverrouiller fait rater son tour.
        "visibility": "PUBLIC",
        # Nécessaire pour que le clic soit remonté à l'application lorsqu'elle
        # est en arrière-plan.
        "click_action": "FLUTTER_NOTIFICATION_CLICK",
        "tag": thread,
        "notification_priority": (
            "PRIORITY_MAX" if urgent else "PRIORITY_HIGH" if alert else "PRIORITY_DEFAULT"
        ),
    }

    # Sonnerie et vibration ne concernent que l'appel : une mise à jour de
    # position qui sonne est une gêne. Les champs sont OMIS plutôt que mis à
    # `None` — l'API v1 refuse une valeur nulle là où elle attend une chaîne.
    if urgent:
        # Portées par le message, pas par l'application : téléphone verrouillé
        # ou application fermée, aucun code Dart ne tourne — seul le système
        # affiche la notification, avec ce que ce bloc lui dit.
        android_notification["sound"] = URGENT_SOUND
        android_notification["default_sound"] = False
        # `vibrate_timings` n'est honoré que si les valeurs par défaut sont
        # désactivées : sinon Android substitue son propre motif.
        android_notification["default_vibrate_timings"] = False
        android_notification["vibrate_timings"] = URGENT_VIBRATION
    elif alert:
        # Son et vibration par défaut du système : on attire l'oeil sans
        # imiter l'appel.
        android_notification["default_sound"] = True
        android_notification["default_vibrate_timings"] = True
    else:
        # Le canal de progression est muet et immobile (voir
        # `LocalNotificationService`) : on le dit aussi ici pour le cas où
        # Android devrait créer le canal lui-même.
        android_notification["default_sound"] = False
        android_notification["default_vibrate_timings"] = False

    return {
        "token": token,
        "notification": {"title": title, "body": body},
        "data": payload,
        "android": {
            # HIGH réveille l'appareil même en veille : sans cela, un téléphone
            # en Doze reçoit l'appel plusieurs minutes après le guichet.
            "priority": "HIGH",
            "ttl": f"{URGENT_TTL_SECONDS if urgent else DEFAULT_TTL_SECONDS}s",
            "notification": android_notification,
        },
        # iOS : même intention, autre vocabulaire. `time-sensitive` traverse le
        # mode Concentration, ce qui est exactement le besoin d'un appel.
        "apns": {
            "headers": {"apns-priority": "10" if urgent else "5"},
            "payload": {
                "aps": {
                    "sound": "default",
                    "thread-id": thread,
                    "interruption-level": (
                        "time-sensitive" if urgent else "active"
                    ),
                }
            },
        },
    }


def _retry_delay(attempt: int, response: httpx.Response | None = None) -> float:
    """
    Délai avant le réessai [attempt] (1-indexé).

    `Retry-After` est prioritaire quand FCM le fournit : Google sait mieux que
    nous quand son quota se libère. La gigue évite qu'une rafale d'envois
    reparte toute au même instant et se fasse limiter de nouveau.
    """
    if response is not None:
        raw = response.headers.get("Retry-After")
        if raw:
            try:
                return min(float(raw), _MAX_RETRY_DELAY_SECONDS)
            except ValueError:
                pass
    base = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
    return min(base, _MAX_RETRY_DELAY_SECONDS) + random.uniform(0, 0.25)


def _error_status(response: httpx.Response) -> str:
    """Code d'erreur FCM (`UNREGISTERED`, `QUOTA_EXCEEDED`…), ou chaîne vide."""
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return ""
    status = error.get("status")
    return status if isinstance(status, str) else ""


def _is_invalid_token(response: httpx.Response, status: str) -> bool:
    """
    Vrai si FCM dit que **ce jeton** n'existe plus.

    On ne se fie pas à `INVALID_ARGUMENT` seul : ce code sort aussi quand le
    message lui-même est malformé, et le prendre pour un jeton mort
    supprimerait les appareils de tous les utilisateurs à la première
    régression de format. Seuls les marqueurs propres au jeton comptent.
    """
    text = response.text.lower()
    return (
        status in ("UNREGISTERED", "NOT_FOUND")
        or "unregistered" in text
        or "registration token" in text
    )


async def send_push(token: str, title: str, body: str, data: dict[str, str] | None = None) -> None:
    """
    Envoie une notification push à un appareil.

    Les réponses transitoires de FCM (429, 5xx) sont rejouées jusqu'à
    [_MAX_ATTEMPTS] fois : sans cela, une rafale de notifications perdait
    silencieusement les messages que Google n'avait pas encore acceptés.

    Args:
        token: Jeton FCM de l'appareil
        title: Titre de la notification
        body: Texte de la notification
        data: Données transmises à l'application (valeurs obligatoirement en chaînes)

    Raises:
        FcmNotConfigured: Firebase non configuré (hors développement)
        FcmTokenInvalid: Jeton d'appareil expiré ou inconnu
        FcmDeliveryError: Autre échec d'envoi
    """
    if settings.is_development:
        logger.info(f"[FCM DEV] → {token[:20]}... title={title}")
        return

    message = {"message": build_message(token, title, body, data)}
    url = (
        f"https://fcm.googleapis.com/v1/projects/"
        f"{settings.FIREBASE_PROJECT_ID}/messages:send"
    )

    # Un seul client pour toutes les tentatives : la connexion TLS est payée
    # une fois, pas à chaque réessai.
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                access_token = await _access_token(client)
                response = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {access_token}"},
                    json=message,
                )
            except FcmNotConfigured:
                raise
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                # Panne réseau ou échange de jeton refusé : on ne réessaie pas.
                # Le guichet attend cette réponse pour appeler le client
                # suivant ; trois délais de dix secondes le bloqueraient plus
                # longtemps que la panne elle-même.
                raise FcmDeliveryError(f"Échec d'appel FCM : {exc}") from exc

            if response.status_code == 200:
                return

            status = _error_status(response)
            if response.status_code in (400, 404) and _is_invalid_token(response, status):
                raise FcmTokenInvalid(f"Jeton FCM invalide : {response.text[:200]}")

            if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_ATTEMPTS:
                delay = _retry_delay(attempt, response)
                logger.warning(
                    f"[FCM] {response.status_code} {status or 'transitoire'} — "
                    f"réessai dans {delay:.1f}s [{attempt}/{_MAX_ATTEMPTS - 1}]"
                )
                await asyncio.sleep(delay)
                continue

            raise FcmDeliveryError(
                f"FCM a répondu {response.status_code} : {response.text[:200]}"
            )

    raise FcmDeliveryError("Échec d'envoi FCM après plusieurs tentatives")
