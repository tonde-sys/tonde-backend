"""
Tests des pages légales publiques et de leur éditeur.

Google Play exige une URL publique de politique de confidentialité : les pages
publiques ne doivent jamais être protégées par JWT. Elles lisent un cache
mémoire rempli au démarrage, avec repli sur les textes du code, donc elles ne
dépendent pas de PostgreSQL pour répondre.

L'éditeur `/legal/admin` est réservé aux `super_admin`. Ses écritures sont
testées avec la fixture `api` (SQLite en mémoire + vrai Redis).
"""
import httpx
import pytest

from app.main import app
from app.models.user import UserRole
from app.services import legal_store
from tests.http_helpers import (  # noqa: F401  (fixtures importées par nom)
    api,
    auth,
    make_user,
    real_redis,
)


@pytest.fixture(autouse=True)
def _clear_legal_cache():
    """Évite qu'une publication d'un test fuite dans le suivant."""
    legal_store.clear_cache()
    yield
    legal_store.clear_cache()


async def _get(path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/legal", ["Informations légales", "/legal/privacy"]),
        ("/legal/privacy", ["Politique de confidentialité", "Vos droits", "Supprimer mon compte"]),
        ("/legal/terms", ["Conditions d'utilisation", "Comportements interdits"]),
        ("/legal/notice", ["Mentions legales", "Editeur", "Hebergement"]),
        ("/legal/licenses", ["Licences", "propriété exclusive"]),
    ],
)
async def test_page_legale_publique(path, expected):
    response = await _get(path)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    for fragment in expected:
        assert fragment in response.text


@pytest.mark.asyncio
async def test_placeholders_sont_visibles():
    """Tant que l'identité légale n'est pas renseignée, elle doit rester explicite."""
    response = await _get("/legal/notice")
    assert response.status_code == 200
    assert "[NOM LEGAL A REMPLACER]" in response.text


@pytest.mark.asyncio
async def test_editeur_et_feuille_de_style_sont_publics():
    page = await _get("/legal/admin")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "Pages légales" in page.text
    assert page.headers.get("cache-control") == "no-store"

    css = await _get("/legal/style.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert "border-collapse" in css.text


@pytest.mark.asyncio
async def test_edition_reservee_au_super_admin(api, db_session):
    client = await make_user(db_session, role=UserRole.CLIENT)
    assert (await api.get("/api/v1/legal/admin/pages")).status_code == 401
    assert (
        await api.get("/api/v1/legal/admin/pages", headers=auth(client))
    ).status_code == 403

    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN)
    response = await api.get("/api/v1/legal/admin/pages", headers=auth(admin))
    assert response.status_code == 200
    pages = response.json()
    assert [page["slug"] for page in pages] == ["privacy", "terms", "notice", "licenses"]
    assert all(page["is_custom"] is False for page in pages)


@pytest.mark.asyncio
async def test_brouillon_invisible_puis_publication(api, db_session):
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN)
    headers = auth(admin)

    draft_body = "<h2>Version de test</h2><p>Contenu <strong>personnalisé</strong>.</p>"
    draft = await api.put(
        "/api/v1/legal/admin/pages/privacy",
        headers=headers,
        json={"title": "Confidentialité test", "body": draft_body, "revision": 0},
    )
    assert draft.status_code == 200, draft.text
    saved = draft.json()
    assert saved["revision"] == 1
    assert saved["is_published"] is False

    # Le brouillon ne doit pas être servi au public.
    public = await _get("/legal/privacy")
    assert "Version de test" not in public.text

    published = await api.post(
        "/api/v1/legal/admin/pages/privacy/publish",
        headers=headers,
        json={"title": "Confidentialité test", "body": draft_body, "revision": 1},
    )
    assert published.status_code == 200, published.text
    assert published.json()["is_published"] is True

    public = await _get("/legal/privacy")
    assert "Version de test" in public.text
    assert "Confidentialité test" in public.text

    # Deux onglets ouverts : la révision 1 est désormais périmée.
    stale = await api.put(
        "/api/v1/legal/admin/pages/privacy",
        headers=headers,
        json={"title": "Écrasement", "body": "<p>Écrasement</p>", "revision": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "LEGAL_REVISION_CONFLICT"

    reset = await api.delete("/api/v1/legal/admin/pages/privacy", headers=headers)
    assert reset.status_code == 200
    public = await _get("/legal/privacy")
    assert "Version de test" not in public.text
    assert "Vos droits" in public.text


@pytest.mark.asyncio
async def test_html_dangereux_est_nettoye(api, db_session):
    admin = await make_user(db_session, role=UserRole.SUPER_ADMIN)
    headers = auth(admin)
    body = (
        "<script>alert('xss')</script>"
        '<h2>Section sûre</h2><p onclick="evil()">Texte</p>'
        '<a href="javascript:alert(1)">Lien</a>'
        "<table><tr><td colspan=\"2\">Cellule</td></tr></table>"
    )
    response = await api.post(
        "/api/v1/legal/admin/pages/notice/publish",
        headers=headers,
        json={"title": "<img src=x onerror=alert(1)>", "body": body},
    )
    assert response.status_code == 200, response.text
    cleaned = response.json()["body"]
    assert "script" not in cleaned.lower()
    assert "onclick" not in cleaned
    assert "javascript:" not in cleaned
    assert "<h2>Section sûre</h2>" in cleaned
    assert 'colspan="2"' in cleaned

    public = await _get("/legal/notice")
    assert "alert('xss')" not in public.text
    assert "javascript:" not in public.text
    assert "<img src=x" not in public.text
    assert "&lt;img src=x" in public.text
    assert "Section sûre" in public.text
