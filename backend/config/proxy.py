"""Accept the proxy TLS signal only from a configured immediate peer."""
from django.conf import settings

from .addresses import parse_address, parse_network


class TrustedProxyTLSMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.SECURE_PROXY_SSL_HEADER:
            header, secure_value = settings.SECURE_PROXY_SSL_HEADER
            try:
                peer = parse_address(request.META.get('REMOTE_ADDR', ''))
            except ValueError:
                peer = None
            trusted = peer is not None and any(
                peer in parse_network(cidr) for cidr in settings.SECURITY_TRUSTED_PROXIES
            )
            if not trusted or request.META.get(header) != secure_value:
                request.META.pop(header, None)
        return self.get_response(request)
