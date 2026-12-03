from django.urls import include, path
from rest_framework.routers import DefaultRouter
from .views import ContactViewSet, ContactListViewSet, EmailTemplateViewSet, CampaignViewSet, dashboard, settings_status, unsubscribe, workspaces
from .sender import workspace_sender
from .webhooks import resend_webhook
from .team import accept_invite, invite_again, team_user, team_users

router = DefaultRouter()
router.register('contacts', ContactViewSet)
router.register('lists', ContactListViewSet)
router.register('templates', EmailTemplateViewSet)
router.register('campaigns', CampaignViewSet)
urlpatterns = [path('', include(router.urls)), path('dashboard/', dashboard), path('workspaces/', workspaces), path('settings/status/', settings_status),
    path('settings/sender/', workspace_sender),
    path('team/users/', team_users),
    path('team/users/<int:pk>/', team_user),
    path('team/users/<int:pk>/invite/', invite_again),
    path('team/accept-invite/', accept_invite),
    path('unsubscribe/<str:token>/', unsubscribe), path('webhooks/resend/', resend_webhook)]
