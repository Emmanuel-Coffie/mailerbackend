from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mailing.models import Campaign, Contact, ContactList, WorkspaceSender
from mailing.services import build_payload, schedule_campaign


class WorkspaceSenderTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        users = get_user_model().objects
        self.owner = users.create_user('sender')
        self.other = users.create_user('other')
        self.client.force_authenticate(self.owner)
        self.url = '/api/email/settings/sender/'
        self.workspace = str(self.owner.pk)

    def test_settings_are_workspace_scoped(self):
        values = {'from_name': 'Ama Asare', 'signature': 'Ama Asare\nClient services'}
        self.assertEqual(self.client.put(self.url, values).data, values)
        self.assertEqual(self.client.get(self.url).data, values)
        self.assertEqual(self.client.put(self.url, {**values, 'from_name': 'Injected\nHeader'}).status_code, 400)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.url).data, {'from_name': '', 'signature': ''})
        self.assertEqual(self.client.get(self.url, {'workspace': self.workspace}).status_code, 403)

    def test_schedule_snapshots_the_sender_and_escaped_signature(self):
        WorkspaceSender.objects.create(workspace=self.workspace, from_name='Ama Asare', signature='Ama & Co\n<Services>')
        campaign = Campaign.objects.create(workspace=self.workspace, name='Update', subject='Hello', text_content='Message')
        contact_list = ContactList.objects.create(name='Customers')
        contact_list.contacts.add(Contact.objects.create(email='recipient@example.com'))
        campaign.contact_lists.add(contact_list)
        schedule_campaign(campaign.pk, timezone.now() + timedelta(days=1))
        WorkspaceSender.objects.filter(workspace=self.workspace).update(from_name='New name', signature='New signature')
        campaign.refresh_from_db()
        payload = build_payload(campaign, 'recipient@example.com', {}, 'https://example.com/unsubscribe')
        self.assertTrue(payload['from'].startswith('Ama Asare'))
        self.assertIn('Ama &amp; Co<br>&lt;Services&gt;', payload['html'])
        self.assertIn('Ama & Co\n<Services>', payload['text'])
        self.assertNotIn('New signature', payload['text'])
        self.assertIn('List-Unsubscribe', payload['headers'])

    @patch('mailing.services.EmailService.send_test_email')
    def test_draft_test_uses_override_and_can_omit_signature(self, send):
        WorkspaceSender.objects.create(workspace=self.workspace, from_name='Default name', signature='Default signature')
        campaign = Campaign.objects.create(workspace=self.workspace, name='Message', subject='Hello',
                                           text_content='Content', from_name='Campaign name', include_signature=False)
        send.return_value = {'id': 'test'}
        response = self.client.post(f'/api/email/campaigns/{campaign.pk}/test/', {'email': 'test@example.com'})
        self.assertEqual(response.status_code, 200)
        rendered = send.call_args.args[0]
        self.assertEqual(rendered.from_name, 'Campaign name')
        self.assertEqual(rendered.sender_signature, '')
