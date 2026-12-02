from rest_framework.permissions import BasePermission, SAFE_METHODS

def can_manage_audience(user):
    return user.is_staff or user.has_perm('mailing.manage_shared_audience')


class SharedAudiencePermission(BasePermission):
    message = 'Only audience managers can change shared contacts and lists.'

    def has_permission(self, request, view):
        return request.method in SAFE_METHODS or can_manage_audience(request.user)


class IsEmailAdmin(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_staff)
