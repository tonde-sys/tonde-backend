"""
Contenu éditorial des pages légales TONDE.

Pourquoi une table plutôt que du HTML figé dans le routeur :
les textes légaux changent (identité de l'éditeur, hébergeur, juridiction,
nouvelle clause). Les modifier ne doit pas demander un déploiement ni toucher
au code. L'équipe TONDE les édite depuis `/legal/admin`.

Un brouillon (`draft_body`) peut exister sans être visible : la page publique
sert `published_body`. Tant qu'aucune ligne n'existe pour un slug, le routeur
public utilise le texte par défaut du code.
"""
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class LegalDocument(Base):
    __tablename__ = "legal_documents"

    # Slug stable : privacy, terms, notice, licenses.
    slug: Mapped[str] = mapped_column(String(32), primary_key=True)

    title: Mapped[str] = mapped_column(String(200), nullable=False)

    # HTML déjà nettoyé par le serveur (balises autorisées uniquement).
    draft_body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    published_body: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Renseigné à la première publication. `None` = brouillon jamais publié.
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Incrémenté à chaque enregistrement : permet à l'éditeur de détecter
    # qu'une autre personne a modifié la page entre-temps.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    # Utile pour distinguer un brouillon vide d'une page jamais touchée.
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
