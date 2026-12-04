
from rest_framework.permissions import BasePermission
from django.http import Http404

from ..models import User


class IsManager(BasePermission):
    message = "You must be a Manager assigned to a station."

    def has_permission(self, request, view):
        user = request.user
        if not user.is_authenticated or user.role != User.Role.MANAGER: return False
        try:
            from .foundation import station_for
            station_for(user, request=request)
            return True
        except Http404:
            return False


class IsOwner(BasePermission):
    message = "You must be an Owner assigned to a station."

    def has_permission(self, request, view):
        user = request.user
        if not user.is_authenticated or user.role != User.Role.OWNER: return False
        try:
            from .foundation import station_for
            station_for(user, request=request, write=True)
            return True
        except Http404:
            return False
