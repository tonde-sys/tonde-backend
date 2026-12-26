"""
Import explicite de tous les modèles SQLAlchemy.

Ce fichier garantit que Base.metadata connaît toutes les tables,
que ce soit pour Alembic (migrations) ou create_tables() en dev.

Règle : ajouter ici tout nouveau modèle créé dans ce dossier.
Ordre d'import : respecter les dépendances FK (parent avant enfant).
"""
from app.models.organization import Organization        # noqa: F401
from app.models.user import User, UserRole              # noqa: F401
from app.models.branch import Branch, Service           # noqa: F401  Sprint 2 : Agency → Branch
from app.models.counter import Counter                  # noqa: F401
from app.models.counter_service import CounterServiceAssignment  # noqa: F401
from app.models.employee import Employee, EmployeeStatus  # noqa: F401
from app.models.ticket import (                         # noqa: F401
    Ticket,
    TicketStatus,
    TicketPriority,
    PRIORITY_SCORES,
    ALLOWED_TRANSITIONS,
)
from app.models.refresh_token import RefreshToken       # noqa: F401
from app.models.user_organization import UserOrganization  # noqa: F401  Sprint 2 : S2-02
from app.models.notification import (              # noqa: F401
    Notification,
    NotificationChannel,
    NotificationStatus,
)
from app.models.queue_log import QueueLog, QueueLogAction  # noqa: F401
from app.models.audit_log import AuditLog, AuditAction      # noqa: F401
from app.models.event_outbox import EventOutbox             # noqa: F401
from app.models.qape import AbusePolicy, AbuseRestriction, AbuseEvent  # noqa: F401
from app.models.qape_operation import QapeCreateOperation  # noqa: F401
from app.models.eta import EtaObservation, EtaServiceProfile, EtaCounterProfile, EtaPrediction  # noqa: F401
from app.models.feedback import (                        # noqa: F401
    Feedback,
    FeedbackCategory,
    FeedbackStatus,
)
from app.models.user_device import UserDevice           # noqa: F401  B1bis : multi-appareils
from app.models.legal_document import LegalDocument      # noqa: F401  Pages légales éditables
from app.models.slot import (                         # noqa: F401  Lot B : créneaux + réservations
    Slot,
    SlotStatus,
    Booking,
    BookingStatus,
    ACTIVE_BOOKING_STATUSES,
    SlotAlert,
    SlotRule,
)
from app.models.org_module import OrgModule            # noqa: F401  Lot B : RBAC modules institution
from app.models.user_module_permission import (          # noqa: F401  Lot B : RBAC permissions par module
    UserModulePermission,
)
