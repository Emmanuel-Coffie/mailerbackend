from django.contrib.auth import get_user_model
from rest_framework.exceptions import NotFound, PermissionDenied


def workspace_for(request):
    user = request.user
    selected = request.query_params.get('workspace')
    if selected == 'mine' or (selected is None and not user.is_staff):
        return str(user.pk)
    if not user.is_staff:
        raise PermissionDenied('Only administrators can switch workspaces.')
    if selected in (None, 'legacy'):
        return ''
    if not selected.isascii() or not selected.isdecimal() or len(selected) > 18:
        raise NotFound('Workspace not found.')
    if not get_user_model().objects.filter(pk=int(selected)).exists():
        raise NotFound('Workspace not found.')
    return str(int(selected))
