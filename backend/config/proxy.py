"""Accept the proxy TLS signal only from a configured immediate peer."""
from ipaddress import ip_address, ip_network

from django.conf import settings


class TrustedProxyTLSMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.SECURE_PROXY_SSL_HEADER:
            header, secure_value = settings.SECURE_PROXY_SSL_HEADER
            try:
                peer = ip_address(request.META.get('REMOTE_ADDR', ''))
            except ValueError:
                peer = None
            trusted = peer is not None and any(
                peer in ip_network(cidr, strict=False) for cidr in settings.SECURITY_TRUSTED_PROXIES
            )
            if not trusted or request.META.get(header) != secure_value:
                request.META.pop(header, None)
        return self.get_response(request)
