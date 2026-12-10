"""
Lot 3 — Notifications dans la langue du client.

Ce que ces tests protègent, dans l'ordre d'importance :

1. Chacun des 9 événements a ses 3 traductions (fr, en, rn). Un oubli de clé
   ne doit pas se transformer en message vide ou en clé Python affichée au client.
2. Chaque texte tient en UN segment GSM-7 : au-delà, l'opérateur facture deux
   SMS et le client reçoit un message coupé au pire endroit.
3. Une langue absente ou inconnue replie sur le français — jamais une keyerror
   silencieuse, jamais un message vide.
4. Aucun texte de notification ne subsiste en dur dans notification_service.py :
   le catalogue est la source unique, sinon la traduction est contournée.
"""
import ast
from pathlib import Path

import pytest

from app.services.notification_templates import (
    EVENTS,
    LANGUAGES,
    TEMPLATES,
    TITLES,
    gsm7_segments,
    render,
    template_for,
)

ROOT = Path(__file__).resolve().parents[1]

# Valeurs réalistes pour mesurer les segments (le pire cas raisonnable).
CONTEXT = {
    "ticket_number": "A-001",
    "counter_name": "Guichet 1",
    "seconds_left": 60,
    "wait_minutes": 45,
    "minutes_left": 120,
    "people_ahead": 3,
    "reason": "cloture par l'agence",
}


# ── 1. Complétude du catalogue ────────────────────────────────────────────────

def test_catalogue_couvre_tous_les_evenements_et_trois_langues():
    """Aucun événement ne doit manquer sa traduction : le client lit en direct."""
    assert len(EVENTS) == 11
    assert set(LANGUAGES) == {"fr", "en", "rn"}
    for event in EVENTS:
        for language in LANGUAGES:
            template = template_for(event, language)
            assert template, f"template manquant : {event}/{language}"
            assert "{ticket_number}" in template, f"numéro absent : {event}/{language}"


def test_rendu_ne_laisse_aucune_accolade():
    """Un placeholder oublié s'afficherait tel quel au client."""
    for event in EVENTS:
        for language in LANGUAGES:
            rendered = render(event, language, **CONTEXT)
            assert "{" not in rendered and "}" not in rendered
            assert "A-001" in rendered


# ── 2. Segments GSM-7 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("language", LANGUAGES)
def test_un_seul_segment_par_evenement_et_par_langue(event, language):
    """Un accusé de réception clarifie : '—' (U+2014) bascule en UCS-2 (70 car.)."""
    text = render(event, language, **CONTEXT)
    assert gsm7_segments(text) == 1, (
        f"{event}/{language} fait {gsm7_segments(text)} segments : {text}"
    )


def test_compteur_gsm7_distingue_les_cas_connus():
    """Le compteur est testé sur ses trois règles : GSM-7, extension, UCS-2."""
    assert gsm7_segments("A" * 160) == 1
    assert gsm7_segments("A" * 161) == 2
    # '{' fait partie de l'extension GSM -> 2 septets par caractère.
    assert gsm7_segments("{" * 80) == 1
    assert gsm7_segments("{" * 81) == 2
    # Le tiret cadratin n'est pas dans GSM-7 : bascule UCS-2 (70 caractères).
    assert gsm7_segments("—" * 70) == 1
    assert gsm7_segments("—" * 71) == 2


# ── 3. Repli de langue ────────────────────────────────────────────────────────

@pytest.mark.parametrize("language", [None, "", "xx", "sw", "FR"])
def test_langue_inconnue_replie_sur_francais(language):
    """`sw` est accepté par PATCH /auth/me : il doit recevoir du français."""
    assert template_for("ticket_called", language) == template_for("ticket_called", "fr")
    assert render("ticket_called", language, **CONTEXT) == render(
        "ticket_called", "fr", **CONTEXT
    )


def test_evenement_inconnu_replie_sur_une_chaine_sure():
    """Une clé inconnue ne doit pas lever d'exception dans le chemin d'envoi."""
    assert template_for("inconnu", "fr") == template_for("ticket_called", "fr")


def test_estimation_cout_segment():
    """Le coût estimé compte les segments × destinataires et l'encodage."""
    from app.services.notification_templates import estimate_sms_cost

    court = estimate_sms_cost("A" * 100, recipients=3)
    assert court == {
        "segments": 1, "recipients": 3, "total_segments": 3, "encoding": "gsm7",
    }
    long_ucs2 = estimate_sms_cost("—" * 100, recipients=2)
    assert long_ucs2["segments"] == 2
    assert long_ucs2["total_segments"] == 4
    assert long_ucs2["encoding"] == "ucs2"


# ── 4. Source unique des textes ───────────────────────────────────────────────

def test_aucun_texte_de_notification_en_dur_dans_le_service():
    """Aucune chaîneutable au client ne doit rester dans le service.

    On inspecte l'AST plutôt que le texte brut : les docstrings (« Service
    terminé : notification in-app… ») ne sont pas des messages envoyés et ne
    doivent pas faire échouer le test.
    """
    source = (ROOT / "app/services/notification_service.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                docstrings.add(doc)

    sent = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.value not in docstrings
    ]

    # Toute chaîne métier assez longue et absente du catalogue est suspecte :
    # une nouvelle formulation ('Votre numéro', 'Merci de votre visite', ...)
    # ne doit pas échapper au test sous prétexte qu'elle n'était pas listée.
    business_words = (
        "ticket", "guichet", "appel", "absent", "annul", "attente", "visite",
        "service", "numéro", "rendez-vous", "présentez",
    )
    catalogue = set()
    for texts in (TEMPLATES, TITLES):
        for lang_texts in texts.values():
            catalogue.update(lang_texts.values())

    for text in sent:
        lowered = text.lower()
        if len(text) > 20 and any(word in lowered for word in business_words):
            assert text in catalogue, (
                f"texte de client en dur hors catalogue : {text!r}"
            )


def test_les_huit_evenements_sont_cables_dans_le_service():
    """Les templates cancelled/transferred créés doivent être utilisés."""
    source = (ROOT / "app/services/notification_service.py").read_text(encoding="utf-8")
    for event in EVENTS:
        assert f'"{event}"' in source or f"'{event}'" in source, (
            f"événement de catalogue non utilisé : {event}"
        )
