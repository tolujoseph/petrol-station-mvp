"""Minimal liveness and database readiness probes; no sensitive diagnostics."""
from django.conf import settings
from django.db import DatabaseError, connection
from django.core.files.storage import default_storage
from django.http import JsonResponse
from django.views.decorators.http import require_GET


@require_GET
def live(request):
    return JsonResponse({'status': 'ok'})


@require_GET
def ready(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({'status': 'unavailable', 'database': 'unavailable'}, status=503)
    try:
        # Existence of this sentinel is irrelevant: the lookup checks that the
        # configured storage backend can be reached without writing an object.
        sentinel = settings.EVIDENCE_HEALTH_OBJECT
        if not default_storage.exists(sentinel or '_health_probe_/not-a-stored-object') and sentinel:
            return JsonResponse({'status': 'unavailable', 'database': 'ok', 'storage': 'unavailable'}, status=503)
    except Exception:
        return JsonResponse({'status': 'unavailable', 'database': 'ok', 'storage': 'unavailable'}, status=503)
    return JsonResponse({'status': 'ok', 'database': 'ok', 'storage': 'ok'})


class LivenessProbeMiddleware:
    """Cloud Run probes use an internal Host; liveness exposes no application data."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == '/health/live/':
            return live(request)
        return self.get_response(request)
