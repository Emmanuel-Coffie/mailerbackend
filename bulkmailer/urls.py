from django.contrib import admin
from django.urls import include, path
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from field.access import MailerTokenSerializer

urlpatterns = [path('admin/', admin.site.urls),
    path('api/auth/token/', TokenObtainPairView.as_view(serializer_class=MailerTokenSerializer)),
    path('api/auth/token/refresh/', TokenRefreshView.as_view()),
    path('api/email/', include('mailing.urls')),
    path('api/field/', include('field.urls'))]

handler404 = 'bulkmailer.errors.not_found'
handler500 = 'bulkmailer.errors.server_error'
