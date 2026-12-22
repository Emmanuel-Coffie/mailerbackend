from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import F, OuterRef, Subquery
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .access import display_name
from .models import TeamMembership, Visit

MAX_DAYS = 366


def parse_period(params):
    today = timezone.localdate()
    try:
        end = datetime.strptime(params['to'], '%Y-%m-%d').date() if params.get('to') else today
        start = datetime.strptime(params['from'], '%Y-%m-%d').date() if params.get('from') else end - timedelta(days=6)
    except ValueError:
        raise ValidationError('Dates must look like 2026-12-31.')
    if start > end:
        raise ValidationError('The start date must be on or before the end date.')
    if (end - start).days >= MAX_DAYS:
        raise ValidationError('Choose a period of one year or less.')
    return start, end


def bounds(start, end):
    zone = timezone.get_current_timezone()
    return (timezone.make_aware(datetime.combine(start, time.min), zone),
            timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min), zone))


def visits_between(start, end):
    low, high = bounds(start, end)
    return (Visit.objects.filter(voided_at__isnull=True, visited_at__gte=low, visited_at__lt=high)
            .select_related('organization', 'team', 'author__field_profile')
            .prefetch_related('participants__field_profile'))


def first_visits(org_ids):
    """Id of the first recorded visit for each organization."""
    first = {}
    rows = (Visit.objects.filter(voided_at__isnull=True, organization_id__in=org_ids)
            .order_by('organization_id', 'visited_at', 'pk').values_list('organization_id', 'pk'))
    for org_id, visit_id in rows:
        first.setdefault(org_id, visit_id)
    return set(first.values())


def summarize(visits, firsts):
    outcomes = Counter(visit.outcome for visit in visits)
    won = sum((visit.deal_value or Decimal(0) for visit in visits if visit.outcome == Visit.Outcome.WON), Decimal(0))
    return {
        'visits': len(visits),
        'organizations': len({visit.organization_id for visit in visits}),
        'new_organizations': sum(1 for visit in visits if visit.pk in firsts),
        'proposals_requested': outcomes[Visit.Outcome.PROPOSAL],
        'deals_won': outcomes[Visit.Outcome.WON],
        'deal_value_won': str(won.quantize(Decimal('0.01'))),
        'outcomes': dict(outcomes),
    }


def memberships_by_team(team_ids=None):
    rows = TeamMembership.objects.select_related('team')
    if team_ids is not None:
        rows = rows.filter(team_id__in=team_ids)
    grouped = defaultdict(list)
    for membership in rows:
        grouped[membership.team_id].append(membership)
    return grouped


def member_at(memberships, user_id, moment):
    return any(m.user_id == user_id and m.joined_at <= moment and (m.left_at is None or m.left_at > moment)
               for m in memberships)


def credited_to_team(visit, team_id, memberships):
    """Team visits count for their team; solo visits count for the teams the author belonged to at the time."""
    if visit.mode == Visit.Mode.TEAM:
        return visit.team_id == team_id
    return member_at(memberships, visit.author_id, visit.visited_at)


def build(visits, start, end, *, people=None, teams=None, team_memberships=None):
    firsts = first_visits({visit.organization_id for visit in visits})
    daily = Counter(timezone.localdate(visit.visited_at) for visit in visits)
    days = [(start + timedelta(days=offset)) for offset in range((end - start).days + 1)]
    regions = Counter(visit.organization.region for visit in visits)
    orgs = Counter(visit.organization_id for visit in visits)
    names = {visit.organization_id: visit.organization.name for visit in visits}
    result = {
        'period': {'from': start.isoformat(), 'to': end.isoformat()},
        'totals': summarize(visits, firsts),
        'daily': [{'date': day.isoformat(), 'visits': daily[day]} for day in days],
        'regions': [{'region': region, 'visits': count} for region, count in regions.most_common()],
        'organizations': [{'id': org_id, 'name': names[org_id], 'visits': count} for org_id, count in orgs.most_common(8)],
    }
    if people is not None:
        by_person = defaultdict(list)
        for visit in visits:
            for user in visit.participants.all():
                if user.pk in people:
                    by_person[user.pk].append(visit)
        result['people'] = sorted(
            ({'id': user.pk, 'name': display_name(user), **summarize(by_person[user.pk], firsts)} for user in people.values()),
            key=lambda row: (-row['visits'], -row['deals_won'], row['name'].lower()))
    if teams is not None:
        result['teams'] = sorted(
            ({'id': team.pk, 'name': team.name,
              **summarize([v for v in visits if credited_to_team(v, team.pk, team_memberships.get(team.pk, []))], firsts)}
             for team in teams),
            key=lambda row: (-row['visits'], row['name'].lower()))
    return result


def open_follow_ups(scope):
    """Follow-ups from the latest visit to each organization; a later visit by anyone closes the earlier one."""
    latest = (Visit.objects.filter(organization=OuterRef('organization'), voided_at__isnull=True)
              .order_by('-visited_at', '-pk').values('pk')[:1])
    return (scope.filter(voided_at__isnull=True, follow_up_on__isnull=False)
            .annotate(latest_id=Subquery(latest)).filter(pk=F('latest_id')).order_by('follow_up_on', 'pk'))
