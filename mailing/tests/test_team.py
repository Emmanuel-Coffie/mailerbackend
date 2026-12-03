from datetime import timedelta
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mailing.models import TeamInvitation


User = get_user_model()
USERS = '/api/email/team/users/'
ACCEPT = '/api/email/team/accept-invite/'
LOGIN = '/api/auth/token/'
PASSWORD = 'safe-phrase-482-Tulip!'


class TeamTests(TestCase):
    def setUp(self):
        self.addCleanup(cache.clear)
        self.client = APIClient()
        self.admin = User.objects.create_user('operator', password=PASSWORD, is_staff=True)
        self.member = User.objects.create_user('member', password=PASSWORD)
        self.client.force_authenticate(self.admin)

    def invite(self, username='new-user', role='campaign_user'):
        response = self.client.post(USERS, {'username': username, 'role': role})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['status'], 'invited')
        return response.data, urlparse(response.data['invitation_url']).fragment

    def test_admin_can_invite_and_user_sets_own_password(self):
        account, token = self.invite(role='audience_manager')
        self.assertEqual(account['role'], 'audience_manager')
        saved = User.objects.get(pk=account['id'])
        self.assertFalse(saved.is_active)
        self.assertFalse(saved.has_usable_password())
        self.assertNotEqual(TeamInvitation.objects.get(user=saved).token_hash, token)
        self.assertNotIn('invitation_url', self.client.get(USERS).data[0])
        visitor = APIClient()
        self.assertEqual(visitor.post(LOGIN, {'username': saved.username, 'password': PASSWORD}).status_code, 401)
        self.assertEqual(visitor.post(ACCEPT, {'token': token, 'password': '12345'}).status_code, 400)
        self.assertEqual(visitor.post(ACCEPT, {'token': token, 'password': PASSWORD}).status_code, 204)
        self.assertEqual(visitor.post(ACCEPT, {'token': token, 'password': PASSWORD}).status_code, 400)
        self.assertEqual(visitor.post(LOGIN, {'username': saved.username, 'password': PASSWORD}).status_code, 200)
        saved.refresh_from_db()
        self.assertFalse(saved.is_staff)
        self.assertTrue(saved.has_perm('mailing.manage_shared_audience'))

    def test_replacing_expired_invitation_and_revoking_pending_invitation(self):
        account, old = self.invite()
        TeamInvitation.objects.filter(user_id=account['id']).update(expires_at=timezone.now() - timedelta(seconds=1))
        visitor = APIClient()
        self.assertEqual(visitor.post(ACCEPT, {'token': old, 'password': PASSWORD}).status_code, 400)
        path = f"{USERS}{account['id']}/"
        result = self.client.post(path + 'invite/')
        self.assertEqual(result.status_code, 200)
        replacement = urlparse(result.data['invitation_url']).fragment
        self.assertNotEqual(old, replacement)
        self.assertEqual(visitor.post(ACCEPT, {'token': old, 'password': PASSWORD}).status_code, 400)
        self.assertEqual(self.client.patch(path, {'deactivate': True}).data['status'], 'inactive')
        self.assertEqual(visitor.post(ACCEPT, {'token': replacement, 'password': PASSWORD}).status_code, 400)
        self.assertEqual(self.client.post(path + 'invite/').status_code, 400)

    def test_permissions_and_protected_accounts(self):
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(USERS).status_code, 403)
        self.assertEqual(self.client.post(USERS, {'username': 'bad', 'role': 'mailer_admin'}).status_code, 403)
        self.assertEqual(self.client.patch(f'{USERS}{self.member.pk}/', {'role': 'mailer_admin'}).status_code, 403)
        self.assertEqual(self.client.post(f'{USERS}{self.admin.pk}/invite/').status_code, 403)
        self.client.force_authenticate(self.admin)
        root = User.objects.create_superuser('root', password=PASSWORD)
        privileged = User.objects.create_user('django-operator', is_active=False)
        privileged.user_permissions.add(Permission.objects.get(content_type__app_label='auth', codename='change_user'))
        for target in (root, self.admin, privileged):
            self.assertEqual(self.client.patch(f'{USERS}{target.pk}/', {'deactivate': True}).status_code, 403)

    def test_role_changes_and_deactivation_stop_active_access(self):
        path = f'{USERS}{self.member.pk}/'
        for role in ('audience_manager', 'mailer_admin', 'campaign_user'):
            response = self.client.patch(path, {'role': role})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['role'], role)
        visitor = APIClient()
        login = visitor.post(LOGIN, {'username': self.member.username, 'password': PASSWORD})
        visitor.credentials(HTTP_AUTHORIZATION='Bearer ' + login.data['access'])
        self.assertEqual(visitor.get('/api/email/workspaces/').status_code, 200)
        self.assertEqual(self.client.patch(path, {'deactivate': True}).data['status'], 'inactive')
        self.assertEqual(visitor.get('/api/email/workspaces/').status_code, 401)
        self.assertEqual(visitor.post(LOGIN, {'username': self.member.username, 'password': PASSWORD}).status_code, 401)

    def test_duplicate_and_invalid_roles_are_rejected(self):
        self.invite()
        self.assertEqual(self.client.post(USERS, {'username': 'NEW-USER', 'role': 'campaign_user'}).status_code, 400)
        self.assertEqual(self.client.post(USERS, {'username': 'untrusted', 'role': 'superuser'}).status_code, 400)
