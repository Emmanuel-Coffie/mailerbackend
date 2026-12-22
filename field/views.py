import hashlib
import ipaddress
import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import update_last_login
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Prefetch, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.tokens import RefreshToken

from . import push, report_excel, report_pdf, reports, stats
from .access import (FieldAccess, FieldManager, display_name, has_field_access, is_manager, profile_of, team_ids)
from .audit import client_ip, diff, record, snapshot
from .models import (AuditEvent, FieldProfile, LoginAttempt, Organization, PushSubscription, Team, TeamJoinRequest,
                     TeamMembership, Visit, VisitParticipant)
from .serializers import (JoinRequestInputSerializer, JoinRequestSerializer, LoginSerializer, MemberSerializer,
                          OrganizationSerializer, PersonChangeSerializer, PushSubscriptionSerializer, SignupSerializer,
                          TeamSerializer, VisitInputSerializer, VisitSerializer)


logger = logging.getLogger('field')
User = get_user_model()
EDIT_WINDOW = timedelta(hours=24)
LOCKOUT_FAILURES = 5  # per username and address
ACCOUNT_LOCKOUT_FAILURES = 25  # per username across all addresses
LOCKOUT_WINDOW = timedelta(minutes=15)
VISIT_FIELDS = ['visited_at', 'mode', 'purpose', 'met_name', 'met_role', 'outcome',
                'interest', 'notes', 'next_step', 'follow_up_on', 'deal_value', 'latitude', 'longitude', 'location_accuracy']
ORG_FIELDS = ['name', 'kind', 'sector', 'region', 'town', 'address', 'contact_name', 'contact_role',
              'contact_phone', 'contact_email']
PROFILE_FIELDS = ['status', 'role', 'mailer_access']


class SignupThrottle(AnonRateThrottle):
    scope = 'field_signup'
    rate = '10/hour'


class LoginThrottle(AnonRateThrottle):
    scope = 'field_login'
    rate = '10/min'


class FieldWriteThrottle(UserRateThrottle):
    scope = 'field_write'
    rate = '120/hour'


class ExportThrottle(UserRateThrottle):
    scope = 'field_export'
    rate = '30/hour'


class AuditPagination(PageNumberPagination):
    page_size = 50


class FieldViewMixin:
    authentication_classes = [JWTAuthentication]
    permission_classes = [FieldAccess]


def field_view(methods, manager=False):
    def wrap(func):
        func = permission_classes([FieldManager if manager else FieldAccess])(func)
        func = authentication_classes([JWTAuthentication])(func)
        return api_view(methods)(func)
    return wrap


def within_window(visit):
    return timezone.now() - visit.created_at < EDIT_WINDOW


def can_change_visit(user, visit):
    if visit.voided_at is not None:
        return False
    return is_manager(user) or (visit.author_id == user.pk and within_window(visit))


def visible_visits(user):
    visits = Visit.objects.all()
    if is_manager(user):
        return visits
    teams = team_ids(user)
    teammates = TeamMembership.objects.filter(team_id__in=teams, left_at__isnull=True).values('user_id')
    return visits.filter(Q(participants=user) | Q(author=user) | Q(team_id__in=teams)
                         | Q(participants__in=teammates)).distinct()


def lockout_network(address):
    """One IPv6 user controls a whole /64, so count that block as one address."""
    try:
        ip = ipaddress.ip_address(address or '')
    except ValueError:
        return 'unknown'
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f'{ip}/64', strict=False))
    return str(ip)


def locked_attempt(key):
    """Lock this username-and-address counter for the rest of the transaction."""
    now = timezone.now()
    try:
        with transaction.atomic():
            LoginAttempt.objects.get_or_create(key=key, defaults={'window_start': now})
    except IntegrityError:
        pass  # Another request created it first.
    attempt = LoginAttempt.objects.select_for_update().get(key=key)
    if attempt.window_start <= now - LOCKOUT_WINDOW:
        attempt.failures = 0
        attempt.window_start = now
    return attempt


def tokens_for(user):
    refresh = RefreshToken.for_user(user)
    return {'access': str(refresh.access_token), 'refresh': str(refresh)}


# Accounts -----------------------------------------------------------------

@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([SignupThrottle])
def signup(request):
    fields = SignupSerializer(data=request.data)
    fields.is_valid(raise_exception=True)
    values = fields.validated_data
    username = User.normalize_username(values['username'])
    if User.objects.filter(username__iexact=username).exists():
        raise ValidationError({'username': 'This username is taken. Try another one.'})
    if User.objects.filter(email__iexact=values['email']).exists():
        raise ValidationError({'email': 'An account with this email already exists.'})
    candidate = User(username=username, email=values['email'])
    try:
        validate_password(values['password'], candidate)
    except DjangoValidationError as exc:
        raise ValidationError({'password': exc.messages})
    try:
        with transaction.atomic():
            user = User.objects.create_user(username, email=values['email'], password=values['password'], is_active=False)
            FieldProfile.objects.create(user=user, full_name=values['full_name'].strip(), phone=values['phone'].strip())
            record(request, 'account.signup', user, actor=user)
            push.notify(push.managers(), 'New sign-up', f'{display_name(user)} is waiting for approval.', '/field/people',
                        tag='sign-ups')
    except IntegrityError:
        raise ValidationError({'username': 'This username is taken. Try another one.'})
    return Response({'detail': 'Thanks for signing up. A manager will review your account and let you know.'},
                    status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([LoginThrottle])
def login(request):
    fields = LoginSerializer(data=request.data)
    fields.is_valid(raise_exception=True)
    username, password = fields.validated_data['username'], fields.validated_data['password']
    name = username.lower()
    address_key = hashlib.sha256(f'{name}|{lockout_network(client_ip(request))}'.encode()).hexdigest()
    account_key = hashlib.sha256(f'account|{name}'.encode()).hexdigest()
    with transaction.atomic():
        # Always lock the account row first so concurrent sign-ins cannot deadlock.
        account = locked_attempt(account_key)
        attempt = locked_attempt(address_key)
        locked = (attempt.failures >= LOCKOUT_FAILURES
                  or account.failures >= ACCOUNT_LOCKOUT_FAILURES)
        user = None if locked else User.objects.filter(username=username).first()
        if not locked and user is None:
            make_password(password)  # Spend the same time as a real check so usernames cannot be probed.
        valid = not locked and user is not None and user.check_password(password)
        if valid:
            attempt.delete()
            account.delete()
        elif not locked:
            for counter in (account, attempt):
                counter.failures += 1
                counter.save()
            record(request, 'login.failed', label=username[:150])
    if locked:
        return Response({'detail': 'Too many failed sign-ins. Wait 15 minutes, then try again.'},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)
    if not valid:
        raise ValidationError({'detail': 'The username or password is incorrect.'})
    profile = profile_of(user)
    if not has_field_access(user):
        with transaction.atomic():
            record(request, 'login.refused', user, actor=user)
        if profile is not None and profile.status == FieldProfile.Status.PENDING:
            raise PermissionDenied('Your account is waiting for a manager to approve it.')
        if profile is not None:
            raise PermissionDenied('This account is not active. Please contact your manager.')
        raise ValidationError({'detail': 'The username or password is incorrect.'})
    with transaction.atomic():
        update_last_login(None, user)
        record(request, 'login', user, actor=user)
    return Response(tokens_for(user), headers={'Cache-Control': 'no-store'})


def me_payload(user):
    profile = profile_of(user)
    memberships = (TeamMembership.objects.filter(user=user, left_at__isnull=True, team__is_active=True)
                   .select_related('team').order_by('team__name'))
    return {
        'id': user.pk,
        'username': user.get_username(),
        'name': display_name(user),
        'email': user.email,
        'phone': profile.phone if profile else '',
        'is_manager': is_manager(user),
        'is_mailer_admin': user.is_staff,
        'teams': [{'id': m.team_id, 'name': m.team.name, 'is_lead': m.is_lead} for m in memberships],
    }


@field_view(['GET'])
def me(request):
    return Response(me_payload(request.user))


def person_payload(profile, teams_by_user):
    user = profile.user
    return {
        'id': user.pk,
        'username': user.get_username(),
        'name': profile.full_name,
        'email': user.email,
        'phone': profile.phone,
        'role': profile.role,
        'status': profile.status,
        'mailer_access': profile.mailer_access,
        'created_at': profile.created_at,
        'last_login': user.last_login,
        'teams': teams_by_user.get(user.pk, []),
    }


def teams_by_user(user_ids):
    grouped = {}
    rows = (TeamMembership.objects.filter(user_id__in=user_ids, left_at__isnull=True)
            .select_related('team').order_by('team__name'))
    for membership in rows:
        grouped.setdefault(membership.user_id, []).append(
            {'id': membership.team_id, 'name': membership.team.name, 'is_lead': membership.is_lead})
    return grouped


@field_view(['GET'], manager=True)
def people(request):
    profiles = FieldProfile.objects.select_related('user').order_by('status', 'full_name')
    wanted = request.query_params.get('status')
    if wanted:
        if wanted not in FieldProfile.Status.values:
            raise ValidationError({'status': 'Unknown status.'})
        profiles = profiles.filter(status=wanted)
    profiles = list(profiles)
    grouped = teams_by_user([profile.user_id for profile in profiles])
    return Response([person_payload(profile, grouped) for profile in profiles])


@field_view(['PATCH'], manager=True)
@throttle_classes([FieldWriteThrottle])
def person(request, pk):
    fields = PersonChangeSerializer(data=request.data)
    fields.is_valid(raise_exception=True)
    values = fields.validated_data
    with transaction.atomic():
        profile = FieldProfile.objects.select_for_update().select_related('user').filter(user_id=pk).first()
        if profile is None:
            raise NotFound('Person not found.')
        user = profile.user
        if user.pk == request.user.pk:
            raise PermissionDenied('You cannot change your own account.')
        if (user.is_staff or user.is_superuser) and not request.user.is_staff:
            raise PermissionDenied('Only Mailer administrators can change this account.')
        if profile.mailer_access and 'status' in values and not request.user.is_staff:
            # Status also switches the account on or off in the Mailer.
            raise PermissionDenied('This person can use the Mailer, so only a Mailer administrator can change their status.')
        if 'mailer_access' in values and not request.user.is_staff:
            raise PermissionDenied('Only Mailer administrators can grant Mailer access.')
        before = snapshot(profile, PROFILE_FIELDS)
        for field in PROFILE_FIELDS:
            if field in values:
                setattr(profile, field, values[field])
        changes = diff(before, snapshot(profile, PROFILE_FIELDS))
        if not changes:
            return Response(person_payload(profile, teams_by_user([user.pk])))
        if 'status' in changes:
            profile.decided_at = timezone.now()
            profile.decided_by = request.user
            user.is_active = profile.status == FieldProfile.Status.ACTIVE
            user.save(update_fields=['is_active'])
        profile.save()
        record(request, 'person.updated', user, changes=changes, reason=values.get('reason', ''))
    return Response(person_payload(profile, teams_by_user([user.pk])))


# Teams --------------------------------------------------------------------

class TeamViewSet(FieldViewMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                  mixins.UpdateModelMixin, viewsets.GenericViewSet):
    serializer_class = TeamSerializer
    pagination_class = None
    http_method_names = ['get', 'post', 'patch', 'delete']

    def get_queryset(self):
        teams = Team.objects.prefetch_related(Prefetch(
            'memberships', queryset=TeamMembership.objects.select_related('user__field_profile')))
        if is_manager(self.request.user):
            return teams
        return teams.filter(pk__in=team_ids(self.request.user))

    def get_permissions(self):
        if self.action in ('create', 'partial_update', 'update', 'members', 'member'):
            return [FieldManager()]
        return super().get_permissions()

    def get_throttles(self):
        return [FieldWriteThrottle()] if self.request.method != 'GET' else []

    @transaction.atomic
    def perform_create(self, serializer):
        team = serializer.save(created_by=self.request.user)
        record(self.request, 'team.created', team, changes=diff({}, snapshot(team, ['name', 'description'])))

    @transaction.atomic
    def perform_update(self, serializer):
        team = Team.objects.select_for_update().get(pk=serializer.instance.pk)
        before = snapshot(team, ['name', 'description', 'is_active'])
        team = serializer.save()
        record(self.request, 'team.updated', team, changes=diff(before, snapshot(team, ['name', 'description', 'is_active'])))

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def members(self, request, pk=None):
        team = get_object_or_404(Team.objects.select_for_update(), pk=pk)
        fields = MemberSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        user = User.objects.filter(pk=fields.validated_data['user']).select_related('field_profile').first()
        if user is None or not has_field_access(user):
            raise ValidationError({'user': 'Only active field accounts can join a team.'})
        is_lead = fields.validated_data['is_lead']
        membership = TeamMembership.objects.filter(team=team, user=user, left_at__isnull=True).first()
        if membership is None:
            TeamMembership.objects.create(team=team, user=user, is_lead=is_lead)
            record(request, 'team.member_added', team, changes={'member': [None, display_name(user)], 'is_lead': [None, is_lead]})
            push.notify([user], f'You’re in {team.name}', f'{display_name(request.user)} added you to the team.', '/field/more',
                        tag=f'team-{team.pk}', exclude=request.user)
        elif membership.is_lead != is_lead:
            membership.is_lead = is_lead
            membership.save(update_fields=['is_lead'])
            record(request, 'team.member_updated', team, changes={'member': [display_name(user)] * 2, 'is_lead': [not is_lead, is_lead]})
        return Response(TeamSerializer(self.get_queryset().get(pk=team.pk)).data)

    @action(detail=True, methods=['delete'], url_path=r'members/(?P<user_id>\d+)')
    @transaction.atomic
    def member(self, request, pk=None, user_id=None):
        team = get_object_or_404(Team.objects.select_for_update(), pk=pk)
        membership = TeamMembership.objects.filter(team=team, user_id=user_id, left_at__isnull=True).select_related('user').first()
        if membership is None:
            raise NotFound('This person is not in the team.')
        membership.left_at = timezone.now()
        membership.save(update_fields=['left_at'])
        record(request, 'team.member_removed', team, changes={'member': [display_name(membership.user), None]})
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'])
    def directory(self, request):
        """Every active team, so anyone can see what they could ask to join."""
        teams = (Team.objects.filter(is_active=True)
                 .annotate(member_count=Count('memberships', filter=Q(memberships__left_at__isnull=True,
                                                                      memberships__user__is_active=True)))
                 .order_by('name'))
        return Response([{'id': t.pk, 'name': t.name, 'description': t.description, 'member_count': t.member_count}
                         for t in teams])

    def destroy(self, request, *args, **kwargs):
        raise PermissionDenied('Teams cannot be deleted. Mark the team inactive instead.')


# Join requests ------------------------------------------------------------

def active_membership(team, user):
    return TeamMembership.objects.filter(team=team, user=user, left_at__isnull=True).first()


class JoinRequestViewSet(FieldViewMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """Staff ask to join a team; a manager approves or declines. Requests are never deleted."""

    serializer_class = JoinRequestSerializer
    pagination_class = None
    http_method_names = ['get', 'post']

    def get_queryset(self):
        requests = TeamJoinRequest.objects.select_related(
            'team', 'user__field_profile', 'decided_by__field_profile')
        if not is_manager(self.request.user):
            requests = requests.filter(user=self.request.user)
        wanted = self.request.query_params.get('status')
        if wanted:
            if wanted not in TeamJoinRequest.Status.values:
                raise ValidationError({'status': 'Unknown status.'})
            requests = requests.filter(status=wanted)
        return requests[:200]

    def get_permissions(self):
        if self.action in ('approve', 'decline'):
            return [FieldManager()]
        return super().get_permissions()

    def get_throttles(self):
        return [FieldWriteThrottle()] if self.request.method != 'GET' else []

    def locked_pending(self, pk):
        # Lock the team before the request, as create does, so the two never deadlock.
        found = TeamJoinRequest.objects.filter(pk=pk).values_list('team_id', flat=True).first()
        if found is None:
            raise NotFound('Join request not found.')
        Team.objects.select_for_update().get(pk=found)
        join = TeamJoinRequest.objects.select_for_update().select_related('team', 'user').get(pk=pk)
        if join.status != TeamJoinRequest.Status.PENDING:
            raise ValidationError({'detail': 'This request has already been dealt with.'})
        return join

    def respond(self, join):
        join = TeamJoinRequest.objects.select_related(
            'team', 'user__field_profile', 'decided_by__field_profile').get(pk=join.pk)
        return Response(JoinRequestSerializer(join).data)

    def create(self, request):
        fields = JoinRequestInputSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        with transaction.atomic():
            team = Team.objects.select_for_update().filter(pk=fields.validated_data['team'], is_active=True).first()
            if team is None:
                raise ValidationError({'team': 'Choose an active team.'})
            if active_membership(team, request.user):
                raise ValidationError({'team': f'You are already in {team.name}.'})
            if TeamJoinRequest.objects.filter(team=team, user=request.user,
                                              status=TeamJoinRequest.Status.PENDING).exists():
                raise ValidationError({'team': f'You have already asked to join {team.name}.'})
            join = TeamJoinRequest.objects.create(team=team, user=request.user,
                                                  message=fields.validated_data['message'].strip())
            record(request, 'team.join_requested', team, changes={'member': [None, display_name(request.user)]},
                   reason=join.message)
            push.notify(push.managers(), f'{display_name(request.user)} wants to join {team.name}',
                        join.message or 'Approve or decline the request.', '/field/teams', tag=f'join-{join.pk}',
                        exclude=request.user)
        response = self.respond(join)
        response.status_code = status.HTTP_201_CREATED
        return response

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        with transaction.atomic():
            join = self.locked_pending(pk)
            if join.user_id != request.user.pk:
                raise NotFound('Join request not found.')
            join.status = TeamJoinRequest.Status.CANCELLED
            join.decided_at = timezone.now()
            join.save(update_fields=['status', 'decided_at'])
            record(request, 'team.join_cancelled', join.team, changes={'member': [display_name(join.user), None]})
        return self.respond(join)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        with transaction.atomic():
            join = self.locked_pending(pk)
            if not join.team.is_active:
                raise ValidationError({'detail': f'{join.team.name} is inactive. Reactivate it first.'})
            if not has_field_access(join.user):
                raise ValidationError({'detail': 'This account is not active, so it cannot join a team.'})
            if active_membership(join.team, join.user) is None:
                TeamMembership.objects.create(team=join.team, user=join.user)
            join.status = TeamJoinRequest.Status.APPROVED
            join.decided_at = timezone.now()
            join.decided_by = request.user
            join.save(update_fields=['status', 'decided_at', 'decided_by'])
            record(request, 'team.join_approved', join.team, changes={'member': [None, display_name(join.user)]})
            push.notify([join.user], f'You’re in {join.team.name}', 'Your request to join was approved.', '/field/more',
                        tag=f'join-{join.pk}', exclude=request.user)
        return self.respond(join)

    @action(detail=True, methods=['post'])
    def decline(self, request, pk=None):
        reason = str(request.data.get('reason', '')).strip()
        if len(reason) > 300:
            raise ValidationError({'reason': 'Keep the reason under 300 characters.'})
        with transaction.atomic():
            join = self.locked_pending(pk)
            join.status = TeamJoinRequest.Status.DECLINED
            join.decided_at = timezone.now()
            join.decided_by = request.user
            join.reason = reason
            join.save(update_fields=['status', 'decided_at', 'decided_by', 'reason'])
            record(request, 'team.join_declined', join.team, changes={'member': [display_name(join.user), None]},
                   reason=reason)
            push.notify([join.user], f'Your request to join {join.team.name}', reason or 'A manager declined it this time.',
                        '/field/more', tag=f'join-{join.pk}', exclude=request.user)
        return self.respond(join)


# Organizations ------------------------------------------------------------

class OrganizationViewSet(FieldViewMixin, viewsets.ModelViewSet):
    serializer_class = OrganizationSerializer
    http_method_names = ['get', 'post', 'patch']
    search_fields = ['name', 'town', 'sector', 'contact_name']
    filterset_fields = ['region', 'kind']
    ordering_fields = ['name', 'last_visit_at', 'visit_count', 'created_at']

    def get_queryset(self):
        live = Q(visits__voided_at__isnull=True)
        return Organization.objects.annotate(
            visit_count=Count('visits', filter=live), last_visit_at=Max('visits__visited_at', filter=live)).order_by('name')

    def get_throttles(self):
        return [FieldWriteThrottle()] if self.request.method != 'GET' else []

    @transaction.atomic
    def perform_create(self, serializer):
        organization = serializer.save(created_by=self.request.user)
        record(self.request, 'organization.created', organization, changes=diff({}, snapshot(organization, ORG_FIELDS)))

    @transaction.atomic
    def perform_update(self, serializer):
        organization = Organization.objects.select_for_update().get(pk=serializer.instance.pk)
        if not is_manager(self.request.user) and organization.created_by_id != self.request.user.pk:
            raise PermissionDenied('Only the person who added this organization or a manager can change it.')
        before = snapshot(organization, ORG_FIELDS)
        organization = serializer.save()
        record(self.request, 'organization.updated', organization, changes=diff(before, snapshot(organization, ORG_FIELDS)))


# Visits -------------------------------------------------------------------

def visit_snapshot(visit):
    data = snapshot(visit, VISIT_FIELDS)
    data['organization'] = visit.organization.name
    data['team'] = visit.team.name if visit.team_id else None
    data['participants'] = sorted(display_name(user) for user in visit.participants.all())
    return data


def resolve_participants(author, editor, values):
    if values['mode'] == Visit.Mode.SOLO:
        return [author]
    team = values['team']
    members = {m.user_id: m.user for m in TeamMembership.objects.filter(
        team=team, left_at__isnull=True, user__is_active=True).select_related('user')}
    if not is_manager(editor) and editor.pk not in members:
        raise ValidationError({'team': 'You are not a member of this team.'})
    chosen = set(values.get('participants') or [])
    if author.pk in members:
        chosen.add(author.pk)
    unknown = chosen - members.keys()
    if unknown:
        raise ValidationError({'participants': 'Everyone on a team visit must be a current member of that team.'})
    if len(chosen) < 2:
        raise ValidationError({'participants': 'A team visit needs at least two people. Choose Solo for a visit on your own.'})
    return [members[user_id] for user_id in sorted(chosen)]


def apply_visit(visit, values, participants):
    for field in ('organization', 'visited_at', 'mode', 'team', 'purpose', 'met_name', 'met_role', 'outcome', 'interest',
                  'notes', 'next_step', 'follow_up_on', 'deal_value', 'latitude', 'longitude', 'location_accuracy'):
        default = '' if field in ('met_name', 'met_role', 'notes', 'next_step') else None
        setattr(visit, field, values.get(field, default))
    visit.save()
    VisitParticipant.objects.filter(visit=visit).exclude(user__in=participants).delete()
    existing = set(VisitParticipant.objects.filter(visit=visit).values_list('user_id', flat=True))
    VisitParticipant.objects.bulk_create(VisitParticipant(visit=visit, user=user) for user in participants if user.pk not in existing)


def history_payload(visit):
    events = AuditEvent.objects.filter(target_type='visit', target_id=str(visit.pk)).order_by('at', 'pk')
    names = {}
    for event in events:
        if event.actor_id and event.actor_id not in names:
            actor = User.objects.filter(pk=event.actor_id).select_related('field_profile').first()
            names[event.actor_id] = display_name(actor) if actor else event.actor_label
    return [{'at': event.at, 'action': event.action, 'actor': names.get(event.actor_id, event.actor_label),
             'changes': event.changes, 'reason': event.reason} for event in events]


class VisitViewSet(FieldViewMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = VisitSerializer
    search_fields = ['organization__name', 'organization__town', 'met_name']

    def get_queryset(self):
        visits = visible_visits(self.request.user).select_related(
            'organization', 'team', 'author__field_profile').prefetch_related('participants__field_profile')
        if self.action != 'list':
            return visits
        params = self.request.query_params
        if params.get('include_void') != '1':
            visits = visits.filter(voided_at__isnull=True)
        if params.get('mine') == '1':
            visits = visits.filter(participants=self.request.user)
        for key, field in (('team', 'team_id'), ('organization', 'organization_id'), ('person', 'participants')):
            value = params.get(key)
            if value:
                if not value.isdecimal():
                    raise ValidationError({key: 'Must be a number.'})
                visits = visits.filter(**{field: int(value)})
        if params.get('outcome'):
            visits = visits.filter(outcome=params['outcome'])
        if params.get('from') or params.get('to'):
            start, end = stats.parse_period(params)
            low, high = stats.bounds(start, end)
            visits = visits.filter(visited_at__gte=low, visited_at__lt=high)
        return visits.order_by('-visited_at', '-pk')

    def get_throttles(self):
        return [FieldWriteThrottle()] if self.request.method != 'GET' else []

    def locked(self, pk):
        visible = get_object_or_404(self.get_queryset(), pk=pk)
        return Visit.objects.select_for_update().select_related('organization', 'team').get(pk=visible.pk)

    def retrieve(self, request, *args, **kwargs):
        visit = self.get_object()
        return Response({**self.get_serializer(visit).data, 'history': history_payload(visit)})

    def create(self, request):
        fields = VisitInputSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        values = fields.validated_data
        with transaction.atomic():
            participants = resolve_participants(request.user, request.user, values)
            visit = Visit(author=request.user)
            apply_visit(visit, values, participants)
            record(request, 'visit.created', visit, changes=diff({}, visit_snapshot(visit)))
            push.visit_logged(visit, request.user)
        return Response(self.get_serializer(self.get_queryset().get(pk=visit.pk)).data, status=status.HTTP_201_CREATED)

    def update(self, request, pk=None):
        fields = VisitInputSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        values = fields.validated_data
        with transaction.atomic():
            visit = self.locked(pk)
            if not can_change_visit(request.user, visit):
                raise PermissionDenied('This visit can no longer be edited. Ask a manager to correct it.')
            reason = values.get('reason', '').strip()
            own_recent = visit.author_id == request.user.pk and within_window(visit)
            if not own_recent and len(reason) < 5:
                raise ValidationError({'reason': 'Explain why you are changing this report.'})
            before = visit_snapshot(visit)
            participants = resolve_participants(visit.author, request.user, values)
            apply_visit(visit, values, participants)
            visit.refresh_from_db()
            changes = diff(before, visit_snapshot(visit))
            if changes:
                record(request, 'visit.updated', visit, changes=changes, reason=reason)
        return Response(self.get_serializer(self.get_queryset().get(pk=visit.pk)).data)

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        reason = str(request.data.get('reason', '')).strip()
        if len(reason) < 5 or len(reason) > 500:
            raise ValidationError({'reason': 'Explain in 5 to 500 characters why this report should be voided.'})
        with transaction.atomic():
            visit = self.locked(pk)
            if not can_change_visit(request.user, visit):
                raise PermissionDenied('This visit can no longer be voided. Ask a manager.')
            visit.voided_at = timezone.now()
            visit.voided_by = request.user
            visit.void_reason = reason
            visit.save(update_fields=['voided_at', 'voided_by', 'void_reason', 'updated_at'])
            record(request, 'visit.voided', visit, reason=reason)
        return Response(self.get_serializer(self.get_queryset().get(pk=visit.pk)).data)


@field_view(['GET'])
def follow_ups(request):
    scope = Visit.objects.filter(participants=request.user)
    if request.query_params.get('scope') == 'all':
        if not is_manager(request.user):
            raise PermissionDenied('Only field managers can see everyone’s follow-ups.')
        scope = Visit.objects.all()
    rows = (stats.open_follow_ups(scope.distinct()).select_related('organization', 'team', 'author__field_profile')
            .prefetch_related('participants__field_profile')[:100])
    return Response(VisitSerializer(rows, many=True, context={'request': request}).data)


# Performance ---------------------------------------------------------------

@field_view(['GET'])
def performance(request):
    start, end = stats.parse_period(request.query_params)
    numbers, _, scope = reports.numbers_for(request.user, request.query_params.get('scope', 'me'), start, end)
    return Response({**numbers, 'scope': scope})


# Report downloads ----------------------------------------------------------

EXPORTS = {
    'pdf': (report_pdf.write, 'application/pdf'),
    'xlsx': (report_excel.write, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
}


@field_view(['GET'])
@throttle_classes([ExportThrottle])
def export_report(request, kind):
    """Your own visits, a team you lead, or (managers) any team or everyone, as a PDF or Excel file."""
    writer, content_type = EXPORTS[kind]
    report = reports.gather(request.user, request.query_params)
    content = reports.as_file(writer, report)
    with transaction.atomic():
        record(request, 'report.exported', changes={
            'report': [None, report.scope['name']], 'period': [None, report.period], 'file': [None, kind],
            'visits': [None, len(report.visits)]})
    return HttpResponse(content, content_type=content_type, headers={
        'Content-Disposition': f'attachment; filename="field-visits-{report.start}-to-{report.end}.{kind}"',
        'Cache-Control': 'no-store'})


# Push notifications --------------------------------------------------------

@field_view(['GET'])
def push_settings(request):
    return Response({'public_key': push.public_key()})


def endpoint_hash(endpoint):
    return hashlib.sha256(endpoint.encode()).hexdigest()


@field_view(['POST'])
@throttle_classes([FieldWriteThrottle])
def push_subscribe(request):
    if not push.public_key():
        raise ValidationError({'detail': 'Notifications are not set up on the server yet.'})
    fields = PushSubscriptionSerializer(data=request.data)
    fields.is_valid(raise_exception=True)
    endpoint, keys = fields.validated_data['endpoint'], fields.validated_data['keys']
    with transaction.atomic():
        # A shared phone keeps one address, so it always belongs to whoever turned it on last.
        PushSubscription.objects.update_or_create(endpoint_hash=endpoint_hash(endpoint), defaults={
            'user': request.user, 'endpoint': endpoint, 'p256dh': keys['p256dh'], 'auth': keys['auth']})
        keep = list(PushSubscription.objects.filter(user=request.user).order_by('-pk')
                    .values_list('pk', flat=True)[:push.MAX_DEVICES])
        PushSubscription.objects.filter(user=request.user).exclude(pk__in=keep).delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@field_view(['POST'])
@throttle_classes([FieldWriteThrottle])
def push_unsubscribe(request):
    PushSubscription.objects.filter(user=request.user,
                                    endpoint_hash=endpoint_hash(str(request.data.get('endpoint', '')))).delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@field_view(['POST'])
@throttle_classes([FieldWriteThrottle])
def push_test(request):
    push.notify([request.user], 'Notifications are on', 'You’ll hear about follow-ups, team visits and requests here.',
                '/field', tag='test')
    return Response(status=status.HTTP_204_NO_CONTENT)


# Audit log -----------------------------------------------------------------

@field_view(['GET'], manager=True)
def audit_log(request):
    events = AuditEvent.objects.all()
    params = request.query_params
    if params.get('actor'):
        if not params['actor'].isdecimal():
            raise ValidationError({'actor': 'Must be a number.'})
        events = events.filter(actor_id=int(params['actor']))
    if params.get('action'):
        events = events.filter(action__startswith=params['action'][:50])
    if params.get('target_type') and params.get('target_id'):
        events = events.filter(target_type=params['target_type'][:30], target_id=params['target_id'][:40])
    if params.get('from') or params.get('to'):
        start, end = stats.parse_period(params)
        low, high = stats.bounds(start, end)
        events = events.filter(at__gte=low, at__lt=high)
    paginator = AuditPagination()
    page = paginator.paginate_queryset(events.order_by('-at', '-pk'), request)
    actors = {user.pk: user for user in User.objects.filter(pk__in={e.actor_id for e in page if e.actor_id}).select_related('field_profile')}
    return paginator.get_paginated_response([{
        'id': event.pk, 'at': event.at, 'action': event.action,
        'actor': display_name(actors[event.actor_id]) if event.actor_id in actors else event.actor_label,
        'actor_id': event.actor_id, 'target_type': event.target_type, 'target_id': event.target_id,
        'target_label': event.target_label, 'changes': event.changes, 'reason': event.reason,
        'ip': event.ip, 'user_agent': event.user_agent,
    } for event in page])

