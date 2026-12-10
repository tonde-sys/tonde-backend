"""
Pages légales publiques TONDE — /legal/... et éditeur /legal/admin.

Les pages publiques sont servies par l'API : elles donnent une URL stable à
fournir aux stores (Google Play exige une URL de politique de confidentialité)
et aux utilisateurs, sans dépendre d'un site séparé.

Le contenu publié vient de `legal_documents` (cache mémoire rempli au
démarrage). Tant qu'aucune version n'a été publiée, le texte par défaut de
`app/services/legal_defaults.py` est servi.

L'éditeur `/legal/admin` est réservé aux comptes `super_admin` : la page HTML
est publique (formulaire de connexion), mais toutes les écritures passent par
`/api/v1/legal/admin` avec un JWT et un contrôle de rôle.
"""
from __future__ import annotations

import html
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_super_admin
from app.models.legal_document import LegalDocument
from app.models.user import User
from app.schemas.legal import LegalPageOut, LegalPageSummary, LegalPageUpdate
from app.services import legal_store
from app.services.legal_defaults import DEFAULTS, INDEX_BODY, SLUGS, UPDATED

router = APIRouter(tags=["⚖️ Informations légales"])
admin_router = APIRouter(prefix="/api/v1/legal/admin", tags=["⚖️ Pages légales"])

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_ADMIN_PAGE = _STATIC_DIR / "legal_admin.html"

CSS = """
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
       line-height: 1.65; color: #1e293b; background: #f8fafc; }
main { max-width: 820px; margin: 0 auto; padding: 32px 20px 80px; }
header { border-bottom: 4px solid #2563eb; margin-bottom: 28px; padding-bottom: 14px; }
h1 { color: #2563eb; font-size: 2rem; margin: 0 0 6px; }
h2 { margin-top: 34px; font-size: 1.22rem; color: #1e293b; }
p, li { font-size: 1rem; }
a { color: #2563eb; }
nav a { display: inline-block; margin: 0 14px 8px 0; }
table { border-collapse: collapse; width: 100%; margin: 16px 0; background: white; }
th, td { border: 1px solid #cbd5e1; padding: 9px 11px; text-align: left; vertical-align: top; }
th { background: #eff6ff; }
.notice { background: #fffbeb; border-left: 4px solid #d97706; padding: 12px 16px; margin: 18px 0; }
.meta { color: #64748b; font-size: .9rem; }
@media (prefers-color-scheme: dark) {
  body { color: #e2e8f0; background: #0f172a; }
  h2 { color: #f1f5f9; }
  table { background: #1e293b; }
  th { background: #1e3a8a; }
  th, td { border-color: #475569; }
  .notice { background: #422006; }
}
"""


def _page(title: str, body: str) -> HTMLResponse:
    safe_title = html.escape(title, quote=True)
    document = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title} — TONDE</title>
<meta name="description" content="{safe_title} — plateforme TONDE de gestion des files d'attente.">
<style>{CSS}</style></head><body><main>
<header><h1>TONDE</h1><p class="meta">Votre temps a de la valeur · Dernière mise à jour : {UPDATED}</p></header>
<nav><a href="/legal">Accueil</a><a href="/legal/privacy">Confidentialité</a>
<a href="/legal/terms">Conditions d'utilisation</a><a href="/legal/notice">Mentions légales</a>
<a href="/legal/licenses">Licences</a></nav>
{body}
</main></body></html>"""
    return HTMLResponse(content=document)


def _render(slug: str) -> HTMLResponse:
    published = legal_store.get_published(slug)
    if published:
        return _page(published.title, published.body)
    default = DEFAULTS[slug]
    return _page(default.title, default.body)


# ── Pages publiques ───────────────────────────────────────────────────────────

@router.get("/legal", include_in_schema=False, response_class=HTMLResponse)
async def legal_index() -> HTMLResponse:
    return _page("Informations légales", INDEX_BODY)


@router.get("/legal/style.css", include_in_schema=False)
async def legal_style() -> Response:
    """Feuille de style partagée par les pages publiques et l'aperçu admin."""
    return Response(content=CSS, media_type="text/css")


@router.get("/legal/admin", include_in_schema=False, response_class=HTMLResponse)
async def legal_admin_page() -> FileResponse:
    # `no-store` : l'écran contient un formulaire de connexion et ne doit pas
    # rester en cache après déconnexion.
    return FileResponse(
        _ADMIN_PAGE,
        media_type="text/html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@router.get("/legal/privacy", include_in_schema=False, response_class=HTMLResponse)
async def privacy_policy() -> HTMLResponse:
    return _render("privacy")


@router.get("/legal/terms", include_in_schema=False, response_class=HTMLResponse)
async def terms_of_use() -> HTMLResponse:
    return _render("terms")


@router.get("/legal/notice", include_in_schema=False, response_class=HTMLResponse)
async def legal_notice() -> HTMLResponse:
    return _render("notice")


@router.get("/legal/licenses", include_in_schema=False, response_class=HTMLResponse)
async def licenses() -> HTMLResponse:
    return _render("licenses")


# ── API d'édition (super_admin) ───────────────────────────────────────────────

def _require_slug(slug: str) -> None:
    if slug not in DEFAULTS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "LEGAL_PAGE_NOT_FOUND", "message": "Page légale inconnue."},
        )


def _out(slug: str, row: LegalDocument | None) -> LegalPageOut:
    default = DEFAULTS[slug]
    if row is None:
        return LegalPageOut(
            slug=slug,
            title=default.title,
            body=default.body,
            published_body=None,
            published_at=None,
            updated_at=None,
            updated_by=None,
            revision=0,
            is_published=False,
            is_custom=False,
        )
    return LegalPageOut(
        slug=slug,
        title=row.title,
        body=row.draft_body,
        published_body=row.published_body,
        published_at=row.published_at,
        updated_at=row.updated_at,
        updated_by=row.updated_by,
        revision=row.revision,
        is_published=row.is_published,
        is_custom=True,
    )


async def _get_row(db: AsyncSession, slug: str) -> LegalDocument | None:
    result = await db.execute(
        select(LegalDocument).where(LegalDocument.slug == slug)
    )
    return result.scalar_one_or_none()


def _clean_or_422(title: str, body: str) -> tuple[str, str]:
    clean_title = legal_store.clean_title(title)
    clean_body = legal_store.sanitize_body(body)
    if not clean_title or not clean_body:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "EMPTY_LEGAL_CONTENT",
                "message": "Le titre et le contenu de la page ne peuvent pas être vides.",
            },
        )
    return clean_title, clean_body


def _check_revision(row: LegalDocument | None, revision: int | None) -> None:
    if row is not None and revision is not None and revision != row.revision:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "LEGAL_REVISION_CONFLICT",
                "message": (
                    "Cette page a été modifiée dans un autre onglet. "
                    "Rechargez-la avant d'enregistrer."
                ),
            },
        )


@admin_router.get("/pages", response_model=list[LegalPageSummary])
async def list_pages(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_super_admin),
) -> list[LegalPageSummary]:
    result = await db.execute(select(LegalDocument))
    rows = {row.slug: row for row in result.scalars().all()}
    summaries: list[LegalPageSummary] = []
    for slug in SLUGS:
        row = rows.get(slug)
        summaries.append(
            LegalPageSummary(
                slug=slug,
                title=row.title if row else DEFAULTS[slug].title,
                is_published=bool(row and row.is_published),
                is_custom=row is not None,
                published_at=row.published_at if row else None,
                updated_at=row.updated_at if row else None,
                updated_by=row.updated_by if row else None,
            )
        )
    return summaries


@admin_router.get("/pages/{slug}", response_model=LegalPageOut)
async def get_page(
    slug: str,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_super_admin),
) -> LegalPageOut:
    _require_slug(slug)
    return _out(slug, await _get_row(db, slug))


@admin_router.put("/pages/{slug}", response_model=LegalPageOut)
async def save_draft(
    slug: str,
    payload: LegalPageUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_super_admin),
) -> LegalPageOut:
    _require_slug(slug)
    title, body = _clean_or_422(payload.title, payload.body)
    row = await _get_row(db, slug)
    _check_revision(row, payload.revision)

    if row is None:
        row = LegalDocument(slug=slug, title=title, draft_body=body, revision=1)
        db.add(row)
    else:
        row.title = title
        row.draft_body = body
        row.revision += 1
    row.updated_by = admin.email or admin.phone
    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    return _out(slug, row)


@admin_router.post("/pages/{slug}/publish", response_model=LegalPageOut)
async def publish_page(
    slug: str,
    payload: LegalPageUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(get_current_super_admin),
) -> LegalPageOut:
    _require_slug(slug)
    title, body = _clean_or_422(payload.title, payload.body)
    row = await _get_row(db, slug)
    _check_revision(row, payload.revision)

    now = datetime.now(timezone.utc)
    if row is None:
        row = LegalDocument(slug=slug, title=title, draft_body=body, revision=1)
        db.add(row)
    else:
        row.title = title
        row.draft_body = body
        row.revision += 1
    row.published_body = body
    row.published_at = now
    row.is_published = True
    row.updated_by = admin.email or admin.phone
    row.updated_at = now
    await db.commit()
    await db.refresh(row)

    # Après le commit seulement : si l'écriture échoue, le cache ne doit pas
    # annoncer une publication qui n'existe pas en base.
    legal_store.cache_published(slug, row.title, body, now)
    return _out(slug, row)


@admin_router.delete("/pages/{slug}")
async def reset_page(
    slug: str,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(get_current_super_admin),
) -> dict:
    _require_slug(slug)
    row = await _get_row(db, slug)
    if row is not None:
        await db.delete(row)
        await db.commit()
    legal_store.clear_cache(slug)
    return {"success": True, "reset": True}
