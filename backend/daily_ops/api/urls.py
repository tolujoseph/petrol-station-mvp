
from django.urls import path
from .financial import FinancialView, FinancialFieldView, FinancialCorrectionReviewView
from .financial_resolution import FinancialAmbiguityResolutionView, FinancialResolutionImpactRecoveryView
from .physical import PhysicalView, InventoryView, CapacityAttestationView, ThresholdAttestationView
from .foundation import EquipmentView, MappingHistoryView, OpeningView, PriceView, ProductReconciliationView
from .stages import TradingDayView, DraftCreateView, RevisionView, SubmissionView, RevisionHistoryView, EvidenceView, EvidenceDownloadView, EvidenceRecoveryView, OfficialView, HistoricalEquipmentView, DraftHandoverView, FinancialLineageRecoveryView

from .views import (
    CsrfTokenView,
    CurrentUserView,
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
    path('trading-days/<str:trading_date>/financial-ambiguity-resolutions/', FinancialAmbiguityResolutionView.as_view()),
    path('station/financial-ambiguity-resolutions/<int:resolution_id>/recover-impact/', FinancialResolutionImpactRecoveryView.as_view()),
    path('trading-days/<str:trading_date>/financial-reconciliation/', FinancialView.as_view()),
    path('station/financial-fields/', FinancialFieldView.as_view()),
    path('station/financial-fields/<uuid:key>/', FinancialFieldView.as_view()),
    path('station/financial-correction-reviews/', FinancialCorrectionReviewView.as_view()),
    path('station/financial-correction-reviews/<int:review_id>/review/', FinancialCorrectionReviewView.as_view()),
    path('trading-days/<str:trading_date>/physical/', PhysicalView.as_view()),
    path('station/inventory/', InventoryView.as_view()),
    path('station/equipment/tanks/<int:tank_id>/capacity-attestations/', CapacityAttestationView.as_view()),
    path('station/equipment/tanks/<int:tank_id>/threshold-attestations/', ThresholdAttestationView.as_view()),
    path('trading-days/<str:trading_date>/equipment-resolution/', HistoricalEquipmentView.as_view()),
    path('stage-revisions/<int:revision_id>/handover/', DraftHandoverView.as_view()),
    path('stage-revisions/<int:revision_id>/restore-financial-lineage/', FinancialLineageRecoveryView.as_view()),
    path('trading-days/<str:trading_date>/', TradingDayView.as_view()),
    path('trading-days/<str:trading_date>/<str:stage>/draft/', DraftCreateView.as_view()),
    path('trading-days/<str:trading_date>/<str:stage>/official/', OfficialView.as_view()),
    path('trading-days/<str:trading_date>/<str:stage>/history/', RevisionHistoryView.as_view()),
    path('stage-revisions/<int:revision_id>/', RevisionView.as_view()),
    path('stage-revisions/<int:revision_id>/submit/', SubmissionView.as_view()),
    path('stage-revisions/<int:revision_id>/evidence/', EvidenceView.as_view()),
    path('stage-evidence/<int:evidence_id>/', EvidenceDownloadView.as_view()),
    path('stage-evidence/<int:evidence_id>/recover/', EvidenceRecoveryView.as_view()),
    path('station/equipment/pumps/<int:pump_id>/mappings/', MappingHistoryView.as_view()),
    path('station/equipment/<str:kind>/', EquipmentView.as_view()),
    path('station/equipment/<str:kind>/<int:pk>/', EquipmentView.as_view()),
    path('station/openings/', OpeningView.as_view()),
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
