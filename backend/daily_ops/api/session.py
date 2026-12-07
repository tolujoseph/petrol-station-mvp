"""CSRF-protected session endpoints for browser clients."""
from django.contrib.auth import authenticate, login, logout
from django.db import transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView


class LoginInput(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)


@method_decorator(csrf_protect, name='dispatch')
class LoginView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        form = LoginInput(data=request.data)
        form.is_valid(raise_exception=True)
        with transaction.atomic():
            user = authenticate(request._request, **form.validated_data)
            if user is None:
                return JsonResponse({'detail': 'Invalid credentials.'}, status=401)
            login(request._request, user)
        response = JsonResponse({'csrfToken': get_token(request._request)})
        response['Cache-Control'] = 'no-store'
        return response


class LogoutView(APIView):
    def post(self, request):
        logout(request._request)
        response = JsonResponse({'detail': 'Signed out.'})
        response['Cache-Control'] = 'no-store'
        return response
