from datetime import timedelta
from io import BytesIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from openpyxl import load_workbook
from pywebpush import WebPushException

from field import push, tasks
from field.models import AuditEvent, PushSubscription, TeamJoinRequest, TeamMembership, Visit
from field.tests.test_field import API, FieldTestCase


def new_key():
    out = Mock(written='')
    out.write = lambda text: setattr(out, 'written', out.written + text)
    call_command('generate_push_key', stdout=out)
    return out.written.strip()


KEY = new_key()
P256DH = 'B' + 'A' * 86
AUTH = 'A' * 22


class ExportTests(FieldTestCase):
    def export(self, user, kind='xlsx', **params):
        return self.as_user(user).get(f'{API}export/{kind}/', params)

    def book(self, user, **params):
        response = self.export(user, **params)
        self.assertEqual(response.status_code, 200)
        return load_workbook(BytesIO(response.content))

    def test_who_can_download_what(self):
        self.assertEqual(self.export(self.ama, scope='me').status_code, 200)
        self.assertEqual(self.export(self.ama, scope='all').status_code, 403)
        north = f'team:{self.north.pk}'
        self.assertEqual(self.export(self.ama, scope=north).status_code, 403)
        TeamMembership.objects.filter(user=self.ama, team=self.north).update(is_lead=True)
        self.assertEqual(self.export(self.ama, scope=north).status_code, 200)
        self.assertEqual(self.export(self.ama, scope=f'team:{self.south.pk}').status_code, 404)
        TeamMembership.objects.filter(user=self.ama, team=self.north).update(left_at=timezone.now())
        self.assertEqual(self.export(self.ama, scope=north).status_code, 404)
        self.assertEqual(self.export(self.manager, scope='all').status_code, 200)
        self.as_user(None)
        self.assertEqual(self.client.get(f'{API}export/pdf/').status_code, 401)
        self.assertEqual(self.as_user(self.manager).get(f'{API}export/csv/').status_code, 404)

    def test_workbook_has_everyones_visits_and_each_download_is_audited(self):
        self.log_visit(self.ama, met_name='Mr. Adjei', deal_value='1200.50', outcome='deal_won')
        self.log_visit(self.esi)
        voided = self.log_visit(self.kofi, notes='Wrong place')
        Visit.objects.filter(pk=voided['id']).update(voided_at=timezone.now(), voided_by=self.kofi)
        book = self.book(self.manager, scope='all')
        self.assertEqual(book.sheetnames, ['Summary', 'Visits', 'People', 'Teams', 'Places', 'Follow-ups'])
        rows = list(book['Visits'].iter_rows(min_row=2, values_only=True))
        self.assertEqual({row[5] for row in rows}, {'Ama', 'Esi'})
        self.assertEqual(sorted(filter(None, (row[15] for row in rows))), [1200.5])
        event = AuditEvent.objects.get(action='report.exported')
        self.assertEqual((event.actor, event.changes['report'], event.changes['visits']),
                         (self.manager, [None, 'Everyone'], [None, 2]))

    def test_typed_text_never_becomes_a_formula(self):
        self.log_visit(self.ama, notes='=HYPERLINK("http://bad.example","x")', next_step='+1+1', met_name='Bell\x07')
        cells = [cell for row in self.book(self.ama, scope='me')['Visits'].iter_rows(min_row=2) for cell in row]
        self.assertFalse([cell for cell in cells if cell.data_type == 'f'])
        self.assertIn('=HYPERLINK("http://bad.example","x")', [cell.value for cell in cells])

    def test_pdf_copes_with_markup_long_notes_other_letters_and_empty_periods(self):
        self.log_visit(self.ama, notes='<b>Unclosed & odd ' + 'word ' * 700, met_name='Ɛsi Kɔjo 😀', next_step='</para>',
                       follow_up_on=(timezone.localdate() + timedelta(days=3)).isoformat())
        for days in (6, 60, 300):
            response = self.export(self.manager, 'pdf', scope='all', **{
                'from': (timezone.localdate() - timedelta(days=days)).isoformat()})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content.startswith(b'%PDF'))
        past = {'from': '2020-01-01', 'to': '2020-01-31'}
        for kind in ('pdf', 'xlsx'):
            self.assertEqual(self.export(self.manager, kind, scope='all', **past).status_code, 200)


@override_settings(WEB_PUSH_PRIVATE_KEY=KEY, WEB_PUSH_CONTACT='mailto:test@example.com')
class PushTests(FieldTestCase):
    def setUp(self):
        super().setUp()
        self.queued = []
        patcher = patch('field.tasks.send_push.delay', side_effect=lambda ids, message: self.queued.append((ids, message)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def subscribe(self, user, endpoint='https://fcm.googleapis.com/fcm/send/abc'):
        return self.as_user(user).post(API + 'push/subscribe/', {
            'endpoint': endpoint, 'keys': {'p256dh': P256DH, 'auth': AUTH}}, format='json')

    def titles(self, user):
        return [message['title'] for ids, message in self.queued if user.pk in ids]

    def test_subscribing_moves_a_shared_phone_and_turning_off_is_your_own(self):
        self.assertEqual(len(self.as_user(self.ama).get(API + 'push/').data['public_key']), 87)
        self.assertEqual(self.subscribe(self.ama).status_code, 204)
        self.assertEqual(self.subscribe(self.kofi).status_code, 204)
        self.assertEqual(PushSubscription.objects.get().user, self.kofi)
        body = {'endpoint': 'https://fcm.googleapis.com/fcm/send/abc'}
        self.as_user(self.ama).post(API + 'push/unsubscribe/', body, format='json')
        self.assertTrue(PushSubscription.objects.exists())
        self.as_user(self.kofi).post(API + 'push/unsubscribe/', body, format='json')
        self.assertFalse(PushSubscription.objects.exists())

    def test_only_real_push_services_are_accepted(self):
        for bad in ('http://fcm.googleapis.com/x', 'https://127.0.0.1/x', 'https://fcm.googleapis.com.evil.com/x',
                    'https://user@fcm.googleapis.com/x', 'https://fcm.googleapis.com:8080/x',
                    'https://evilnotify.windows.com/x'):
            self.assertEqual(self.subscribe(self.ama, bad).status_code, 400, bad)
        for good in ('https://web.push.apple.com/x', 'https://updates.push.services.mozilla.com/x',
                     'https://db5p.notify.windows.com/x'):
            self.assertEqual(self.subscribe(self.ama, good).status_code, 204, good)

    @override_settings(WEB_PUSH_PRIVATE_KEY='')
    def test_everything_still_works_when_push_is_not_set_up(self):
        self.assertEqual(self.as_user(self.ama).get(API + 'push/').data, {'public_key': ''})
        self.assertEqual(self.subscribe(self.ama).status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            self.log_visit(self.ama, outcome='deal_won')
        self.assertEqual(self.queued, [])

    def test_the_right_people_are_told(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.log_visit(self.ama, mode='team', team=self.north.pk, participants=[self.kofi.pk], outcome='deal_won',
                           deal_value='5000')
            self.as_user(self.ama).post(API + 'join-requests/', {'team': self.south.pk}, format='json')
        self.assertEqual(self.titles(self.ama), [])
        self.assertEqual(self.titles(self.kofi), ['You’re on a visit to Accra Academy'])
        self.assertEqual(self.titles(self.manager), ['Deal won: Accra Academy', 'Ama wants to join South'])
        self.assertEqual(self.titles(self.esi), [])
        with self.captureOnCommitCallbacks(execute=True):
            join = TeamJoinRequest.objects.get()
            self.as_user(self.manager).post(f'{API}join-requests/{join.pk}/approve/')
        self.assertEqual(self.titles(self.ama), ['You’re in South'])

    def test_a_queue_outage_never_loses_the_report(self):
        with patch('field.tasks.send_push.delay', side_effect=OSError('down')), self.assertLogs('field', 'ERROR'):
            with self.captureOnCommitCallbacks(execute=True):
                self.log_visit(self.ama, outcome='deal_won')
        self.assertEqual(Visit.objects.count(), 1)

    def test_delivery_skips_suspended_people_and_forgets_dead_devices(self):
        self.subscribe(self.ama, 'https://fcm.googleapis.com/a')
        self.subscribe(self.kofi, 'https://fcm.googleapis.com/b')
        self.subscribe(self.esi, 'https://fcm.googleapis.com/c')
        self.esi.field_profile.status = 'suspended'
        self.esi.field_profile.save()
        gone = WebPushException('gone', response=Mock(status_code=410))

        def send(subscription, *args, **kwargs):
            if subscription['endpoint'].endswith('/a'):
                raise gone
        with patch('field.push.webpush', side_effect=send) as sender:
            self.assertEqual(push.deliver([self.ama.pk, self.kofi.pk, self.esi.pk], {'title': 'Hi'}), 1)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(set(PushSubscription.objects.values_list('user', flat=True)), {self.kofi.pk, self.esi.pk})

    def test_morning_reminder_goes_out_once_a_day(self):
        self.subscribe(self.ama)
        self.log_visit(self.ama, follow_up_on=timezone.localdate().isoformat())
        self.queued.clear()
        tasks.remind_follow_ups()
        tasks.remind_follow_ups()
        self.assertEqual(self.titles(self.ama), ['1 follow-up today'])
        self.assertEqual(self.queued[0][1]['body'], 'Accra Academy')
