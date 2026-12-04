"""Validate station selection before any API can use request user context."""
from django.http import JsonResponse
from .models import Station
from .services.access import can_access_station


class StationContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith('/api/') and request.user.is_authenticated:
            user = request.user
            raw = request.headers.get('X-Station-ID')
            if not user.is_active:
                return JsonResponse({'detail':'Not found.'},status=404)
            if raw is not None:
                try: station_id = int(raw)
                except (TypeError, ValueError): return JsonResponse({'detail':'Not found.'},status=404)
                station = Station.objects.select_related('organization').filter(pk=station_id).first()
                if not can_access_station(user, station): return JsonResponse({'detail':'Not found.'},status=404)
                user._request_station = station
            elif (not (user.is_superuser and user.is_staff and request.path.startswith('/api/security/'))
                  and request.path not in ('/api/auth/me/', '/api/auth/stations/', '/api/auth/organizations/')
                  and user.station_id and not can_access_station(user, user.station)):
                return JsonResponse({'detail':'Not found.'},status=404)
        return self.get_response(request)
