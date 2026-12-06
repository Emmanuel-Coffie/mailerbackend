import json
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from svix.webhooks import Webhook
from mailing.models import CampaignReply, EmailEvent
from mailing.replies import MAX_FORWARDS_PER_RECIPIENT, is_auto_reply, process_reply
from mailing.services import recipient_id_for_reply_address, reply_address
from mailing.tasks import send_campaign
from mailing.tests.test_backend import WEBHOOK_SECRET, BackendFixture

DOMAIN = 'replies.example.com'

@override_settings(RESEND_REPLY_DOMAIN=DOMAIN, RESEND_API_KEY='fake-for-tests', RESEND_WEBHOOK_SECRET=WEBHOOK_SECRET, DEBUG=False)
class ReplyTrackingTests(BackendFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.campaign.reply_to = 'sales@greenhaul.example'
        self.campaign.from_email = 'news@greenhaul.example'
        self.campaign.from_name = 'GreenHaul'
        self.campaign.save()

    def received(self, to, event_id='inbound-event-1', email_id='inbound-1'):
        payload = json.dumps({'type': 'email.received', 'created_at': timezone.now().isoformat(),
                              'data': {'email_id': email_id, 'from': 'Ada <one@example.com>', 'to': [to],
                                       'subject': 'Re: Hello Ada'}})
        now = timezone.now()
        signature = Webhook(WEBHOOK_SECRET).sign(event_id, now, payload)
        with patch('mailing.webhooks.process_reply.delay') as delay, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/email/webhooks/resend/', data=payload, content_type='application/json',
                HTTP_SVIX_ID=event_id, HTTP_SVIX_TIMESTAMP=str(int(now.timestamp())), HTTP_SVIX_SIGNATURE=signature)
        self.assertEqual(response.status_code, 200)
        return EmailEvent.objects.get(provider_event_id=event_id), delay

    def run_reply(self, event, headers=None, subject='Re: Hello Ada', sender='Ada <one@example.com>'):
        message = {'from': sender, 'subject': subject, 'text': 'Yes, send the proposal.',
                   'html': None, 'headers': headers or {}}
        with patch('resend.Emails.Receiving.get', return_value=message) as get, \
             patch('resend.Emails.send', return_value={'id': 'forward-1'}) as send:
            process_reply.run(event.pk)
        return get, send

    def test_reply_address_round_trip_and_tampering(self):
        recipient = self.queued()
        address = reply_address(recipient)
        self.assertTrue(address.endswith('@' + DOMAIN))
        self.assertEqual(recipient_id_for_reply_address(f'Someone <{address.upper()}>'), recipient.pk)
        forged = address.replace(f'reply+{recipient.pk}-', f'reply+{recipient.pk + 1}-')
        self.assertIsNone(recipient_id_for_reply_address(forged))
        self.assertIsNone(recipient_id_for_reply_address(address.replace(DOMAIN, 'other.example.com')))
        with override_settings(RESEND_REPLY_DOMAIN=''):
            self.assertIsNone(reply_address(recipient))
            self.assertIsNone(recipient_id_for_reply_address(address))

    @patch('resend.Emails.send', return_value={'id': 'message-1'})
    def test_campaign_email_uses_personal_reply_address(self, send):
        recipient = self.queued()
        send_campaign.run(self.campaign.pk)
        self.assertEqual(send.call_args.args[0]['reply_to'], reply_address(recipient))
        test_payload_reply_to = 'sales@greenhaul.example'
        with override_settings(RESEND_REPLY_DOMAIN=''):
            self.assertEqual(self.client.post(self.endpoint('test'), {'email': 'one@example.com'}).status_code, 200)
        self.assertEqual(send.call_args.args[0]['reply_to'], test_payload_reply_to)

    def test_reply_is_recorded_counted_and_forwarded_once(self):
        recipient = self.queued()
        event, delay = self.received(reply_address(recipient))
        delay.assert_called_once_with(event.pk)
        get, send = self.run_reply(event)
        get.assert_called_once_with('inbound-1')
        recipient.refresh_from_db()
        self.campaign.refresh_from_db()
        reply = CampaignReply.objects.get()
        self.assertIsNotNone(recipient.replied_at)
        self.assertEqual(self.campaign.replied_count, 1)
        self.assertEqual((reply.from_email, reply.text_content, reply.auto_reply), ('one@example.com', 'Yes, send the proposal.', False))
        self.assertIsNotNone(reply.forwarded_at)
        forwarded = send.call_args.args[0]
        self.assertEqual(forwarded['to'], ['sales@greenhaul.example'])
        self.assertEqual(forwarded['reply_to'], 'one@example.com')
        self.assertIn('Yes, send the proposal.', forwarded['text'])
        # A redelivered webhook neither duplicates the reply nor forwards it again.
        _, delay = self.received(reply_address(recipient))
        delay.assert_not_called()
        get, send = self.run_reply(event)
        send.assert_not_called()
        self.assertEqual(CampaignReply.objects.count(), 1)

    def test_reply_from_other_address_is_flagged_without_reply_to(self):
        recipient = self.queued()
        event, _ = self.received(reply_address(recipient))
        _, send = self.run_reply(event, sender='Boss <ceo@attacker.example>')
        forwarded = send.call_args.args[0]
        self.assertNotIn('reply_to', forwarded)
        self.assertTrue(forwarded['text'].startswith('Caution: this message was sent from ceo@attacker.example'))
        self.assertEqual(CampaignReply.objects.get().from_email, 'ceo@attacker.example')

    def test_forwards_from_other_senders_are_capped_but_recipient_replies_still_forward(self):
        recipient = self.queued()
        for n in range(MAX_FORWARDS_PER_RECIPIENT + 1):
            event, _ = self.received(reply_address(recipient), event_id=f'inbound-event-{n}', email_id=f'inbound-{n}')
            _, send = self.run_reply(event, sender='Spammer <spam@attacker.example>')
        send.assert_not_called()
        self.assertEqual(CampaignReply.objects.count(), MAX_FORWARDS_PER_RECIPIENT + 1)
        self.assertEqual(CampaignReply.objects.filter(forwarded_at__isnull=False).count(), MAX_FORWARDS_PER_RECIPIENT)
        # The real recipient's reply is still forwarded once the cap is used up.
        event, _ = self.received(reply_address(recipient), event_id='inbound-event-real', email_id='inbound-real')
        _, send = self.run_reply(event)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0]['reply_to'], 'one@example.com')

    @patch('mailing.replies.MAX_FORWARDS_FROM_RECIPIENT', 2)
    def test_forwards_from_recipient_address_are_capped_too(self):
        recipient = self.queued()
        sends = []
        for n in range(3):
            event, _ = self.received(reply_address(recipient), event_id=f'own-event-{n}', email_id=f'own-{n}')
            _, send = self.run_reply(event)
            sends.append(send.called)
        self.assertEqual(sends, [True, True, False])
        self.assertEqual(CampaignReply.objects.count(), 3)

    def test_auto_reply_is_stored_but_not_counted_or_forwarded(self):
        recipient = self.queued()
        event, _ = self.received(reply_address(recipient))
        _, send = self.run_reply(event, headers={'Auto-Submitted': 'auto-replied'})
        send.assert_not_called()
        recipient.refresh_from_db()
        self.assertIsNone(recipient.replied_at)
        self.assertTrue(CampaignReply.objects.get().auto_reply)
        self.assertEqual(self.client.get(self.endpoint('replies')).data['count'], 0)
        self.assertEqual(self.client.get(self.endpoint('replies'), {'include_auto': 'true'}).data['count'], 1)

    def test_unknown_address_is_ignored_without_fetching(self):
        self.queued()
        event, _ = self.received('reply+1-00000000000000000000@' + DOMAIN)
        get, send = self.run_reply(event)
        get.assert_not_called()
        send.assert_not_called()
        event.refresh_from_db()
        self.assertIsNotNone(event.processed_at)
        self.assertFalse(CampaignReply.objects.exists())

    def test_replied_filter_and_replies_endpoint(self):
        recipient = self.queued()
        event, _ = self.received(reply_address(recipient))
        self.run_reply(event)
        rows = self.client.get(self.endpoint('recipients'), {'engagement': 'replied'}).data['results']
        self.assertEqual([row['email'] for row in rows], ['one@example.com'])
        replies = self.client.get(self.endpoint('replies')).data['results']
        self.assertEqual(replies[0]['recipient_email'], 'one@example.com')
        self.assertEqual(replies[0]['text_content'], 'Yes, send the proposal.')
        self.assertEqual(self.client.get(self.endpoint('analytics')).data['replied'], 1)

    def test_auto_reply_detection(self):
        self.assertTrue(is_auto_reply({'X-Autoreply': 'yes'}, 'Re: hi'))
        self.assertTrue(is_auto_reply({'Precedence': 'auto_reply'}, 'Re: hi'))
        self.assertTrue(is_auto_reply({}, 'Out of Office: back Monday'))
        self.assertTrue(is_auto_reply({}, 'Automatic reply: Hello'))
        self.assertFalse(is_auto_reply({'Auto-Submitted': 'no'}, 'Re: Hello Ada'))
