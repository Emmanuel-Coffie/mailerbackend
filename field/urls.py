from django.urls import include, path, re_path
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView

from . import views

router = DefaultRouter()
router.register('teams', views.TeamViewSet, basename='field-team')
router.register('join-requests', views.JoinRequestViewSet, basename='field-join-request')
router.register('organizations', views.OrganizationViewSet, basename='field-organization')
router.register('visits', views.VisitViewSet, basename='field-visit')

urlpatterns = [
    path('auth/signup/', views.signup),
    path('auth/token/', views.login),
    path('auth/token/refresh/', TokenRefreshView.as_view()),
    path('me/', views.me),
    path('people/', views.people),
    path('people/<int:pk>/', views.person),
    path('follow-ups/', views.follow_ups),
    path('performance/', views.performance),
    re_path(r'^export/(?P<kind>pdf|xlsx)/$', views.export_report),
    path('push/', views.push_settings),
    path('push/subscribe/', views.push_subscribe),
    path('push/unsubscribe/', views.push_unsubscribe),
    path('push/test/', views.push_test),
    path('audit/', views.audit_log),
    path('', include(router.urls)),
]
