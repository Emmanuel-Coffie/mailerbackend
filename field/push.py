"""Push notifications to phones and browsers that turned them on (Web Push with VAPID keys)."""

import base64
import json
import logging
from functools import lru_cache
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from .access import display_name, has_field_access
from .models import FieldProfile, PushSubscription

logger = logging.getLogger('field')

# The server posts to the address a browser gives us, so only the real push services are accepted.
PUSH_HOSTS = ('fcm.googleapis.com', 'updates.push.services.mozilla.com', 'web.push.apple.com')
PUSH_HOST_SUFFIXES = ('.push.services.mozilla.com', '.push.apple.com', '.notify.windows.com')
MAX_DEVICES = 10


def allowed_endpoint(url):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or '').lower()
    return (parts.scheme == 'https' and port in (None, 443) and not parts.username and not parts.password
            and (host in PUSH_HOSTS or host.endswith(PUSH_HOST_SUFFIXES)))


@lru_cache(maxsize=2)
def _key(private_key):
    return Vapid.from_string(private_key=private_key)


def public_key():
    """The key browsers need to subscribe, worked out from the private key; empty when push is not set up."""
    if not settings.WEB_PUSH_PRIVATE_KEY:
        return ''
    try:
        point = _key(settings.WEB_PUSH_PRIVATE_KEY).public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    except Exception:  # A mistyped key must not break the rest of the app.
        logger.error('WEB_PUSH_PRIVATE_KEY is not a valid key, so push notifications are off.')
        return ''
    return base64.urlsafe_b64encode(point).rstrip(b'=').decode()


def managers():
    User = get_user_model()
    return User.objects.filter(is_active=True).filter(
        Q(is_staff=True) | Q(field_profile__role=FieldProfile.Role.MANAGER,
                             field_profile__status=FieldProfile.Status.ACTIVE))


def notify(users, title, body, url, *, tag='', exclude=None):
    """Send after the current transaction commits, on the worker, so saving a report never waits for it."""
    if not public_key():
        return
    ids = sorted({user.pk for user in users} - ({exclude.pk} if exclude is not None else set()))
    if ids:
        transaction.on_commit(lambda: _enqueue(ids, {'title': title[:80], 'body': body[:180], 'url': url, 'tag': tag}))


def _enqueue(ids, message):
    from .tasks import send_push
    try:
        send_push.delay(ids, message)
    except Exception:
        # The record is already saved; a queue outage only costs the notification.
        logger.exception('Could not queue a push notification.')


def deliver(user_ids, message):
    """Send to every device these people turned on. Returns how many were accepted."""
    subscriptions = PushSubscription.objects.filter(user_id__in=user_ids).select_related('user__field_profile')
    sent = 0
    with requests.Session() as session:
        session.max_redirects = 0
        for subscription in subscriptions:
            if not has_field_access(subscription.user) or not allowed_endpoint(subscription.endpoint):
                continue
            try:
                webpush({'endpoint': subscription.endpoint, 'keys': {'p256dh': subscription.p256dh, 'auth': subscription.auth}},
                        json.dumps(message), vapid_private_key=_key(settings.WEB_PUSH_PRIVATE_KEY),
                        vapid_claims={'sub': settings.WEB_PUSH_CONTACT}, ttl=86400, timeout=10, requests_session=session)
                sent += 1
            except WebPushException as error:
                code = error.response.status_code if error.response is not None else None
                if code in (404, 410):
                    subscription.delete()  # Turned off or uninstalled on the device.
                else:
                    logger.warning('Push to subscription %s failed with status %s.', subscription.pk, code)
            except (requests.RequestException, ValueError) as error:
                logger.warning('Push to subscription %s failed: %s.', subscription.pk, type(error).__name__)
    return sent


def visit_logged(visit, author):
    """Tell teammates they were credited, and managers when a deal is won."""
    place = visit.organization.name
    url = f'/field/visits/{visit.pk}'
    name = display_name(author)
    won = visit.outcome == visit.Outcome.WON
    told = set()
    if won:
        people = list(managers())
        told = {user.pk for user in people}
        value = f' worth GHS {visit.deal_value:,.0f}' if visit.deal_value else ''
        notify(people, f'Deal won: {place}', f'{name} closed a deal{value}.', url, tag=f'visit-{visit.pk}', exclude=author)
    others = [user for user in visit.participants.all() if user.pk not in told]
    notify(others, f'You’re on a visit to {place}', f'{name} logged it and added you, so it counts for you too.', url,
           tag=f'visit-{visit.pk}', exclude=author)
