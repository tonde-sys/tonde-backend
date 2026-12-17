"""
Modèle OrgModule — Table 'org_modules'.

Modules activés par une institution : chaque module connu du registre
(file, rdv, créneaux, stats…) peut être activé ou désactivé pour une
organisation. Un module désactivé est invisible et inaccessible pour tous
les utilisateurs de l'institution.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import String, Boolean, DateTime, ForeignKey, UniqueConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class OrgModule(Base):
    __tablename__ = "org_modules"
    __table_args__ = (
        UniqueConstraint("org_id", "module_id", name="uq_org_modules_org_module"),
        Index("ix_org_modules_org_id", "org_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    module_id: Mapped[str] = mapped_column(String(50))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<OrgModule {self.org_id} | {self.module_id} | enabled={self.enabled}>"
