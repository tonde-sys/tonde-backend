"""
Règles de temps du moteur de file — extrait de `app/services/ticket_service.py`.

Ce module contient uniquement des fonctions pures sur les dates et le fuseau du
Burundi, plus la règle d'ouverture d'une agence. Il ne touche ni à la base ni à
Redis, et ne dépend d'aucun service : il peut être testé seul.

`ticket_service.py` réexporte ces noms pour que les imports existants
(`from app.services.ticket_service import is_branch_open_now, BURUNDI_TZ, …`)
continuent de fonctionner.
"""
from datetime import datetime, timedelta, timezone

from app.models.branch import Branch

# Burundi = Africa/Bujumbura = UTC+2, sans heure d'été.
# La séquence de tickets repart à 1 à minuit HEURE LOCALE (pas minuit UTC).
BURUNDI_TZ = timezone(timedelta(hours=2))

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


# ══ Fonctions utilitaires pures ═══════════════════════════════════════════════

def as_utc(value: datetime) -> datetime:
    """Rend une date « aware » en UTC (SQLite renvoie des dates naïves : on les suppose UTC)."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def iso_utc(value: datetime | None) -> str | None:
    """Date ISO 8601 explicitement en UTC (avec décalage), ou None."""
    return as_utc(value).isoformat() if value is not None else None


def to_epoch_ms(value: datetime) -> int:
    """Convertit une date en millisecondes depuis l'epoch (base du score Redis)."""
    return int(as_utc(value).timestamp() * 1000)


def is_within_window(now_hhmm: str, opens: str | None, closes: str | None) -> bool:
    """
    Indique si une heure HH:MM tombe dans la fenêtre [opens, closes].

    Les chaînes sont zéro-complétées (HH:MM), donc la comparaison lexicographique
    est équivalente à la comparaison chronologique.

    Cas particuliers :
      - `opens == closes` → journée entière (convention « 00:00 → 00:00 ») ;
      - `opens > closes`  → créneau de nuit (ex. 22:00 → 02:00), qui enjambe minuit ;
      - valeur absente    → pas de contrainte (ouvert).

    Args:
        now_hhmm: Heure à tester, format HH:MM
        opens: Heure d'ouverture, format HH:MM
        closes: Heure de fermeture, format HH:MM
    """
    if not opens or not closes:
        return True
    if opens == closes:
        return True
    if opens < closes:
        return opens <= now_hhmm <= closes
    # Créneau de nuit : ouvert avant minuit OU après minuit
    return now_hhmm >= opens or now_hhmm <= closes


def is_branch_open_now(branch: Branch, now_local: datetime | None = None) -> bool:
    """
    Indique si une branch accepte des tickets à cet instant.

    Conditions, dans l'ordre :
      1. la branch est active ET ouverte (interrupteur manuel) ;
      2. si `operating_hours` est configuré, l'instant tombe dans le créneau du jour
         (un jour absent de `operating_hours` signifie « fermé ce jour-là ») ;
      3. sinon, l'instant tombe dans la fenêtre globale `opens_at` → `closes_at`.

    Le point 3 est le repli documenté par le modèle (`Branch.operating_hours` :
    « Si NULL, on utilise opens_at/closes_at comme horaire global »). Il était
    absent : une branch sans `operating_hours` acceptait des tickets 24 h/24, y
    compris la nuit et les jours de fermeture, en ignorant complètement les
    horaires saisis par l'administrateur.

    Args:
        branch: La branch à tester
        now_local: Instant à tester, en heure du Burundi (défaut : maintenant)
    """
    if not (branch.is_active and branch.is_open):
        return False

    now_local = now_local or datetime.now(BURUNDI_TZ)
    now_hhmm = now_local.strftime("%H:%M")

    hours = branch.operating_hours
    if hours:
        slot = hours.get(WEEKDAYS[now_local.weekday()])
        if not slot:
            return False
        return is_within_window(now_hhmm, slot.get("open"), slot.get("close"))

    return is_within_window(now_hhmm, branch.opens_at, branch.closes_at)
