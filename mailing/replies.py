"""Inbound replies: match Resend `email.received` events to campaign recipients.

Each campaign email carries a signed personal reply-to address (see services.reply_address).
The webhook stores the event; the Celery task below fetches the message, records it against
the recipient, and forwards a plain-text copy to the campaign's reply-to inbox.
"""
import logging
import re
from email.utils import formataddr, parseaddr
from html import unescape
import resend
import requests
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.html import strip_tags
from .models import Campaign, CampaignRecipient, CampaignReply, EmailEvent
from .services import DeliveryError, EmailService, recipient_id_for_reply_address, refresh_counts

logger = logging.getLogger('mailing')

MAX_STORED_TEXT = 20000
# Anyone holding a recipient's reply address can mail it, so cap how many copies one address forwards.
# Mail whose From is the recipient gets its own, larger allowance: other senders cannot use it up, and
# because From can be forged it is still finite.
MAX_FORWARDS_PER_RECIPIENT = 10
MAX_FORWARDS_FROM_RECIPIENT = 50
AUTO_SUBJECT = re.compile(r'^\s*(automatic reply|auto(matic)?[- ]?reply|out of (the )?office|autosvar|abwesenheit)\b', re.I)

def is_auto_reply(headers, subject):
    """RFC 3834 Auto-Submitted plus the common vendor headers and out-of-office subjects."""
    headers = {str(k).lower(): str(v).strip().lower() for k, v in (headers or {}).items()}
    if headers.get('auto-submitted', 'no') != 'no':
        return True
    if any(name in headers for name in ('x-autoreply', 'x-autorespond', 'x-auto-response-suppress')):
        return True
    if headers.get('precedence') in ('auto_reply', 'bulk', 'junk', 'list'):
        return True
    return bool(AUTO_SUBJECT.match(subject or ''))

def find_recipient_id(data):
    for address in (data.get('to') or []) + (data.get('received_for') or []):
        recipient_id = recipient_id_for_reply_address(address)
        if recipient_id:
            return recipient_id
    return None

def plain_text(message):
    text = message.get('text') or ''
    if not text and message.get('html'):
        text = unescape(strip_tags(message['html']))
    return text.strip()[:MAX_STORED_TEXT]

def forward_target(campaign):
    """Where a copy of each reply goes: the inbox replies used to reach before tracking."""
    target = campaign.reply_to or settings.RESEND_REPLY_TO or campaign.from_email
    if not target or target.lower().endswith('@' + settings.RESEND_REPLY_DOMAIN):
        return None  # Never forward into the tracked domain itself.
    return target

def sender_is_recipient(sender, recipient):
    """True when the From address is the address the campaign was sent to.

    From headers can be forged, so this is a hint, not proof; it only decides whether the
    forwarded copy offers a one-click reply to that address.
    """
    return bool(sender) and sender.strip().lower() == recipient.email.strip().lower()

def forward_allowed(reply):
    """Separate caps for mail from the recipient's address and from anyone else, so mail from other
    senders cannot use up the allowance that genuine replies rely on."""
    recipient = reply.campaign_recipient
    # Both caps are finite, so at most their sum of rows exists; classify them with the same
    # comparison used for the new reply rather than a database collation.
    earlier = (CampaignReply.objects
               .filter(campaign_recipient_id=recipient.pk, forwarded_at__isnull=False)
               .exclude(pk=reply.pk).values_list('from_email', flat=True))
    own = sender_is_recipient(reply.from_email, recipient)
    same_kind = sum(1 for sender in earlier if sender_is_recipient(sender, recipient) == own)
    return same_kind < (MAX_FORWARDS_FROM_RECIPIENT if own else MAX_FORWARDS_PER_RECIPIENT)

def forward_reply(reply, campaign, sender):
    recipient = reply.campaign_recipient
    name = f'{recipient.first_name} {recipient.last_name}'.strip() or recipient.email
    matches = sender_is_recipient(sender, recipient)
    notice = ('' if matches else
              f'Caution: this message was sent from {sender or "an unknown address"}, not from {recipient.email}. '
              'The sender is not verified, so check it before acting on the message or replying.\n\n')
    body = (f'{notice}{name} <{recipient.email}> replied to the campaign "{campaign.name}".\n'
            f'From: {reply.from_email}\nSubject: {reply.subject}\n\n'
            f'--- Message from an external sender ---\n{reply.text_content}')
    params = {
        'from': formataddr((campaign.from_name, campaign.from_email)),
        'to': [forward_target(campaign)],
        'subject': f'Reply from {name}: {reply.subject}'[:998],
        'text': body,
    }
    if matches:
        params['reply_to'] = sender
    EmailService().send_email(params, f'campaign-reply-forward-{reply.pk}')

@shared_task(bind=True, max_retries=5)
def process_reply(self, event_id):
    event = EmailEvent.objects.get(pk=event_id)
    if event.processed_at:
        return
    data = event.payload.get('data') or {}
    recipient_id = find_recipient_id(data)
    recipient = CampaignRecipient.objects.filter(pk=recipient_id).first() if recipient_id else None
    if not recipient:
        EmailEvent.objects.filter(pk=event_id).update(processed_at=timezone.now())
        logger.info('reply ignored event=%s reason=no-matching-recipient', event_id)
        return
    resend.api_key = settings.RESEND_API_KEY
    try:
        message = resend.Emails.Receiving.get(event.provider_message_id)
    except (requests.RequestException, resend.exceptions.ResendError) as exc:
        logger.warning('reply fetch failed event=%s', event_id)
        raise self.retry(exc=exc, countdown=60 * (2 ** self.request.retries))
    sender = parseaddr(message.get('from') or data.get('from') or '')[1]
    # The subject comes from outside and is reused in the forwarded email: keep it on one line.
    subject = ' '.join((message.get('subject') or data.get('subject') or '').split())[:998]
    auto = is_auto_reply(message.get('headers'), subject)

    with transaction.atomic():
        campaign = Campaign.objects.select_for_update().get(pk=recipient.campaign_id)
        recipient = CampaignRecipient.objects.select_for_update().get(pk=recipient.pk)
        reply, created = CampaignReply.objects.get_or_create(provider_email_id=event.provider_message_id, defaults={
            'campaign_recipient': recipient, 'from_email': sender[:998], 'subject': subject,
            'text_content': plain_text(message), 'auto_reply': auto, 'received_at': event.occurred_at})
        if not auto and recipient.replied_at is None:
            recipient.replied_at = event.occurred_at
            recipient.save(update_fields=['replied_at', 'updated_at'])
        EmailEvent.objects.filter(pk=event_id).update(campaign_recipient=recipient, processed_at=timezone.now())
        refresh_counts(campaign.pk)
    logger.info('reply recorded recipient=%s auto=%s duplicate=%s', recipient.pk, auto, not created)

    if reply.forwarded_at or auto or not forward_target(campaign):
        return
    if not forward_allowed(reply):
        logger.warning('reply forward skipped reply=%s reason=recipient-forward-limit', reply.pk)
        return
    try:
        forward_reply(reply, campaign, sender)
    except DeliveryError as exc:
        # The reply is already recorded; forwarding is best effort with its own retries.
        logger.warning('reply forward failed reply=%s temporary=%s', reply.pk, exc.temporary)
        if exc.temporary:
            forward_pending_reply.apply_async((reply.pk,), countdown=120)
        return
    CampaignReply.objects.filter(pk=reply.pk).update(forwarded_at=timezone.now())

@shared_task(bind=True, max_retries=5)
def forward_pending_reply(self, reply_id):
    reply = CampaignReply.objects.select_related('campaign_recipient__campaign').get(pk=reply_id)
    campaign = reply.campaign_recipient.campaign
    if reply.forwarded_at or not forward_target(campaign) or not forward_allowed(reply):
        return
    try:
        forward_reply(reply, campaign, reply.from_email)
    except DeliveryError as exc:
        if exc.temporary:
            raise self.retry(countdown=120 * (2 ** self.request.retries))
        logger.warning('reply forward rejected reply=%s', reply.pk)
        return
    CampaignReply.objects.filter(pk=reply.pk).update(forwarded_at=timezone.now())
