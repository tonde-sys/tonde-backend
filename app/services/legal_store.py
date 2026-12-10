"""
Publication et nettoyage HTML des pages légales.

Le contenu publié est gardé en mémoire : une page légale doit répondre même si
PostgreSQL est momentanément indisponible, et elle ne doit pas payer une requête
SQL à chaque visite. Le cache est rempli au démarrage depuis `legal_documents`,
puis mis à jour immédiatement quand un super-admin publie.

Un seul worker Render sert l'API ; en cas de montée en charge multi-workers, le
cache devra être remplacé par un pub/sub Redis (ou un TTL court).
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.legal_document import LegalDocument


@dataclass(frozen=True)
class PublishedPage:
    title: str
    body: str
    published_at: datetime | None = None


_cache: dict[str, PublishedPage] = {}


def get_published(slug: str) -> PublishedPage | None:
    return _cache.get(slug)


def cache_published(slug: str, title: str, body: str, published_at: datetime | None) -> None:
    _cache[slug] = PublishedPage(title=title, body=body, published_at=published_at)


def clear_cache(slug: str | None = None) -> None:
    if slug is None:
        _cache.clear()
    else:
        _cache.pop(slug, None)


async def load_published(db: AsyncSession) -> int:
    """Recharge le cache depuis la base. Retourne le nombre de pages publiées."""
    result = await db.execute(
        select(LegalDocument).where(
            LegalDocument.is_published.is_(True),
            LegalDocument.published_body.is_not(None),
        )
    )
    rows = list(result.scalars().all())
    _cache.clear()
    for row in rows:
        if row.published_body:
            _cache[row.slug] = PublishedPage(
                title=row.title,
                body=row.published_body,
                published_at=row.published_at,
            )
    return len(_cache)


# ── Nettoyage HTML ────────────────────────────────────────────────────────────

_ALLOWED_TAGS = {
    "p", "h2", "h3", "h4", "ul", "ol", "li",
    "strong", "em", "u", "s", "br", "hr", "blockquote",
    "a", "table", "thead", "tbody", "tr", "th", "td",
    "code", "pre", "span",
}
_VOID_TAGS = {"br", "hr"}
_ALIASES = {
    "b": "strong",
    "i": "em",
    "div": "p",
    "h1": "h2",
    "strike": "s",
    "ins": "u",
}
_DROP_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg"}


def _safe_href(value: str | None) -> str | None:
    if not value:
        return None
    href = value.strip()
    # Les caractères de contrôle permettent des contournements du type
    # « java\tscript: ». On les retire avant d'analyser le schéma.
    href = "".join(ch for ch in href if ord(ch) >= 32)
    if not href:
        return None
    if href.startswith(("#", "/")):
        return href
    parts = urlsplit(href)
    if parts.scheme.lower() in {"http", "https", "mailto", "tel"}:
        return href
    return None


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        tag = _ALIASES.get(tag, tag)
        if tag not in _ALLOWED_TAGS:
            return
        if tag in _VOID_TAGS:
            self.out.append(f"<{tag}>")
            return

        rendered_attrs = self._attrs(tag, attrs)
        self.out.append(f"<{tag}{rendered_attrs}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        tag = _ALIASES.get(tag.lower(), tag.lower())
        if tag in _ALLOWED_TAGS and tag not in _VOID_TAGS:
            self.out.append(f"</{tag}>")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        tag = _ALIASES.get(tag, tag)
        if tag in _ALLOWED_TAGS and tag not in _VOID_TAGS:
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.out.append(html.escape(data, quote=False))

    @staticmethod
    def _attrs(tag: str, attrs: list[tuple[str, str | None]]) -> str:
        values = {name.lower(): value for name, value in attrs}
        if tag == "a":
            href = _safe_href(values.get("href"))
            if href is None:
                return ""
            if href.startswith(("http://", "https://")):
                return (
                    f' href="{html.escape(href, quote=True)}"'
                    ' target="_blank" rel="noopener noreferrer"'
                )
            return f' href="{html.escape(href, quote=True)}"'
        if tag in {"td", "th"}:
            parts = []
            for name in ("colspan", "rowspan"):
                raw = values.get(name)
                if raw and raw.isdigit() and 1 <= int(raw) <= 20:
                    parts.append(f' {name}="{raw}"')
            if tag == "th" and values.get("scope") in {"col", "row", "colgroup", "rowgroup"}:
                parts.append(f' scope="{values["scope"]}"')
            return "".join(parts)
        return ""


def sanitize_body(raw: str) -> str:
    """Ne conserve que les balises et attributs nécessaires au contenu légal."""
    parser = _Sanitizer()
    parser.feed(raw or "")
    parser.close()
    cleaned = "".join(parser.out).strip()
    # Un contenu vide après nettoyage (script seul, par exemple) ne doit pas
    # remplacer une page légale par une page blanche.
    if not cleaned or not html.unescape(cleaned).strip():
        return ""
    return cleaned


def clean_title(raw: str) -> str:
    title = " ".join((raw or "").split())
    return title[:200]
