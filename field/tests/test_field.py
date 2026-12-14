from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from field.models import AuditEvent, FieldProfile, Organization, Team, TeamJoinRequest, TeamMembership, Visit


User = get_user_model()
PASSWORD = 'safe-phrase-482-Tulip!'
API = '/api/field/'


def field_user(username, role='staff', status='active', **extra):
    user = User.objects.create_user(username, email=f'{username}@example.com', password=PASSWORD,
                                    is_active=status == 'active', **extra)
    FieldProfile.objects.create(user=user, full_name=username.title(), phone='0241234567', role=role, status=status)
    return user


class FieldTestCase(TestCase):
    def setUp(self):
        self.addCleanup(cache.clear)
        self.client = APIClient()
        self.manager = field_user('manager', role='manager')
        self.ama = field_user('ama')
        self.kofi = field_user('kofi')
        self.esi = field_user('esi')
        self.north = Team.objects.create(name='North')
        self.south = Team.objects.create(name='South')
        for user in (self.ama, self.kofi):
            TeamMembership.objects.create(team=self.north, user=user)
        TeamMembership.objects.create(team=self.south, user=self.esi)
        self.org = Organization.objects.create(name='Accra Academy', region='Greater Accra', town='Accra', created_by=self.ama)

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def visit_payload(self, **overrides):
        payload = {'organization': self.org.pk, 'visited_at': timezone.now().isoformat(), 'mode': 'solo',
                   'purpose': 'first_visit', 'outcome': 'interested', 'notes': 'Met the bursar.'}
        payload.update(overrides)
        return payload

    def log_visit(self, user, **overrides):
        response = self.as_user(user).post(API + 'visits/', self.visit_payload(**overrides), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data


class AccountTests(FieldTestCase):
    def login(self, path, username):
        return APIClient().post(path, {'username': username, 'password': PASSWORD}, format='json')

    def test_signup_waits_for_approval_and_never_reaches_the_mailer(self):
        response = APIClient().post(API + 'auth/signup/', {
            'full_name': 'Yaw Mensah', 'username': 'yaw', 'email': 'yaw@example.com', 'phone': '024 555 0101',
            'password': PASSWORD}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        yaw = User.objects.get(username='yaw')
        self.assertFalse(yaw.is_active)
        self.assertEqual(yaw.field_profile.status, 'pending')
        self.assertTrue(AuditEvent.objects.filter(action='account.signup', actor=yaw).exists())

        pending = self.login(API + 'auth/token/', 'yaw')
        self.assertEqual(pending.status_code, 403)
        self.assertIn('waiting', pending.data['detail'])

        approve = self.as_user(self.manager).patch(f'{API}people/{yaw.pk}/', {'status': 'active'}, format='json')
        self.assertEqual(approve.status_code, 200, approve.data)
        tokens = self.login(API + 'auth/token/', 'yaw')
        self.assertEqual(tokens.status_code, 200, tokens.data)
        self.assertEqual(self.login('/api/auth/token/', 'yaw').status_code, 401)

        mailer = APIClient()
        mailer.credentials(HTTP_AUTHORIZATION='Bearer ' + tokens.data['access'])
        self.assertEqual(mailer.get('/api/email/dashboard/').status_code, 401)
        field = APIClient()
        field.credentials(HTTP_AUTHORIZATION='Bearer ' + tokens.data['access'])
        self.assertEqual(field.get(API + 'me/').data['name'], 'Yaw Mensah')

    def test_only_mailer_admins_grant_mailer_access(self):
        refused = self.as_user(self.manager).patch(f'{API}people/{self.ama.pk}/', {'mailer_access': True}, format='json')
        self.assertEqual(refused.status_code, 403)

        admin = User.objects.create_user('operator', password=PASSWORD, is_staff=True)
        team_list = self.as_user(admin).get('/api/email/team/users/')
        self.assertNotIn('ama', [row['username'] for row in team_list.data])
        granted = self.as_user(admin).patch(f'{API}people/{self.ama.pk}/', {'mailer_access': True}, format='json')
        self.assertEqual(granted.status_code, 200, granted.data)
        self.assertEqual(self.login('/api/auth/token/', 'ama').status_code, 200)
        team_list = self.as_user(admin).get('/api/email/team/users/')
        self.assertIn('ama', [row['username'] for row in team_list.data])
        event = AuditEvent.objects.get(action='person.updated', target_id=str(self.ama.pk))
        self.assertEqual(event.changes, {'mailer_access': [False, True]})

    def test_mailer_users_stay_out_of_field_but_admins_are_managers(self):
        mailer_user = User.objects.create_user('campaigner', password=PASSWORD)
        self.assertEqual(self.login(API + 'auth/token/', 'campaigner').status_code, 400)
        self.assertEqual(self.as_user(mailer_user).get(API + 'me/').status_code, 403)
        self.assertEqual(self.login('/api/auth/token/', 'campaigner').status_code, 200)

        admin = User.objects.create_user('operator', password=PASSWORD, is_staff=True)
        self.assertEqual(self.login(API + 'auth/token/', 'operator').status_code, 200)
        self.assertTrue(self.as_user(admin).get(API + 'me/').data['is_manager'])

    def test_failed_and_suspended_logins_are_audited(self):
        self.assertEqual(APIClient().post(API + 'auth/token/', {'username': 'ama', 'password': 'wrong'}).status_code, 400)
        self.assertTrue(AuditEvent.objects.filter(action='login.failed', actor_label='ama', actor__isnull=True).exists())
        self.as_user(self.manager).patch(f'{API}people/{self.ama.pk}/', {'status': 'suspended', 'reason': 'Left'}, format='json')
        refused = self.login(API + 'auth/token/', 'ama')
        self.assertEqual(refused.status_code, 403)
        self.assertTrue(AuditEvent.objects.filter(action='login.refused', actor=self.ama).exists())

    def test_repeated_failures_lock_the_username_for_a_while(self):
        for _ in range(5):
            APIClient().post(API + 'auth/token/', {'username': 'ama', 'password': 'wrong'})
        cache.clear()  # Only the per-address request throttle lives in the cache.
        locked = self.login(API + 'auth/token/', 'ama')
        self.assertEqual(locked.status_code, 429)
        elsewhere = APIClient().post(API + 'auth/token/', {'username': 'ama', 'password': PASSWORD},
                                     format='json', HTTP_X_FORWARDED_FOR='41.66.0.9')
        self.assertEqual(elsewhere.status_code, 200)  # Strangers cannot lock someone out everywhere.
        with patch('field.views.LOCKOUT_WINDOW', timedelta(seconds=0)):
            self.assertEqual(self.login(API + 'auth/token/', 'ama').status_code, 200)

    def test_guessing_from_many_addresses_still_locks_the_username(self):
        for n in range(25):
            cache.clear()
            APIClient().post(API + 'auth/token/', {'username': 'ama', 'password': 'wrong'},
                             format='json', HTTP_X_FORWARDED_FOR=f'41.66.1.{n}')
        cache.clear()
        fresh = APIClient().post(API + 'auth/token/', {'username': 'ama', 'password': PASSWORD},
                                 format='json', HTTP_X_FORWARDED_FOR='41.66.2.1')
        self.assertEqual(fresh.status_code, 429)

    def test_ipv6_addresses_in_one_block_share_a_lockout(self):
        from field.views import lockout_network
        self.assertEqual(lockout_network('2001:db8:1:2::a'), lockout_network('2001:db8:1:2:ffff::1'))
        self.assertNotEqual(lockout_network('2001:db8:1:2::a'), lockout_network('2001:db8:1:3::a'))
        self.assertEqual(lockout_network('41.66.0.9'), '41.66.0.9')
        self.assertEqual(lockout_network(None), 'unknown')

    def test_only_mailer_admins_change_status_of_mailer_users(self):
        FieldProfile.objects.filter(user=self.ama).update(mailer_access=True)
        refused = self.as_user(self.manager).patch(f'{API}people/{self.ama.pk}/', {'status': 'suspended'}, format='json')
        self.assertEqual(refused.status_code, 403)
        self.assertTrue(User.objects.get(pk=self.ama.pk).is_active)
        role = self.as_user(self.manager).patch(f'{API}people/{self.ama.pk}/', {'role': 'manager'}, format='json')
        self.assertEqual(role.status_code, 200)

    def test_staff_cannot_manage_people_or_change_themselves(self):
        self.assertEqual(self.as_user(self.ama).get(API + 'people/').status_code, 403)
        own = self.as_user(self.manager).patch(f'{API}people/{self.manager.pk}/', {'role': 'staff'}, format='json')
        self.assertEqual(own.status_code, 403)


class VisitTests(FieldTestCase):
    def test_team_visit_credits_everyone_who_went(self):
        visit = self.log_visit(self.ama, mode='team', team=self.north.pk, participants=[self.kofi.pk])
        self.assertEqual({p['id'] for p in visit['participants']}, {self.ama.pk, self.kofi.pk})
        self.assertEqual(visit['team']['name'], 'North')
        kofi_stats = self.as_user(self.kofi).get(API + 'performance/', {'scope': 'me'}).data
        self.assertEqual(kofi_stats['totals']['visits'], 1)

    def test_team_visit_rules(self):
        client = self.as_user(self.ama)
        outsider = client.post(API + 'visits/', self.visit_payload(mode='team', team=self.north.pk, participants=[self.esi.pk]), format='json')
        self.assertEqual(outsider.status_code, 400)
        alone = client.post(API + 'visits/', self.visit_payload(mode='team', team=self.north.pk), format='json')
        self.assertIn('at least two', str(alone.data['participants']))
        not_member = client.post(API + 'visits/', self.visit_payload(mode='team', team=self.south.pk, participants=[self.esi.pk]), format='json')
        self.assertIn('not a member', str(not_member.data['team']))
        future = client.post(API + 'visits/', self.visit_payload(visited_at=(timezone.now() + timedelta(days=1)).isoformat()), format='json')
        self.assertIn('future', str(future.data['visited_at']))

    def test_people_see_their_own_and_their_teams_visits(self):
        self.log_visit(self.kofi)
        self.log_visit(self.esi)
        ama_sees = self.as_user(self.ama).get(API + 'visits/').data['results']
        self.assertEqual([v['author']['name'] for v in ama_sees], ['Kofi'])
        self.assertEqual(self.as_user(self.manager).get(API + 'visits/').data['count'], 2)
        esi_visit = Visit.objects.get(author=self.esi)
        self.assertEqual(self.as_user(self.ama).get(f'{API}visits/{esi_visit.pk}/').status_code, 404)

    def test_author_edits_for_a_day_then_managers_need_a_reason(self):
        visit = self.log_visit(self.ama)
        edited = self.as_user(self.ama).put(f"{API}visits/{visit['id']}/", self.visit_payload(outcome='proposal_requested'), format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        Visit.objects.filter(pk=visit['id']).update(created_at=timezone.now() - timedelta(hours=25))
        late = self.as_user(self.ama).put(f"{API}visits/{visit['id']}/", self.visit_payload(outcome='deal_won'), format='json')
        self.assertEqual(late.status_code, 403)
        no_reason = self.as_user(self.manager).put(f"{API}visits/{visit['id']}/", self.visit_payload(outcome='deal_won'), format='json')
        self.assertEqual(no_reason.status_code, 400)
        fixed = self.as_user(self.manager).put(f"{API}visits/{visit['id']}/",
                                               self.visit_payload(outcome='deal_won', reason='Client confirmed by phone'), format='json')
        self.assertEqual(fixed.status_code, 200, fixed.data)

        history = self.as_user(self.ama).get(f"{API}visits/{visit['id']}/").data['history']
        self.assertEqual([h['action'] for h in history], ['visit.created', 'visit.updated', 'visit.updated'])
        self.assertEqual(history[-1]['changes']['outcome'], ['proposal_requested', 'deal_won'])
        self.assertEqual(history[-1]['reason'], 'Client confirmed by phone')
        self.assertEqual(history[-1]['actor'], 'Manager')

    def test_void_needs_a_reason_and_hides_the_visit_from_numbers(self):
        visit = self.log_visit(self.ama)
        self.assertEqual(self.as_user(self.ama).post(f"{API}visits/{visit['id']}/void/", {'reason': ''}).status_code, 400)
        voided = self.as_user(self.ama).post(f"{API}visits/{visit['id']}/void/", {'reason': 'Logged twice by mistake'})
        self.assertTrue(voided.data['is_void'])
        self.assertEqual(self.as_user(self.ama).get(API + 'visits/').data['count'], 0)
        self.assertEqual(self.as_user(self.ama).get(API + 'performance/').data['totals']['visits'], 0)
        self.assertEqual(self.as_user(self.ama).put(f"{API}visits/{visit['id']}/", self.visit_payload(), format='json').status_code, 403)
        self.assertEqual(self.as_user(self.ama).delete(f"{API}visits/{visit['id']}/").status_code, 405)


class OrganizationTests(FieldTestCase):
    def test_duplicates_are_refused_and_only_creator_or_manager_edits(self):
        duplicate = self.as_user(self.kofi).post(API + 'organizations/', {
            'name': ' accra academy ', 'region': 'Greater Accra', 'town': 'ACCRA'}, format='json')
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn('already listed', str(duplicate.data['name']))
        self.assertEqual(self.as_user(self.kofi).patch(f'{API}organizations/{self.org.pk}/', {'sector': 'Education'}, format='json').status_code, 403)
        changed = self.as_user(self.ama).patch(f'{API}organizations/{self.org.pk}/', {'sector': 'Education'}, format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertEqual(AuditEvent.objects.get(action='organization.updated').changes, {'sector': ['', 'Education']})

    def test_list_shows_visit_counts(self):
        self.log_visit(self.ama)
        row = self.as_user(self.kofi).get(API + 'organizations/', {'search': 'academy'}).data['results'][0]
        self.assertEqual(row['visit_count'], 1)


class PerformanceTests(FieldTestCase):
    def test_team_numbers_follow_membership_at_visit_time(self):
        self.log_visit(self.ama, outcome='deal_won', deal_value='1500.00')
        self.log_visit(self.ama, mode='team', team=self.north.pk, participants=[self.kofi.pk], outcome='proposal_requested')
        TeamMembership.objects.filter(team=self.north, user=self.ama).update(left_at=timezone.now())
        self.log_visit(self.ama)  # After Ama left North: no longer credited to North.

        north = self.as_user(self.manager).get(API + 'performance/', {'scope': f'team:{self.north.pk}'}).data
        self.assertEqual(north['totals']['visits'], 2)
        self.assertEqual(north['totals']['deals_won'], 1)
        self.assertEqual(north['totals']['deal_value_won'], '1500.00')
        self.assertEqual(north['totals']['new_organizations'], 1)

        everyone = self.as_user(self.manager).get(API + 'performance/', {'scope': 'all'}).data
        self.assertEqual(everyone['totals']['visits'], 3)
        people = {row['name']: row['visits'] for row in everyone['people']}
        self.assertEqual((people['Ama'], people['Kofi'], people['Esi']), (3, 1, 0))
        self.assertEqual(len(everyone['daily']), 7)

    def test_scope_limits(self):
        self.assertEqual(self.as_user(self.ama).get(API + 'performance/', {'scope': 'all'}).status_code, 403)
        self.assertEqual(self.as_user(self.ama).get(API + 'performance/', {'scope': f'team:{self.south.pk}'}).status_code, 404)
        self.assertEqual(self.as_user(self.ama).get(API + 'performance/', {'from': '2026-01-01', 'to': '2027-06-01'}).status_code, 400)

    def test_follow_ups_close_when_anyone_visits_again(self):
        soon = (timezone.localdate() + timedelta(days=3)).isoformat()
        first = self.log_visit(self.ama, follow_up_on=soon, visited_at=(timezone.now() - timedelta(days=2)).isoformat())
        self.assertEqual([v['id'] for v in self.as_user(self.ama).get(API + 'follow-ups/').data], [first['id']])
        self.log_visit(self.esi)
        self.assertEqual(self.as_user(self.ama).get(API + 'follow-ups/').data, [])


class AuditTests(FieldTestCase):
    def test_audit_events_cannot_change_and_only_managers_read_them(self):
        self.log_visit(self.ama)
        event = AuditEvent.objects.get(action='visit.created')
        with self.assertRaises(PermissionDenied):
            event.save()
        with self.assertRaises(PermissionDenied):
            event.delete()
        with self.assertRaises(PermissionDenied):
            AuditEvent.objects.all().delete()
        with self.assertRaises(PermissionDenied):
            AuditEvent.objects.update(reason='x')
        self.assertEqual(self.as_user(self.ama).get(API + 'audit/').status_code, 403)
        log = self.as_user(self.manager).get(API + 'audit/', {'action': 'visit'}).data
        self.assertEqual(log['results'][0]['actor'], 'Ama')

    def test_forged_forwarded_entries_are_ignored(self):
        with patch('field.audit.logger'):
            self.as_user(self.ama).post(API + 'visits/', self.visit_payload(), format='json',
                                        HTTP_X_FORWARDED_FOR='6.6.6.6, 41.66.0.9')
        self.assertEqual(AuditEvent.objects.get(action='visit.created').ip, '41.66.0.9')

    def test_forwarded_ip_uses_the_address_the_proxy_saw(self):
        with patch('field.audit.logger'):
            self.as_user(self.ama).post(API + 'visits/', self.visit_payload(), format='json',
                                        HTTP_X_FORWARDED_FOR='1.1.1.1, 41.66.0.9')
        self.assertEqual(AuditEvent.objects.get(action='visit.created').ip, '41.66.0.9')


class JoinRequestTests(FieldTestCase):
    def ask(self, user, team, message=''):
        return self.as_user(user).post(API + 'join-requests/', {'team': team.pk, 'message': message}, format='json')

    def test_staff_ask_and_a_manager_approves(self):
        directory = self.as_user(self.esi).get(API + 'teams/directory/')
        self.assertEqual(directory.status_code, 200)
        north = next(t for t in directory.data if t['name'] == 'North')
        self.assertEqual(north['member_count'], 2)
        self.assertNotIn('members', north)

        asked = self.ask(self.esi, self.north, 'I cover Tamale schools too.')
        self.assertEqual(asked.status_code, 201, asked.data)
        self.assertEqual(asked.data['status'], 'pending')
        self.assertEqual(self.ask(self.esi, self.north).status_code, 400)
        self.assertEqual(self.ask(self.ama, self.north).status_code, 400)  # already a member

        self.assertEqual(self.as_user(self.ama).get(API + 'join-requests/').data, [])
        self.assertEqual(self.as_user(self.kofi).post(f"{API}join-requests/{asked.data['id']}/approve/").status_code, 403)
        waiting = self.as_user(self.manager).get(API + 'join-requests/?status=pending')
        self.assertEqual([r['person']['name'] for r in waiting.data], ['Esi'])

        approved = self.as_user(self.manager).post(f"{API}join-requests/{asked.data['id']}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['decided_by']['name'], 'Manager')
        self.assertTrue(TeamMembership.objects.filter(team=self.north, user=self.esi, left_at__isnull=True).exists())
        self.assertEqual(self.as_user(self.manager).post(f"{API}join-requests/{asked.data['id']}/approve/").status_code, 400)
        self.assertTrue(AuditEvent.objects.filter(action='team.join_requested').exists())
        self.assertTrue(AuditEvent.objects.filter(action='team.join_approved', actor=self.manager).exists())

    def test_decline_cancel_and_limits(self):
        asked = self.ask(self.esi, self.north).data
        declined = self.as_user(self.manager).post(f"{API}join-requests/{asked['id']}/decline/",
                                                   {'reason': 'North is full this quarter.'}, format='json')
        self.assertEqual(declined.data['status'], 'declined')
        self.assertEqual(self.as_user(self.esi).get(API + 'join-requests/').data[0]['reason'], 'North is full this quarter.')
        self.assertFalse(TeamMembership.objects.filter(team=self.north, user=self.esi).exists())

        again = self.ask(self.esi, self.north).data  # a declined request can be made again later
        self.assertEqual(self.as_user(self.kofi).post(f"{API}join-requests/{again['id']}/cancel/").status_code, 404)
        cancelled = self.as_user(self.esi).post(f"{API}join-requests/{again['id']}/cancel/")
        self.assertEqual(cancelled.data['status'], 'cancelled')

        self.north.is_active = False
        self.north.save()
        self.assertEqual(self.ask(self.esi, self.north).status_code, 400)
        self.assertNotIn('North', [t['name'] for t in self.as_user(self.esi).get(API + 'teams/directory/').data])

    def test_approval_checks_the_team_and_person_are_still_active(self):
        asked = self.ask(self.esi, self.north).data
        self.esi.is_active = False
        self.esi.save()
        refused = self.as_user(self.manager).post(f"{API}join-requests/{asked['id']}/approve/")
        self.assertEqual(refused.status_code, 400)
        self.assertFalse(TeamMembership.objects.filter(team=self.north, user=self.esi).exists())

    def test_teams_and_join_requests_cannot_be_deleted(self):
        asked = self.ask(self.esi, self.north).data
        self.assertIn(self.as_user(self.manager).delete(f'{API}teams/{self.north.pk}/').status_code, (403, 405))
        self.assertTrue(Team.objects.filter(pk=self.north.pk).exists())
        self.assertIn(self.as_user(self.manager).delete(f"{API}join-requests/{asked['id']}/").status_code, (404, 405))
        self.assertTrue(TeamJoinRequest.objects.filter(pk=asked['id']).exists())
