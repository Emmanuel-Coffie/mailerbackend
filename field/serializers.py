from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import serializers

from .access import display_name
from .models import REGIONS, FieldProfile, Organization, Team, TeamJoinRequest, Visit, phone_validator
from .push import allowed_endpoint


User = get_user_model()


def person_brief(user):
    return {'id': user.pk, 'name': display_name(user)}


class SignupSerializer(serializers.Serializer):
    full_name = serializers.CharField(min_length=2, max_length=150)
    username = serializers.CharField(max_length=150, validators=User._meta.get_field('username').validators)
    email = serializers.EmailField(max_length=254)
    phone = serializers.CharField(max_length=20, validators=[phone_validator])
    password = serializers.CharField(min_length=1, max_length=128, trim_whitespace=False, write_only=True)


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(max_length=128, trim_whitespace=False)


class PersonChangeSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[
        FieldProfile.Status.ACTIVE, FieldProfile.Status.REJECTED, FieldProfile.Status.SUSPENDED], required=False)
    role = serializers.ChoiceField(choices=FieldProfile.Role.choices, required=False)
    mailer_access = serializers.BooleanField(required=False)
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def validate(self, attrs):
        if not {'status', 'role', 'mailer_access'} & attrs.keys():
            raise serializers.ValidationError('Choose a status, role or Mailer access change.')
        return attrs


class TeamSerializer(serializers.ModelSerializer):
    members = serializers.SerializerMethodField()

    class Meta:
        model = Team
        fields = ['id', 'name', 'description', 'is_active', 'created_at', 'members']
        read_only_fields = ['created_at']

    def get_members(self, team):
        active = [m for m in team.memberships.all() if m.left_at is None and m.user.is_active]
        return sorted(({**person_brief(m.user), 'is_lead': m.is_lead, 'joined_at': m.joined_at} for m in active),
                      key=lambda member: (not member['is_lead'], member['name'].lower()))


class MemberSerializer(serializers.Serializer):
    user = serializers.IntegerField(min_value=1)
    is_lead = serializers.BooleanField(default=False)


class JoinRequestInputSerializer(serializers.Serializer):
    team = serializers.IntegerField(min_value=1)
    message = serializers.CharField(max_length=300, required=False, allow_blank=True, default='')


class JoinRequestSerializer(serializers.ModelSerializer):
    team = serializers.SerializerMethodField()
    person = serializers.SerializerMethodField()
    decided_by = serializers.SerializerMethodField()

    class Meta:
        model = TeamJoinRequest
        fields = ['id', 'team', 'person', 'message', 'status', 'created_at', 'decided_at', 'decided_by', 'reason']

    def get_team(self, request):
        return {'id': request.team_id, 'name': request.team.name}

    def get_person(self, request):
        return person_brief(request.user)

    def get_decided_by(self, request):
        return person_brief(request.decided_by) if request.decided_by else None


class OrganizationSerializer(serializers.ModelSerializer):
    visit_count = serializers.IntegerField(read_only=True, default=0)
    last_visit_at = serializers.DateTimeField(read_only=True, default=None)
    region = serializers.ChoiceField(choices=REGIONS)

    class Meta:
        model = Organization
        fields = ['id', 'name', 'kind', 'sector', 'region', 'town', 'address', 'contact_name', 'contact_role',
                  'contact_phone', 'contact_email', 'created_at', 'updated_at', 'visit_count', 'last_visit_at']
        read_only_fields = ['created_at', 'updated_at']

    def validate(self, attrs):
        name = attrs.get('name', getattr(self.instance, 'name', '')).strip()
        town = attrs.get('town', getattr(self.instance, 'town', '')).strip()
        duplicate = Organization.objects.filter(name__iexact=name, town__iexact=town)
        if self.instance is not None:
            duplicate = duplicate.exclude(pk=self.instance.pk)
        existing = duplicate.first()
        if existing:
            raise serializers.ValidationError({'name': f'{existing.name} in {existing.town} is already listed. Pick it from the list.'})
        return {**attrs, 'name': name, 'town': town} if 'name' in attrs or 'town' in attrs else attrs


class VisitInputSerializer(serializers.Serializer):
    organization = serializers.PrimaryKeyRelatedField(queryset=Organization.objects.all())
    visited_at = serializers.DateTimeField()
    mode = serializers.ChoiceField(choices=Visit.Mode.choices)
    team = serializers.PrimaryKeyRelatedField(queryset=Team.objects.filter(is_active=True), allow_null=True, required=False)
    participants = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, max_length=30)
    purpose = serializers.ChoiceField(choices=Visit.Purpose.choices)
    met_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    met_role = serializers.CharField(max_length=100, required=False, allow_blank=True)
    outcome = serializers.ChoiceField(choices=Visit.Outcome.choices)
    interest = serializers.IntegerField(min_value=1, max_value=5, required=False, allow_null=True)
    notes = serializers.CharField(max_length=4000, required=False, allow_blank=True)
    next_step = serializers.CharField(max_length=300, required=False, allow_blank=True)
    follow_up_on = serializers.DateField(required=False, allow_null=True)
    deal_value = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0, required=False, allow_null=True)
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-90, max_value=90, required=False, allow_null=True)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-180, max_value=180, required=False, allow_null=True)
    location_accuracy = serializers.IntegerField(min_value=0, max_value=100000, required=False, allow_null=True)
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def validate(self, attrs):
        errors = {}
        if attrs['visited_at'] > timezone.now() + timedelta(minutes=10):
            errors['visited_at'] = 'The visit time cannot be in the future.'
        follow_up = attrs.get('follow_up_on')
        if follow_up and follow_up < timezone.localdate(attrs['visited_at']):
            errors['follow_up_on'] = 'The follow-up date must be on or after the visit.'
        if (attrs.get('latitude') is None) != (attrs.get('longitude') is None):
            errors['latitude'] = 'Send both latitude and longitude, or neither.'
        if attrs['mode'] == Visit.Mode.TEAM and not attrs.get('team'):
            errors['team'] = 'Choose the team that made this visit.'
        if errors:
            raise serializers.ValidationError(errors)
        if attrs['mode'] == Visit.Mode.SOLO:
            attrs['team'] = None
        return attrs


class VisitSerializer(serializers.ModelSerializer):
    organization = serializers.SerializerMethodField()
    team = serializers.SerializerMethodField()
    participants = serializers.SerializerMethodField()
    author = serializers.SerializerMethodField()
    is_void = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()

    class Meta:
        model = Visit
        fields = ['id', 'organization', 'visited_at', 'mode', 'team', 'participants', 'purpose', 'met_name', 'met_role',
                  'outcome', 'interest', 'notes', 'next_step', 'follow_up_on', 'deal_value', 'latitude', 'longitude',
                  'location_accuracy', 'author', 'created_at', 'updated_at', 'is_void', 'voided_at', 'void_reason', 'can_edit']

    def get_organization(self, visit):
        org = visit.organization
        return {'id': org.pk, 'name': org.name, 'town': org.town, 'region': org.region, 'kind': org.kind}

    def get_team(self, visit):
        return {'id': visit.team.pk, 'name': visit.team.name} if visit.team else None

    def get_participants(self, visit):
        return sorted((person_brief(user) for user in visit.participants.all()), key=lambda p: p['name'].lower())

    def get_author(self, visit):
        return person_brief(visit.author)

    def get_is_void(self, visit):
        return visit.voided_at is not None

    def get_can_edit(self, visit):
        from .views import can_change_visit
        return can_change_visit(self.context['request'].user, visit)


class PushKeysSerializer(serializers.Serializer):
    p256dh = serializers.RegexField(r'^[A-Za-z0-9_-]{80,100}=*$', max_length=150)
    auth = serializers.RegexField(r'^[A-Za-z0-9_-]{16,40}=*$', max_length=50)


class PushSubscriptionSerializer(serializers.Serializer):
    endpoint = serializers.URLField(max_length=1000)
    keys = PushKeysSerializer()

    def validate_endpoint(self, value):
        if not allowed_endpoint(value):
            raise serializers.ValidationError('This browser’s notification service is not supported.')
        return value
