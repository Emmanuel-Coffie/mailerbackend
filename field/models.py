from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone


User = settings.AUTH_USER_MODEL
phone_validator = RegexValidator(r'^\+?[0-9][0-9 ]{8,15}$', 'Enter a valid phone number, for example 024 123 4567.')

REGIONS = [(name, name) for name in (
    'Ahafo', 'Ashanti', 'Bono', 'Bono East', 'Central', 'Eastern', 'Greater Accra', 'North East',
    'Northern', 'Oti', 'Savannah', 'Upper East', 'Upper West', 'Volta', 'Western', 'Western North',
)]


class FieldProfile(models.Model):
    class Role(models.TextChoices):
        STAFF = 'staff', 'Field staff'
        MANAGER = 'manager', 'Field manager'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for approval'
        ACTIVE = 'active', 'Active'
        REJECTED = 'rejected', 'Rejected'
        SUSPENDED = 'suspended', 'Suspended'

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='field_profile')
    full_name = models.CharField(max_length=150)
    phone = models.CharField(max_length=20, validators=[phone_validator])
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.STAFF)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    # Field accounts cannot use the Mailer until a Mailer administrator grants it.
    mailer_access = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ['full_name']

    def __str__(self):
        return self.full_name


class Team(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.CharField(max_length=300, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class TeamMembership(models.Model):
    team = models.ForeignKey(Team, on_delete=models.PROTECT, related_name='memberships')
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name='field_memberships')
    is_lead = models.BooleanField(default=False)
    joined_at = models.DateTimeField(default=timezone.now)
    # Memberships end instead of being deleted, so older reports keep their team history.
    left_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['team', 'left_at']), models.Index(fields=['user', 'left_at'])]


class TeamJoinRequest(models.Model):
    """A field user's request to join a team, decided by a manager."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting'
        APPROVED = 'approved', 'Approved'
        DECLINED = 'declined', 'Declined'
        CANCELLED = 'cancelled', 'Cancelled'

    team = models.ForeignKey(Team, on_delete=models.PROTECT, related_name='join_requests')
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name='team_join_requests')
    message = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['team', 'user', 'status'])]

    def __str__(self):
        return f'{self.user} to {self.team}'


class Organization(models.Model):
    class Kind(models.TextChoices):
        COMPANY = 'company', 'Company'
        SCHOOL = 'school', 'School or university'
        HOSPITAL = 'hospital', 'Hospital or clinic'
        GOVERNMENT = 'government', 'Government agency'
        NGO = 'ngo', 'NGO'
        RELIGIOUS = 'religious', 'Church or mosque'
        OTHER = 'other', 'Other'

    name = models.CharField(max_length=200, db_index=True)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.COMPANY)
    sector = models.CharField(max_length=100, blank=True)
    region = models.CharField(max_length=20, choices=REGIONS)
    town = models.CharField(max_length=100)
    address = models.CharField(max_length=255, blank=True)
    contact_name = models.CharField(max_length=150, blank=True)
    contact_role = models.CharField(max_length=100, blank=True)
    contact_phone = models.CharField(max_length=20, blank=True, validators=[phone_validator])
    contact_email = models.EmailField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Visit(models.Model):
    class Mode(models.TextChoices):
        SOLO = 'solo', 'Solo visit'
        TEAM = 'team', 'Team visit'

    class Purpose(models.TextChoices):
        FIRST = 'first_visit', 'First visit'
        FOLLOW_UP = 'follow_up', 'Follow-up'
        PRESENTATION = 'presentation', 'Presentation or demo'
        PROPOSAL = 'proposal_delivery', 'Proposal delivery'
        SIGNING = 'contract_signing', 'Contract signing'
        OTHER = 'other', 'Other'

    class Outcome(models.TextChoices):
        INTERESTED = 'interested', 'Interested'
        FOLLOW_UP = 'needs_follow_up', 'Needs follow-up'
        PROPOSAL = 'proposal_requested', 'Proposal requested'
        WON = 'deal_won', 'Deal won'
        NOT_INTERESTED = 'not_interested', 'Not interested'
        LOST = 'deal_lost', 'Deal lost'

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name='visits')
    visited_at = models.DateTimeField(db_index=True)
    mode = models.CharField(max_length=4, choices=Mode.choices, default=Mode.SOLO)
    team = models.ForeignKey(Team, null=True, blank=True, on_delete=models.PROTECT, related_name='visits')
    participants = models.ManyToManyField(User, through='VisitParticipant', related_name='field_visits')
    purpose = models.CharField(max_length=20, choices=Purpose.choices)
    met_name = models.CharField(max_length=150, blank=True)
    met_role = models.CharField(max_length=100, blank=True)
    outcome = models.CharField(max_length=20, choices=Outcome.choices, db_index=True)
    interest = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)])
    notes = models.TextField(blank=True)
    next_step = models.CharField(max_length=300, blank=True)
    follow_up_on = models.DateField(null=True, blank=True, db_index=True)
    deal_value = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    location_accuracy = models.PositiveIntegerField(null=True, blank=True)
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    void_reason = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['-visited_at', '-pk']
        indexes = [models.Index(fields=['organization', 'visited_at'])]

    def __str__(self):
        return f'{self.organization.name} on {self.visited_at:%Y-%m-%d}'


class VisitParticipant(models.Model):
    visit = models.ForeignKey(Visit, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['visit', 'user'], name='unique_visit_participant')]


class PushSubscription(models.Model):
    """One phone or browser that turned on notifications."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = models.URLField(max_length=1000)
    endpoint_hash = models.CharField(max_length=64, unique=True)  # sha256; the address itself is too long to index
    p256dh = models.CharField(max_length=150)
    auth = models.CharField(max_length=50)
    created_at = models.DateTimeField(default=timezone.now)
    reminded_on = models.DateField(null=True, blank=True)


class LoginAttempt(models.Model):
    """Failed field sign-ins per username and address, locked row by row so counts stay exact."""

    key = models.CharField(max_length=64, unique=True)  # sha256 of username and client address
    failures = models.PositiveSmallIntegerField(default=0)
    window_start = models.DateTimeField()


class AuditQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PermissionDenied('Audit events cannot be changed.')

    def delete(self):
        raise PermissionDenied('Audit events cannot be deleted.')


class AuditEvent(models.Model):
    at = models.DateTimeField(default=timezone.now, db_index=True)
    # No database constraint, so removing a user never rewrites the trail.
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.DO_NOTHING, db_constraint=False, related_name='+')
    actor_label = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=50, db_index=True)
    target_type = models.CharField(max_length=30, blank=True)
    target_id = models.CharField(max_length=40, blank=True)
    target_label = models.CharField(max_length=200, blank=True)
    changes = models.JSONField(default=dict, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)

    objects = AuditQuerySet.as_manager()

    class Meta:
        ordering = ['-at', '-pk']
        indexes = [models.Index(fields=['target_type', 'target_id']), models.Index(fields=['actor', 'at'])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionDenied('Audit events cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionDenied('Audit events cannot be deleted.')
