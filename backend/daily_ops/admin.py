from django.contrib import admin
from django.contrib.auth.admin import UserAdmin, GroupAdmin
from django.contrib.auth.models import Group
from django.http import Http404

from .models import (
    DailyEntry,
    DailyResult,
    FinancialTransaction,
    FuelDelivery,
    ProductSettings,
    Pump,
    PumpReading,
    ReconciliationSettings,
    Station,
    Tank,
    TankReading,
    User,
    Nozzle, PumpTankMapping, VerifiedOpening, ProductPrice, ProductReconciliationSettings,
)


def scoped_station_id(request):
    from .api.foundation import station_for
    try:
        return station_for(request.user, request=request).id
    except Http404:
        return None

class ConfigurationReadOnlyAdmin(admin.ModelAdmin):
    """Configuration writes go through audited station-scoped APIs."""
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        station_id = scoped_station_id(request)
        if not station_id:
            return qs.none()
        field = {'Nozzle': 'pump__station', 'PumpTankMapping': 'pump__station', 'VerifiedOpening': None,
                 'PumpReading': 'daily_entry__station', 'TankReading': 'daily_entry__station',
                 'FuelDelivery': 'tank__station', 'FinancialTransaction': 'daily_entry__station',
                 'DailyResult': 'daily_entry__station'}.get(self.model.__name__, 'station')
        if field is None:
            from django.db.models import Q
            return qs.filter(Q(tank__station_id=station_id) | Q(nozzle__pump__station_id=station_id))
        return qs.filter(**{field + '_id': station_id})


    def get_actions(self, request):
        return super().get_actions(request) if request.user.is_superuser else {}

    def get_list_filter(self, request):
        # Related-field list filters otherwise reveal all stations or equipment.
        return super().get_list_filter(request) if request.user.is_superuser else ()

    def has_view_permission(self, request, obj=None):
        if not super().has_view_permission(request, obj):
            return False
        return obj is None or self.get_queryset(request).filter(pk=obj.pk).exists()


class PlatformOnlyGroupAdmin(GroupAdmin):
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


admin.site.unregister(Group)
admin.site.register(Group, PlatformOnlyGroupAdmin)


@admin.register(Station)
class StationAdmin(admin.ModelAdmin):
    list_display = ("name", "location", "created_at")
    exclude = ('organization',)

    def get_actions(self, request):
        return super().get_actions(request) if request.user.is_superuser else {}

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(pk=scoped_station_id(request))

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and (obj is None or request.user.is_superuser or obj.pk == scoped_station_id(request))

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    def get_actions(self, request):
        return super().get_actions(request) if request.user.is_superuser else {}

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        station_id = scoped_station_id(request) if not request.user.is_superuser else None
        return qs if request.user.is_superuser else qs.filter(station_id=station_id) if station_id else qs.none()

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and (obj is None or request.user.is_superuser or (scoped_station_id(request) is not None and obj.station_id == scoped_station_id(request)))

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_list_filter(self, request):
        return super().get_list_filter(request) if request.user.is_superuser else ()

    fieldsets = UserAdmin.fieldsets + (
        (
            "Daily Ops",
            {
                "fields": ("station", "role"),
            },
        ),
    )

@admin.register(Pump)
class PumpAdmin(ConfigurationReadOnlyAdmin):
    list_display = ("label", "station", "product_type", "active")
    list_filter = ("station", "product_type", "active")


@admin.register(Tank)
class TankAdmin(ConfigurationReadOnlyAdmin):
    list_display = ("label", "station", "product_type", "active")
    list_filter = ("station", "product_type", "active")

@admin.register(DailyEntry)
class DailyEntryAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "station",
        "manager",
        "entry_date",
        "submitted_at",
        "created_at",
    )
    list_filter = ("station", "entry_date")
    search_fields = ("station__name", "manager__username")

@admin.register(PumpReading)
class PumpReadingAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "daily_entry",
        "pump",
        "closing_reading",
    )
    list_filter = ("pump__station", "pump__product_type")

@admin.register(TankReading)
class TankReadingAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "daily_entry",
        "tank",
        "closing_reading",
    )
    list_filter = ("tank__station", "tank__product_type")

@admin.register(FuelDelivery)
class FuelDeliveryAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "tank",
        "delivery_date",
        "quantity",
        "created_at",
    )
    list_filter = ("delivery_date", "tank__station")

@admin.register(FinancialTransaction)
class FinancialTransactionAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "daily_entry",
        "product_type",
        "transaction_type",
        "amount",
        "description",
    )
    list_filter = (
        "product_type",
        "transaction_type",
        "daily_entry__station",
    )

@admin.register(ProductSettings)
class ProductSettingsAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "station",
        "product_type",
        "selling_price",
        "landing_cost",
        "effective_from",
    )
    list_filter = ("station", "product_type")

@admin.register(ReconciliationSettings)
class ReconciliationSettingsAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "station",
        "adjustment_divisor",
        "adjustment_factor",
        "physical_tolerance",
        "adjustment_tolerance",
        "effective_from",
    )
    list_filter = ("station",)

admin.site.register(Nozzle, ConfigurationReadOnlyAdmin)
admin.site.register(PumpTankMapping, ConfigurationReadOnlyAdmin)
admin.site.register(VerifiedOpening, ConfigurationReadOnlyAdmin)
admin.site.register(ProductPrice, ConfigurationReadOnlyAdmin)
admin.site.register(ProductReconciliationSettings, ConfigurationReadOnlyAdmin)

@admin.register(DailyResult)
class DailyResultAdmin(ConfigurationReadOnlyAdmin):
    list_display = (
        "daily_entry",
        "pump_volume",
        "tank_movement",
        "physical_difference",
        "physical_within_tolerance",
        "expected_revenue",
        "actual_sales",
        "financial_difference",
        "gross_profit",
        "net_profit",
        "calculated_at",
    )
    list_filter = ("daily_entry__station",)
