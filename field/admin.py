from django.contrib import admin

from .models import AuditEvent, FieldProfile, Organization, Team, TeamJoinRequest, TeamMembership, Visit


class ReadOnlyAdmin(admin.ModelAdmin):
    """Field records change through the app so every change reaches the audit trail."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FieldProfile)
class FieldProfileAdmin(ReadOnlyAdmin):
    list_display = ['full_name', 'user', 'role', 'status', 'mailer_access', 'created_at']
    list_filter = ['status', 'role', 'mailer_access']
    search_fields = ['full_name', 'user__username', 'user__email']


@admin.register(Team)
class TeamAdmin(ReadOnlyAdmin):
    list_display = ['name', 'is_active', 'created_at']


@admin.register(TeamMembership)
class TeamMembershipAdmin(ReadOnlyAdmin):
    list_display = ['team', 'user', 'is_lead', 'joined_at', 'left_at']
    list_filter = ['team']


@admin.register(TeamJoinRequest)
class TeamJoinRequestAdmin(ReadOnlyAdmin):
    list_display = ['team', 'user', 'status', 'created_at', 'decided_at']
    list_filter = ['status', 'team']


@admin.register(Organization)
class OrganizationAdmin(ReadOnlyAdmin):
    list_display = ['name', 'kind', 'region', 'town', 'created_at']
    list_filter = ['kind', 'region']
    search_fields = ['name', 'town']


@admin.register(Visit)
class VisitAdmin(ReadOnlyAdmin):
    list_display = ['organization', 'visited_at', 'mode', 'outcome', 'author', 'voided_at']
    list_filter = ['mode', 'outcome']


@admin.register(AuditEvent)
class AuditEventAdmin(ReadOnlyAdmin):
    list_display = ['at', 'actor_label', 'action', 'target_type', 'target_label', 'ip']
    list_filter = ['action', 'target_type']
    search_fields = ['actor_label', 'target_label']
