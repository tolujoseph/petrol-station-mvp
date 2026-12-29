
from django.urls import path
from .session import LoginView, LogoutView
from .access_admin import OrganizationsView, AttachStationView, StationAccessView, OrganizationMemberDeactivateView, OrganizationStateView
from .control import ActivityView, OwnPasswordView, PeopleView, PersonView, SetupView, StartView
from .security import SecurityEventsView, PlatformSecurityEventsView, SecurityMonitoringView
from .alerts import AlertListView, AlertReviewView, NotificationRecipientView, NotificationOutboxView
from .month_closure import MonthClosureView
from .recalculation import RecalculationRangeView
from .report_export import PeriodReportExportView
from .period_reports import PeriodReportView
from .oversight import DailyOversightView
from .historical import HistoricalReportView
from .audit_export import AuditExportView
from .raw_export import RawFactsExportView
from .bank_evidence import BankEvidenceUploadView, BankEvidenceDownloadView, BankEvidenceRecoveryView
from .banking import BankDepositView, BankReconciliationView, BankingCalendarView, BankVerificationView, BankObligationsView
from .financial import FinancialView, FinancialFieldView, FinancialCorrectionReviewView
from .financial_resolution import FinancialAmbiguityResolutionView, FinancialResolutionImpactRecoveryView
from .dispenser_measurements import DispenserMeasurementView
from .physical import PhysicalView, InventoryView, CapacityAttestationView, ThresholdAttestationView
from .foundation import EquipmentView, MappingHistoryView, OpeningView, OpeningWithdrawalView, PriceView, ProductReconciliationView
from .stages import ReadingSetupView, TradingDayView, DraftCreateView, RevisionView, SubmissionView, RevisionHistoryView, EvidenceView, EvidenceDownloadView, EvidenceRecoveryView, OfficialView, HistoricalEquipmentView, DraftHandoverView, FinancialLineageRecoveryView

from .views import (
    CsrfTokenView,
    CurrentUserView,
    AuthorizedStationsView,
    DailyEntryCreateView,
    DailyEntryDetailView,
    DailyResultListView,
    DiscrepancyReportView,
    EvidenceImageView,
    FinaliseDailyEntryView,
    RetryCalculationView,
    PumpEvidenceUploadView,
    StationEquipmentView,
    StationProductSettingsView,
    StationReconciliationSettingsView,
    TankEvidenceUploadView,
)

urlpatterns = [
    path("auth/login/", LoginView.as_view()),
    path("auth/logout/", LogoutView.as_view()),
    path('security/organizations/<int:organization_id>/state/', OrganizationStateView.as_view()),
    path('security/organizations/<int:organization_id>/members/<int:user_id>/deactivate/', OrganizationMemberDeactivateView.as_view()),
    path('auth/organizations/', OrganizationsView.as_view()),
    path('security/organizations/', OrganizationsView.as_view()),
    path('security/organizations/<int:organization_id>/stations/<int:station_id>/attach/', AttachStationView.as_view()),
    path('security/stations/<int:station_id>/access/', StationAccessView.as_view()),
    path('station/security-events/', SecurityEventsView.as_view()),
    path('security/events/', PlatformSecurityEventsView.as_view()),
    path('security/monitor/', SecurityMonitoringView.as_view()),
    path('auth/password/', OwnPasswordView.as_view()),
    path('station/setup/', SetupView.as_view()),
    path('station/start/', StartView.as_view()),
    path('station/activity/', ActivityView.as_view()),
    path('station/people/', PeopleView.as_view()),
    path('station/people/<int:user_id>/', PersonView.as_view()),
    path('auth/stations/', AuthorizedStationsView.as_view()),
    path('station/exports/business-audit/', AuditExportView.as_view()),
    path('station/exports/period-report/', PeriodReportExportView.as_view()),
    path('station/reports/periods/', PeriodReportView.as_view()),
    path('station/alerts/', AlertListView.as_view()),
    path('station/alerts/<int:alert_id>/review/', AlertReviewView.as_view()),
    path('station/notification-recipients/', NotificationRecipientView.as_view()),
    path('station/notification-outbox/', NotificationOutboxView.as_view()),
    path('station/accounting-months/<str:month>/', MonthClosureView.as_view()),
    path('station/banking-obligations/', BankObligationsView.as_view()),
    path('station/bank-deposits/<int:deposit_id>/evidence/', BankEvidenceUploadView.as_view()),
    path('station/bank-evidence/<int:evidence_id>/', BankEvidenceDownloadView.as_view()),
    path('station/bank-evidence/<int:evidence_id>/recover/', BankEvidenceRecoveryView.as_view()),
    path('station/recalculate/', RecalculationRangeView.as_view()),
    path('station/historical/', HistoricalReportView.as_view(), name='historical-report'),
    path('station/oversight/daily/', DailyOversightView.as_view()),
    path('station/exports/submitted-facts/', RawFactsExportView.as_view()),
    path('station/banking-calendar/', BankingCalendarView.as_view()),
    path('trading-days/<str:trading_date>/bank-reconciliation/verify/', BankVerificationView.as_view()),
    path('trading-days/<str:trading_date>/bank-reconciliation/', BankReconciliationView.as_view()),
    path('station/bank-deposits/', BankDepositView.as_view()),
    path('station/bank-deposits/<int:deposit_id>/publish-proposal/', BankDepositView.as_view(approve_proposal=True)),
    path('station/bank-deposits/<int:deposit_id>/', BankDepositView.as_view()),
    path('trading-days/<str:trading_date>/financial-ambiguity-resolutions/', FinancialAmbiguityResolutionView.as_view()),
    path('station/financial-ambiguity-resolutions/<int:resolution_id>/recover-impact/', FinancialResolutionImpactRecoveryView.as_view()),
    path('trading-days/<str:trading_date>/financial-reconciliation/', FinancialView.as_view()),
    path('station/financial-fields/', FinancialFieldView.as_view()),
    path('station/financial-fields/<uuid:key>/', FinancialFieldView.as_view()),
    path('station/financial-correction-reviews/', FinancialCorrectionReviewView.as_view()),
    path('station/financial-correction-reviews/<int:review_id>/review/', FinancialCorrectionReviewView.as_view()),
    path('trading-days/<str:trading_date>/dispenser-measurements/', DispenserMeasurementView.as_view()),
    path('trading-days/<str:trading_date>/physical/', PhysicalView.as_view()),
    path('station/inventory/', InventoryView.as_view()),
    path('station/equipment/tanks/<int:tank_id>/capacity-attestations/', CapacityAttestationView.as_view()),
    path('station/equipment/tanks/<int:tank_id>/threshold-attestations/', ThresholdAttestationView.as_view()),
    path('trading-days/<str:trading_date>/reading-setup/', ReadingSetupView.as_view()),
    path('trading-days/<str:trading_date>/equipment-resolution/', HistoricalEquipmentView.as_view()),
    path('stage-revisions/<int:revision_id>/handover/', DraftHandoverView.as_view()),
    path('stage-revisions/<int:revision_id>/restore-financial-lineage/', FinancialLineageRecoveryView.as_view()),
    path('trading-days/<str:trading_date>/', TradingDayView.as_view()),
    path('trading-days/<str:trading_date>/<str:stage>/draft/', DraftCreateView.as_view()),
    path('trading-days/<str:trading_date>/<str:stage>/official/', OfficialView.as_view()),
    path('trading-days/<str:trading_date>/<str:stage>/history/', RevisionHistoryView.as_view()),
    path('stage-revisions/<int:revision_id>/', RevisionView.as_view()),
    path('stage-revisions/<int:revision_id>/publish-proposal/', SubmissionView.as_view(approve_proposal=True)),
    path('stage-revisions/<int:revision_id>/submit/', SubmissionView.as_view()),
    path('stage-revisions/<int:revision_id>/evidence/', EvidenceView.as_view()),
    path('stage-evidence/<int:evidence_id>/', EvidenceDownloadView.as_view()),
    path('stage-evidence/<int:evidence_id>/recover/', EvidenceRecoveryView.as_view()),
    path('station/equipment/pumps/<int:pump_id>/mappings/', MappingHistoryView.as_view()),
    path('station/equipment/<str:kind>/', EquipmentView.as_view()),
    path('station/equipment/<str:kind>/<int:pk>/', EquipmentView.as_view()),
    path('station/openings/', OpeningView.as_view()),
    path('station/openings/<int:pk>/withdraw/', OpeningWithdrawalView.as_view()),
    path('station/prices/', PriceView.as_view()),
    path('station/product-reconciliation/', ProductReconciliationView.as_view()),
    # Authentication and CSRF
    path(
        "auth/me/",
        CurrentUserView.as_view(),
        name="current-user",
    ),
    path(
        "auth/csrf/",
        CsrfTokenView.as_view(),
        name="csrf-token",
    ),

    # Station equipment
    path(
        "station/equipment/",
        StationEquipmentView.as_view(),
        name="station-equipment",
    ),

    # Effective-dated station settings (owner writes, manager reads)
    path(
        "station/settings/products/",
        StationProductSettingsView.as_view(),
        name="station-product-settings",
    ),
    path(
        "station/settings/reconciliation/",
        StationReconciliationSettingsView.as_view(),
        name="station-reconciliation-settings",
    ),

    # Draft creation and finalisation
    path(
        "daily-entries/",
        DailyEntryCreateView.as_view(),
        name="daily-entry-create",
    ),
    path(
        "daily-entries/<int:entry_id>/",
        DailyEntryDetailView.as_view(),
        name="daily-entry-detail",
    ),
    path(
        "daily-entries/<int:entry_id>/finalise/",
        FinaliseDailyEntryView.as_view(),
        name="daily-entry-finalise",
    ),
    path('daily-entries/<int:entry_id>/retry-calculation/', RetryCalculationView.as_view()),

    # Reading evidence uploads
    path(
        "readings/pumps/<int:reading_id>/evidence/",
        PumpEvidenceUploadView.as_view(),
        name="pump-evidence-upload",
    ),
    path(
        "readings/tanks/<int:reading_id>/evidence/",
        TankEvidenceUploadView.as_view(),
        name="tank-evidence-upload",
    ),
    path(
        "evidence/<str:evidence_type>/<int:evidence_id>/image/",
        EvidenceImageView.as_view(),
        name="evidence-image",
    ),

    # Reports
    path(
        "reports/daily-results/",
        DailyResultListView.as_view(),
        name="daily-results",
    ),
    path(
        "reports/discrepancies/",
        DiscrepancyReportView.as_view(),
        name="discrepancies",
    ),
]
