"""
Catalogue des textes de notification, par événement et par langue.

Pourquoi un catalogue unique plutôt que des f-strings dans le service :

- Un client kirundi recevait son alerte d'appel en français, au moment précis
  où il doit se lever. `users.language` existait déjà mais n'était jamais lu.
- Un texte divergent entre le SMS, le push et l'in-app donne au client trois
  versions du même événement. Ici, une seule source alimente les trois canaux.
- Les gardes de ce module (complétude, segment GSM-7) sont exécutées par les
  tests : une traduction oubliée ou un message trop long casse la CI, pas la
  production.

Choix GSM-7 : le tiret cadratin `—`, bien que présent dans les textes initiaux,
n'appartient pas à l'alphabet GSM 03.38. Sa présence bascule tout le SMS en
UCS-2 (70 caractères par segment au lieu de 160 septets). Tous les textes
ci-dessous utilisent donc un tiret ASCII, sans accent superflu.
"""
from datetime import datetime, timezone

# Langues du catalogue. `sw` est accepté par PATCH /auth/me mais n'a pas encore
# de traductions : il replie sur le français (voir `template_for`).
LANGUAGES = ("fr", "en", "rn")
DEFAULT_LANGUAGE = "fr"

# Les événements traduits du service. `cancelled` et `transferred` n'avaient pas
# encore de texte ; `eta_milestone` couvre les rappels « il vous reste 2h/1h/30min ».
EVENTS = (
    "ticket_called",
    "absent_warning",
    "absent",
    "expired",
    "cancelled",
    "transferred",
    "done",
    "long_wait",
    "eta_milestone",
    "next_in_line",
    "turn_approaching",
)

# Chaque template est une chaîne `%`-formatable. Les placeholders sont volontai-
# rement en anglais (clés stables) et limités à ceux que le service fournit.
TEMPLATES: dict[str, dict[str, str]] = {
    "ticket_called": {
        "fr": "TONDE - Votre ticket {ticket_number} est appele au guichet {counter_name}. Presentez-vous maintenant.",
        "en": "TONDE - Your ticket {ticket_number} is called at counter {counter_name}. Please come now.",
        "rn": "TONDE - Itike yawe {ticket_number} irahamagarirwa kuri guichet {counter_name}. Uze ubu.",
    },
    "absent_warning": {
        "fr": "Ticket {ticket_number}: rendez-vous au guichet {counter_name} dans {seconds_left} s, sinon il sera passe.",
        "en": "Ticket {ticket_number}: go to counter {counter_name} in {seconds_left} s, or it will be missed.",
        "rn": "Itike {ticket_number}: uze kuri guichet {counter_name} mumasegonda {seconds_left}, naho izasibwa.",
    },
    "absent": {
        "fr": "TONDE - Vous etes declare absent pour le ticket {ticket_number}. Vous pouvez revenir en file depuis l'application.",
        "en": "TONDE - You were marked absent for ticket {ticket_number}. You can rejoin the queue in the app.",
        "rn": "TONDE - Wavuzwe ko udahari kuri itike {ticket_number}. Us Subira mu murongo muri application.",
    },
    "expired": {
        "fr": "TONDE - Votre ticket {ticket_number} a ete annule : {reason}. Vous pouvez reprendre un numero a la reopening.",
        "en": "TONDE - Your ticket {ticket_number} was cancelled: {reason}. You can get a new number when reopened.",
        "rn": "TONDE - Itike yawe {ticket_number} yasubijwe: {reason}. Ushobora gufata indi nimero igihe yongera gufungurwa.",
    },
    "cancelled": {
        "fr": "TONDE - Votre ticket {ticket_number} a ete annule : {reason}. Consultez l'application pour la suite.",
        "en": "TONDE - Your ticket {ticket_number} was cancelled: {reason}. Check the app for next steps.",
        "rn": "TONDE - Itike yawe {ticket_number} yasubijwe: {reason}. Reba muri application kugirango ukomeze.",
    },
    "transferred": {
        "fr": "TONDE - Votre ticket {ticket_number} a ete transfere au guichet {counter_name}. Presentez-vous la.",
        "en": "TONDE - Your ticket {ticket_number} was transferred to counter {counter_name}. Please go there.",
        "rn": "TONDE - Itike yawe {ticket_number} yimuriwe kuri guichet {counter_name}. Uze aho.",
    },
    "done": {
        "fr": "TONDE - Service termine pour votre ticket {ticket_number}. Merci de votre visite !",
        "en": "TONDE - Service completed for your ticket {ticket_number}. Thank you for visiting!",
        "rn": "TONDE - Serivisi yawe kuri itike {ticket_number} irangiye. Murakoze kudusura!",
    },
    "long_wait": {
        "fr": "TONDE - Votre ticket {ticket_number} attend depuis {wait_minutes} min. Vous serez appele prochainement. Restez disponible.",
        "en": "TONDE - Your ticket {ticket_number} has waited {wait_minutes} min. You will be called soon. Stay available.",
        "rn": "TONDE - Itike yawe {ticket_number} imaze {wait_minutes} min. Iza kuhamagarwa vuba. Ube hafi.",
    },
    "eta_milestone": {
        "fr": "TONDE - Il vous reste environ {minutes_left} min pour le ticket {ticket_number}. Restez disponible.",
        "en": "TONDE - About {minutes_left} min left for ticket {ticket_number}. Stay available.",
        "rn": "TONDE - Hari iminota {minutes_left} isigaye kuri itike yawe {ticket_number}. Beza hafi.",
    },
    # Tete de file : push + in-app seulement (aucun SMS, aucun cout).
    "next_in_line": {
        "fr": "TONDE - Vous etes le prochain avec le ticket {ticket_number}. Restez pres des guichets.",
        "en": "TONDE - You're next with ticket {ticket_number}. Stay close to the counters.",
        "rn": "TONDE - Ni wewe ukurikira n'itike {ticket_number}. Guma hafi y'amadirishya.",
    },
    "turn_approaching": {
        "fr": "TONDE - Votre tour approche : plus que {people_ahead} avant le ticket {ticket_number}. Rapprochez-vous des guichets.",
        "en": "TONDE - Your turn is near: only {people_ahead} ahead of ticket {ticket_number}. Head to the counters.",
        "rn": "TONDE - Hasigaye abantu {people_ahead} imbere y'itike {ticket_number}. Egera amadirishya.",
    },
}

# Titres des notifications push / in-app. Ils ne sont pas des SMS, mais doivent
# suivre la langue du client pour que l'écran verrouillé soit cohérent.
TITLES: dict[str, dict[str, str]] = {
    "ticket_called": {
        "fr": "Ticket {ticket_number} appele",
        "en": "Ticket {ticket_number} called",
        "rn": "Itike {ticket_number} irahamagarirwa",
    },
    "absent_warning": {
        "fr": "Ticket {ticket_number} - presentez-vous",
        "en": "Ticket {ticket_number} - come now",
        "rn": "Itike {ticket_number} - uze ubu",
    },
    "absent": {
        "fr": "Absent - {ticket_number}",
        "en": "Absent - {ticket_number}",
        "rn": "Udahari - {ticket_number}",
    },
    "expired": {
        "fr": "Ticket annule - {ticket_number}",
        "en": "Ticket cancelled - {ticket_number}",
        "rn": "Itike yasubijwe - {ticket_number}",
    },
    "cancelled": {
        "fr": "Ticket annule - {ticket_number}",
        "en": "Ticket cancelled - {ticket_number}",
        "rn": "Itike yasubijwe - {ticket_number}",
    },
    "transferred": {
        "fr": "Ticket transfere - {ticket_number}",
        "en": "Ticket transferred - {ticket_number}",
        "rn": "Itike yimuriwe - {ticket_number}",
    },
    "done": {
        "fr": "Service termine - {ticket_number}",
        "en": "Service completed - {ticket_number}",
        "rn": "Serivisi irangiye - {ticket_number}",
    },
    "long_wait": {
        "fr": "Longue attente - {ticket_number}",
        "en": "Long wait - {ticket_number}",
        "rn": "Kurindira kure - {ticket_number}",
    },
    "eta_milestone": {
        "fr": "Rappel - {ticket_number}",
        "en": "Reminder - {ticket_number}",
        "rn": "Kwibutsa - {ticket_number}",
    },
    "next_in_line": {
        "fr": "Vous etes le prochain - {ticket_number}",
        "en": "You're next - {ticket_number}",
        "rn": "Ni wewe ukurikira - {ticket_number}",
    },
    "turn_approaching": {
        "fr": "Votre tour approche - {ticket_number}",
        "en": "Your turn is near - {ticket_number}",
        "rn": "Uru rwawe ruregereje - {ticket_number}",
    },
}

# ── Alphabet GSM 03.38 ────────────────────────────────────────────────────────
# Table de base (un septet par caractère). Les caractères de l'extension
# (dont '{', '}', '\\', '[', ']', '~', '|', '^', '€') consomment deux septets.
_GSM_BASE = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ"
    "ÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM_EXTENSION = frozenset("^{}\\[~]|€")


def _is_gsm7(text: str) -> bool:
    """Vrai si tous les caractères appartiennent à la table GSM-7 (base ou extension)."""
    return all(c in _GSM_BASE or c in _GSM_EXTENSION for c in text)


def gsm7_segments(text: str) -> int:
    """
    Nombre de segments nécessaires pour envoyer `text` en SMS.

    Un message GSM-7 tient 160 septets par segment (153 en concaténé, la
    différence servant à l'en-tête d'assemblage). Un message contenant un seul
    caractère hors GSM-7 bascule en UCS-2 : 70 unités de code par segment.

    On compte le cas segment unique pour rester simple et conservateur : c'est
    le seuil que les templates doivent respecter.
    """
    if not text:
        return 0
    if _is_gsm7(text):
        septets = sum(2 if c in _GSM_EXTENSION else 1 for c in text)
        return max(1, (septets + 159) // 160)
    return max(1, (len(text) + 69) // 70)


def _resolve_language(language: str | None) -> str:
    """Langue normalisée, avec repli français (source unique du repli)."""
    lang = (language or DEFAULT_LANGUAGE).lower()
    return lang if lang in LANGUAGES else DEFAULT_LANGUAGE


def template_for(event: str, language: str | None) -> str:
    """
    Retourne le template d'un événement dans une langue, avec repli français.

    Une langue absente, vide, inconnue (`sw`) ou mal casing (`FR`) replie sur
    le français plutôt que de lever KeyError : le SMS doit toujours partir.
    """
    lang = _resolve_language(language)
    if event not in TEMPLATES:
        # Événement inconnu : on ne laisse pas une clé Python fuir au client.
        event = "ticket_called"
    return TEMPLATES[event][lang]


def title_for(event: str, language: str | None, **context) -> str:
    """Titre du push / in-app dans la langue du client, avec le même repli."""
    lang = _resolve_language(language)
    if event not in TITLES:
        event = "ticket_called"
    return TITLES[event][lang].format(**context)


def render(event: str, language: str | None, **context) -> str:
    """Corps du message prêt à envoyer, dans la langue du client."""
    return template_for(event, language).format(**context)


def estimate_sms_cost(message: str, recipients: int = 1) -> dict:
    """Coût estimé d'un envoi, journalisé avant la passerelle SMS."""
    segments = gsm7_segments(message)
    return {
        "segments": segments,
        "recipients": recipients,
        "total_segments": segments * recipients,
        "encoding": "gsm7" if _is_gsm7(message) else "ucs2",
    }


def utc_now() -> datetime:
    """Horodatage unique pour les tests et les journaux (UTC explicite)."""
    return datetime.now(timezone.utc)
