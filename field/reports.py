"""Field visit reports: one data set, written as a designed PDF or an Excel workbook."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from io import BytesIO

from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from . import stats
from .access import display_name, is_manager, team_ids
from .models import FieldProfile, Team, TeamMembership

# Brand tones shared by both files; the outcome colours match the app.
DARK = '1A403C'
TEAL = '245C58'
OUTCOME_COLOURS = {
    'interested': '287457',
    'needs_follow_up': 'B07A22',
    'proposal_requested': '356B93',
    'deal_won': '1D5C3F',
    'not_interested': '8A979A',
    'deal_lost': 'BD3E3E',
}
# Darker amber and grey keep small text readable on white (WCAG AA).
OUTCOME_TEXT = {**OUTCOME_COLOURS, 'needs_follow_up': '8A5A14', 'not_interested': '5F6E72'}


@dataclass
class Report:
    scope: dict
    start: date
    end: date
    numbers: dict
    visits: list
    follow_ups: list
    made_by: str
    made_at: object = field(default_factory=timezone.localtime)

    @property
    def title(self):
        return {'me': f'{self.scope["name"]}’s field visits', 'team': f'{self.scope["name"]} team field visits',
                'all': 'Field visits, everyone'}[self.scope['type']]

    @property
    def period(self):
        return f'{long_date(self.start)} to {long_date(self.end)}'


def long_date(value):
    return f'{value.day} {value:%B %Y}'


def short_date(value):
    return f'{value.day} {value:%b %Y}'


def names(visit):
    return [display_name(user) for user in visit.participants.all()]


def numbers_for(user, scope, start, end, *, leads_only=False):
    """Performance numbers, the visits behind them and a description of the scope, after access checks."""
    visits = stats.visits_between(start, end)
    if scope == 'me':
        mine = list(visits.filter(participants=user).distinct())
        return stats.build(mine, start, end), mine, {'type': 'me', 'name': display_name(user)}
    if scope.startswith('team:') and scope[5:].isdecimal():
        team = Team.objects.filter(pk=int(scope[5:])).first()
        if team is None or (not is_manager(user) and team.pk not in team_ids(user)):
            raise NotFound('Team not found.')
        if leads_only and not is_manager(user) and not TeamMembership.objects.filter(
                team=team, user=user, left_at__isnull=True, is_lead=True).exists():
            raise PermissionDenied('Only field managers and this team’s leads can download its report.')
        memberships = stats.memberships_by_team([team.pk])
        credited = [v for v in visits if stats.credited_to_team(v, team.pk, memberships.get(team.pk, []))]
        members = {m.user_id: m.user for m in TeamMembership.objects.filter(team=team, left_at__isnull=True)
                   .select_related('user__field_profile')}
        return (stats.build(credited, start, end, people=members), credited,
                {'type': 'team', 'id': team.pk, 'name': team.name})
    if scope == 'all':
        if not is_manager(user):
            raise PermissionDenied('Only field managers can see everyone’s performance.')
        everyone = list(visits)
        people = {p.user_id: p.user for p in FieldProfile.objects.filter(status=FieldProfile.Status.ACTIVE)
                  .select_related('user__field_profile')}
        for visit in everyone:
            for participant in visit.participants.all():
                people.setdefault(participant.pk, participant)
        teams = list(Team.objects.filter(is_active=True))
        return (stats.build(everyone, start, end, people=people, teams=teams,
                            team_memberships=stats.memberships_by_team()),
                everyone, {'type': 'all', 'name': 'Everyone'})
    raise ValidationError({'scope': 'Use me, all or team:<id>.'})


def gather(user, params):
    start, end = stats.parse_period(params)
    numbers, visits, scope = numbers_for(user, params.get('scope', 'me'), start, end, leads_only=True)
    visits.sort(key=lambda visit: (visit.visited_at, visit.pk), reverse=True)
    in_report = {visit.pk for visit in visits}
    follow_ups = [visit for visit in stats.open_follow_ups(stats.visits_between(start, end)) if visit.pk in in_report]
    return Report(scope=scope, start=start, end=end, numbers=numbers, visits=visits, follow_ups=follow_ups,
                  made_by=display_name(user))


def trend(report):
    """Visits per day for short periods, per week or month for longer ones: (label, count) pairs."""
    daily = [(date.fromisoformat(row['date']), row['visits']) for row in report.numbers['daily']]
    if len(daily) <= 31:
        return 'Visits per day', [(f'{day.day} {day:%b}', count) for day, count in daily]
    grouped = Counter()
    if len(daily) <= 120:
        for day, count in daily:
            grouped[day - timedelta(days=day.weekday())] += count
        return 'Visits per week', [(f'{day.day} {day:%b}', count) for day, count in grouped.items()]
    for day, count in daily:
        grouped[day.replace(day=1)] += count
    return 'Visits per month', [(f'{day:%b %y}', count) for day, count in grouped.items()]


def places(report):
    """One row per place in the report, most visited first."""
    rows = {}
    for visit in report.visits:  # newest first, so the first visit seen is the latest
        row = rows.setdefault(visit.organization_id, {'place': visit.organization, 'visits': 0, 'latest': visit})
        row['visits'] += 1
    return sorted(rows.values(), key=lambda row: (-row['visits'], row['place'].name.lower()))


def as_file(writer, report):
    buffer = BytesIO()
    writer(report, buffer)
    return buffer.getvalue()
