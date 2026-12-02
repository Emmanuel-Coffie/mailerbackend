
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from mailing.models import Campaign, CampaignRecipient, Contact, ContactList, EmailTemplate
from mailing.services import unsubscribe_recipient
from mailing.tasks import send_campaign


class WorkspaceTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.alice = users.create_user('alice')
        self.bob = users.create_user('bob')
        self.admin = users.create_user('admin', is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.alice)

    def url(self, resource, suffix=''):
        return f'/api/email/{resource}/{suffix}'

    def test_isolation_and_admin_switch(self):
        owner = str(self.bob.pk)
        contact = Contact.objects.create(workspace=owner, email='same@example.com')
        contact_list = ContactList.objects.create(workspace=owner, name='Bob list')
        template = EmailTemplate.objects.create(workspace=owner, name='Bob template')
        campaign = Campaign.objects.create(workspace=owner, name='Bob campaign')
        for resource, record in [('contacts', contact), ('lists', contact_list),
                                 ('templates', template), ('campaigns', campaign)]:
            self.assertEqual(self.client.get(self.url(resource)).data['count'], 0)
            self.assertEqual(self.client.delete(self.url(resource, f'{record.pk}/')).status_code, 404)

        self.assertEqual(self.client.get(self.url('dashboard')).data['total_campaigns'], 0)
        self.assertEqual(self.client.get(self.url('contacts'), {'workspace': owner}).status_code, 403)
        self.assertEqual(self.client.get(self.url('workspaces')).data['users'], [])
        self.assertEqual(self.client.post(self.url('contacts'), {'email': contact.email}).status_code, 201)
        self.assertEqual(self.client.post(self.url('lists'), {'name': 'Invalid', 'contacts': [contact.pk]}, format='json').status_code, 400)
        self.assertEqual(self.client.post(self.url('campaigns'), {
            'name': 'Invalid', 'contact_lists': [contact_list.pk], 'template': template.pk,
        }, format='json').status_code, 400)
        own_list = self.client.post(self.url('lists'), {'name': 'Alice list'}).data['id']
        self.assertEqual(self.client.post(self.url('lists', f'{own_list}/add-contacts/'),
                                         {'contact_ids': [contact.pk]}, format='json').status_code, 400)
        upload = SimpleUploadedFile('contacts.csv', b'email\nsame@example.com\n')
        self.assertEqual(self.client.post(self.url('contacts', 'import/'), {
            'file': upload, 'contact_list_id': contact_list.pk,
        }).status_code, 400)

        self.client.force_authenticate(self.admin)
        self.assertEqual(len(self.client.get(self.url('workspaces')).data['users']), 2)
        self.assertEqual(self.client.get(self.url('campaigns'), {'workspace': owner}).data['count'], 1)
        self.assertEqual(self.client.get(self.url('campaigns'), {'workspace': 'mine'}).data['count'], 0)
        self.assertEqual(self.client.get(self.url('dashboard'), {'workspace': owner}).data['total_campaigns'], 1)

    def test_remove_campaign_and_contact_preserves_unsubscribe_and_import_warning(self):
        owner = str(self.alice.pk)
        contact = Contact.objects.create(workspace=owner, email='contact@example.com')
        contact_list = ContactList.objects.create(workspace=owner, name='Customers')
        contact_list.contacts.add(contact)
        campaign = Campaign.objects.create(workspace=owner, name='Campaign', status='queued')
        campaign.contact_lists.add(contact_list)
        recipient = CampaignRecipient.objects.create(campaign=campaign, contact=contact, email=contact.email)
        unsubscribe_recipient(recipient.unsubscribe_token)

        self.assertEqual(self.client.delete(self.url('campaigns', f'{campaign.pk}/')).status_code, 204)
        self.assertEqual(self.client.get(self.url('campaigns', f'{campaign.pk}/')).status_code, 404)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'cancelled')
        with patch('mailing.tasks.deliver_recipient') as deliver:
            send_campaign(campaign.pk)
            deliver.assert_not_called()

        self.assertEqual(self.client.delete(self.url('contacts', f'{contact.pk}/')).status_code, 204)
        self.assertEqual(self.client.get(self.url('contacts', f'{contact.pk}/')).status_code, 404)
        self.assertFalse(contact_list.contacts.exists())
        self.assertTrue(CampaignRecipient.objects.filter(pk=recipient.pk).exists())

        added = self.client.post(self.url('contacts'), {'email': contact.email.upper()})
        self.assertEqual(added.status_code, 201)
        self.assertNotEqual(added.data['id'], contact.pk)
        self.assertTrue(added.data['blacklisted'])
        self.assertEqual(self.client.get(self.url('contacts')).data['results'][0]['blacklisted'], True)
        for preview in ('true', 'false'):
            upload = SimpleUploadedFile('contacts.csv', b'email\ncontact@example.com\n')
            imported = self.client.post(self.url('contacts', 'import/'), {'file': upload, 'preview': preview})
            self.assertEqual(imported.data['blacklisted'], 1)
        self.assertEqual(self.client.delete(self.url('lists', f'{contact_list.pk}/')).status_code, 204)
        self.assertTrue(Contact.objects.filter(pk=added.data['id'], active_record=True).exists())
        self.assertEqual(self.client.post(self.url('unsubscribe', f'{recipient.unsubscribe_token}/')).status_code, 200)

    def test_workspace_suppression_cannot_blacklist_another_users_contact(self):
        alice = self.client.post(self.url('contacts'), {'email': 'shared@example.com', 'status': 'suppressed'})
        self.assertTrue(alice.data['blacklisted'])
        self.client.force_authenticate(self.bob)
        bob = self.client.post(self.url('contacts'), {'email': 'shared@example.com'})
        self.assertFalse(bob.data['blacklisted'])
