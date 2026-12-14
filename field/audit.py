import ipaddress
import logging
from datetime import date, datetime
from decimal import Decimal

from rest_framework.settings import api_settings

from .models import AuditEvent


logger = logging.getLogger('field')


def client_ip(request):
    """The address DRF throttles use: the X-Forwarded-For entry added by our own proxies."""
    proxies = api_settings.NUM_PROXIES or 0
    forwarded = [part.strip() for part in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',') if part.strip()]
    candidate = forwarded[-min(proxies, len(forwarded))] if proxies and forwarded else request.META.get('REMOTE_ADDR', '')
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def plain(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def snapshot(instance, fields):
    return {field: plain(getattr(instance, field)) for field in fields}


def diff(before, after):
    keys = sorted(set(before) | set(after))
    return {key: [before.get(key), after.get(key)] for key in keys if before.get(key) != after.get(key)}


def record(request, action, target=None, *, changes=None, reason='', actor=None, label=None):
    """Append an audit event. Call it inside the same transaction as the change it describes."""
    actor = actor if actor is not None else getattr(request, 'user', None)
    if actor is not None and not actor.is_authenticated:
        actor = None
    meta = request.META if request is not None else {}
    event = AuditEvent.objects.create(
        actor=actor,
        actor_label=label or (actor.get_username() if actor else ''),
        action=action,
        target_type=target._meta.model_name if target is not None else '',
        target_id=str(target.pk) if target is not None else '',
        target_label=str(target)[:200] if target is not None else '',
        changes=changes or {},
        reason=reason[:500],
        ip=client_ip(request) if request is not None else None,
        user_agent=meta.get('HTTP_USER_AGENT', '')[:255],
    )
    logger.info('audit %s %s:%s by %s', action, event.target_type, event.target_id, event.actor_id)
    return event
