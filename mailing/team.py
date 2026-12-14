import hashlib
import secrets
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from field.access import has_mailer_access, mailer_users

from .models import TeamInvitation
from .permissions import IsEmailAdmin


User = get_user_model()
ROLES = ('campaign_user', 'audience_manager', 'mailer_admin')
AUDIENCE_PERMISSION = Q(content_type__app_label='mailing', codename='manage_shared_audience')
INVITE_LIFETIME = timedelta(days=2)


class AccountRole(serializers.Serializer):
    role = serializers.ChoiceField(choices=ROLES)


class NewAccount(AccountRole):
    username = serializers.CharField(max_length=150, validators=User._meta.get_field('username').validators)
    email = serializers.EmailField(required=False, allow_blank=True)


class AccountChange(AccountRole):
    role = serializers.ChoiceField(choices=ROLES, required=False)
    deactivate = serializers.ChoiceField(choices=[True], required=False)

    def validate(self, attrs):
        if not attrs:
            raise ValidationError('Provide a new role or choose deactivation.')
        return attrs


class InviteAcceptance(serializers.Serializer):
    token = serializers.RegexField(r'^[A-Za-z0-9_-]{43}$')
    password = serializers.CharField(min_length=1, max_length=128, trim_whitespace=False, write_only=True)


class InviteThrottle(AnonRateThrottle):
    scope = 'team_invitation'
    rate = '20/min'


def _token_hash(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _issue_invitation(user):
    token = secrets.token_urlsafe(32)
    expires = timezone.now() + INVITE_LIFETIME
    TeamInvitation.objects.update_or_create(
        user=user, defaults={'token_hash': _token_hash(token), 'expires_at': expires},
    )
    return {
        'invitation_url': f"{settings.FRONTEND_URL.rstrip('/')}/invite#{quote(token, safe='')}",
        'expires_at': expires,
    }


def _apply_role(user, role):
    permission = Permission.objects.get(AUDIENCE_PERMISSION)
    # Django groups are managed separately and may grant this permission independently.
    if role == 'campaign_user' and user.groups.filter(permissions=permission).exists():
        raise ValidationError({'role': 'Remove the audience permission from this user’s Django groups first.'})
    user.is_staff = role == 'mailer_admin'
    user.save(update_fields=['is_staff'])
    if role == 'audience_manager':
        user.user_permissions.add(permission)
    else:
        user.user_permissions.remove(permission)


def _account(user, actor):
    invitation = getattr(user, 'teaminvitation', None)
    if user.is_staff:
        role = 'mailer_admin'
    else:
        role = 'audience_manager' if _permissions(user).filter(AUDIENCE_PERMISSION).exists() else 'campaign_user'
    return {
        'id': user.pk,
        'username': user.get_username(),
        'email': user.email,
        'role': role,
        'status': 'active' if user.is_active else 'invited' if invitation else 'inactive',
        'expires_at': invitation.expires_at if invitation else None,
        'can_manage': not _is_protected(user, actor),
    }


def _permissions(user):
    return Permission.objects.filter(Q(user=user) | Q(group__user=user))


def _is_protected(user, actor):
    if user.is_superuser or user.pk == actor.pk:
        return True
    # Keep accounts with Django-specific permissions under Django Admin control.
    return _permissions(user).exclude(AUDIENCE_PERMISSION).exists()


def _protect_account(user, actor):
    if _is_protected(user, actor):
        raise PermissionDenied('This account is protected from changes in Mailer.')


def _locked_target(actor, target_id):
    # Serialize concurrent admin changes and check that the caller still has access.
    accounts = User.objects.select_for_update().filter(
        Q(is_staff=True) | Q(pk__in=[actor.pk, target_id]),
    ).order_by('pk')
    users = {user.pk: user for user in accounts}
    current_actor = users[actor.pk]
    if not current_actor.is_staff or not current_actor.is_active:
        raise PermissionDenied('Your administrator access has changed.')
    target = users.get(target_id)
    if target is None or not has_mailer_access(target):
        raise NotFound('User not found.')
    _protect_account(target, current_actor)
    return target


@api_view(['GET', 'POST'])
@permission_classes([IsEmailAdmin])
def team_users(request):
    if request.method == 'GET':
        users = mailer_users(User.objects.select_related('teaminvitation')).order_by('username')
        return Response([_account(user, request.user) for user in users])
    fields = NewAccount(data=request.data)
    fields.is_valid(raise_exception=True)
    values = fields.validated_data
    try:
        with transaction.atomic():
            actor = User.objects.select_for_update().get(pk=request.user.pk)
            if not actor.is_staff or not actor.is_active:
                raise PermissionDenied('Your administrator access has changed.')
            username = User.normalize_username(values['username'])
            if User.objects.filter(username__iexact=username).exists():
                raise ValidationError({'username': 'This username already exists.'})
            user = User.objects.create_user(username, email=values.get('email', ''), is_active=False)
            _apply_role(user, values['role'])
            invitation = _issue_invitation(user)
    except IntegrityError:
        raise ValidationError({'username': 'This username already exists.'})
    user.refresh_from_db()
    return Response({**_account(user, request.user), **invitation}, status=201,
                    headers={'Cache-Control': 'no-store'})


@api_view(['PATCH'])
@permission_classes([IsEmailAdmin])
@transaction.atomic
def team_user(request, pk):
    fields = AccountChange(data=request.data)
    fields.is_valid(raise_exception=True)
    values = fields.validated_data
    target = _locked_target(request.user, pk)
    if 'role' in values:
        _apply_role(target, values['role'])
        target.refresh_from_db()
    if values.get('deactivate'):
        target.is_active = False
        target.save(update_fields=['is_active'])
        TeamInvitation.objects.filter(user=target).delete()
    return Response(_account(target, request.user))


@api_view(['POST'])
@permission_classes([IsEmailAdmin])
@transaction.atomic
def invite_again(request, pk):
    target = _locked_target(request.user, pk)
    if target.is_active or target.has_usable_password() or not TeamInvitation.objects.filter(user=target).exists():
        raise ValidationError('Only pending invitations can be replaced.')
    return Response(_issue_invitation(target), headers={'Cache-Control': 'no-store'})


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([InviteThrottle])
@transaction.atomic
def accept_invite(request):
    fields = InviteAcceptance(data=request.data)
    fields.is_valid(raise_exception=True)
    token_hash = _token_hash(fields.validated_data['token'])
    user_id = TeamInvitation.objects.filter(token_hash=token_hash).values_list('user_id', flat=True).first()
    if user_id is None:
        raise ValidationError('This invitation is invalid or expired.')
    user = User.objects.select_for_update().filter(pk=user_id).first()
    invite = TeamInvitation.objects.select_for_update().filter(user_id=user_id, token_hash=token_hash).first()
    if not user or not invite or invite.expires_at <= timezone.now() or user.is_active or user.has_usable_password():
        raise ValidationError('This invitation is invalid or expired.')
    password = fields.validated_data['password']
    try:
        validate_password(password, user)
    except DjangoValidationError as exc:
        raise ValidationError({'password': exc.messages})
    user.set_password(password)
    user.is_active = True
    user.save(update_fields=['password', 'is_active'])
    invite.delete()
    return Response(status=204)
