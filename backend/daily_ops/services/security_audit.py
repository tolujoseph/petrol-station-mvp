"""Append-only security events and trusted request context."""
from contextvars import ContextVar
from django.conf import settings
from config.addresses import parse_address, parse_network
from ..models import SecurityEvent

_current_request = ContextVar('daily_ops_security_request', default=None)


def set_request(request): return _current_request.set(request)
def reset_request(token): _current_request.reset(token)


def source_ip(request):
    if request is None: return None
    try: remote=parse_address(request.META.get('REMOTE_ADDR',''))
    except ValueError: return None
    trusted=[]
    for item in getattr(settings,'SECURITY_TRUSTED_PROXIES',[]):
        try: trusted.append(parse_network(item))
        except ValueError: continue
    def is_trusted(ip): return any(ip in network for network in trusted)
    if not is_trusted(remote): return str(remote)
    forwarded=request.META.get('HTTP_X_FORWARDED_FOR','')
    nearest=remote
    # Only entries added by our own proxies count, so read from the right and stop
    # at the first address that is not ours. Anything further left is caller-supplied.
    for part in reversed(forwarded.split(',') if forwarded.strip() else []):
        try: candidate=parse_address(part)
        except ValueError: return str(nearest)
        if not is_trusted(candidate): return str(candidate)
        nearest=candidate
    return str(remote)


def clean_agent(request):
    if request is None: return ''
    agent=''.join(char for char in request.META.get('HTTP_USER_AGENT','') if char.isprintable())[:300]
    if any(word in agent.lower() for word in ('password','authorization','bearer','token','secret','session=')):
        return '[redacted]'
    return agent


def emit(action, outcome, *, actor=None, station=None, organization=None, resource_type='', resource_id='', reason='', http_status=None, metadata=None, request=None):
    request=request or _current_request.get()
    if actor is None and request is not None:
        candidate=getattr(request,'user',None)
        if candidate is not None and getattr(candidate,'is_authenticated',False): actor=candidate
    if station is not None and organization is None:
        organization=station.organization
    return SecurityEvent.objects.create(actor=actor, actor_role=getattr(actor,'role','') if actor else '',
        organization=organization, station=station, action=action, resource_type=resource_type[:100],
        resource_id=str(resource_id)[:100], source_ip=source_ip(request), user_agent=clean_agent(request),
        request_id=getattr(request,'security_request_id',None) if request else None, outcome=outcome,
        reason=reason[:250], http_status=http_status, metadata=metadata or {})
