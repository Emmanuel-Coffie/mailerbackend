from collections import defaultdict

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from . import push, stats
from .models import PushSubscription, Visit


@shared_task(ignore_result=True)
def send_push(user_ids, message):
    push.deliver(user_ids, message)


@shared_task(ignore_result=True)
def remind_follow_ups():
    """Each morning, tell people which places they said they would follow up today."""
    if not push.public_key():
        return
    today = timezone.localdate()
    due, overdue = defaultdict(list), defaultdict(int)
    for visit in (stats.open_follow_ups(Visit.objects.filter(follow_up_on__lte=today))
                  .select_related('organization').prefetch_related('participants')):
        for user in visit.participants.all():
            if visit.follow_up_on == today:
                due[user.pk].append(visit.organization.name)
            else:
                overdue[user.pk] += 1
    for user_id, places in due.items():
        # Claim today first, so a repeated run never reminds anyone twice.
        claimed = (PushSubscription.objects.filter(user_id=user_id)
                   .filter(Q(reminded_on__isnull=True) | Q(reminded_on__lt=today)).update(reminded_on=today))
        if not claimed:
            continue
        names = places[0] if len(places) == 1 else f'{", ".join(places[:2])}' + (f' and {len(places) - 2} more' if len(places) > 2 else '')
        late = overdue[user_id]
        push._enqueue([user_id], {
            'title': '1 follow-up today' if len(places) == 1 else f'{len(places)} follow-ups today',
            'body': (names + (f'. {late} more overdue.' if late else ''))[:180], 'url': '/field', 'tag': 'follow-ups'})
