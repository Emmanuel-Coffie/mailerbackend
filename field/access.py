from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from .models import FieldProfile, TeamMembership


def profile_of(user):
    try:
        return user.field_profile
    except (ObjectDoesNotExist, AttributeError):
        return None


def has_mailer_access(user):
    # Accounts without a field profile are Mailer accounts; field accounts need an explicit grant.
    profile = profile_of(user)
    return user.is_staff or profile is None or profile.mailer_access


def mailer_users(users):
    """Limit a user queryset to accounts that can use the Mailer."""
    return users.filter(Q(is_staff=True) | Q(field_profile__isnull=True) | Q(field_profile__mailer_access=True))


def has_field_access(user):
    if not user.is_authenticated or not user.is_active:
        return False
    profile = profile_of(user)
    return user.is_staff or (profile is not None and profile.status == FieldProfile.Status.ACTIVE)


def is_manager(user):
    if not has_field_access(user):
        return False
    profile = profile_of(user)
    return user.is_staff or profile.role == FieldProfile.Role.MANAGER


def team_ids(user):
    return list(TeamMembership.objects.filter(user=user, left_at__isnull=True, team__is_active=True)
                .values_list('team_id', flat=True))


def display_name(user):
    profile = profile_of(user)
    return (profile.full_name if profile else user.get_full_name()) or user.get_username()


class FieldAccess(BasePermission):
    message = 'This account does not have access to field reporting.'

    def has_permission(self, request, view):
        return has_field_access(request.user)


class FieldManager(BasePermission):
    message = 'Only field managers can do this.'

    def has_permission(self, request, view):
        return is_manager(request.user)


class MailerJWTAuthentication(JWTAuthentication):
    """Default authentication for the Mailer API: field-only accounts are refused."""

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if not has_mailer_access(user):
            raise AuthenticationFailed('This account cannot use the Mailer.', code='mailer_access')
        return user


class MailerTokenSerializer(TokenObtainPairSerializer):
    def validate(self, attrs):
        data = super().validate(attrs)
        if not has_mailer_access(self.user):
            raise AuthenticationFailed(self.error_messages['no_active_account'], 'no_active_account')
        return data
