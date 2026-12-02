
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from mailing.models import Campaign, CampaignRecipient, Contact, ContactList, EmailTemplate, Suppression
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

    def test_shared_audience_and_private_campaigns(self):
        contact = Contact.objects.create(email='same@example.com')
        contact_list = ContactList.objects.create(name='Team list')
        contact_list.contacts.add(contact)
        owner = str(self.bob.pk)
        template = EmailTemplate.objects.create(workspace=owner, name='Bob template')
        campaign = Campaign.objects.create(workspace=owner, name='Bob campaign')
        campaign.contact_lists.add(contact_list)
        for resource, record in [('templates', template), ('campaigns', campaign)]:
            self.assertEqual(self.client.get(self.url(resource)).data['count'], 0)
            self.assertEqual(self.client.delete(self.url(resource, f'{record.pk}/')).status_code, 404)
        for resource, record in [('contacts', contact), ('lists', contact_list)]:
            self.assertEqual(self.client.get(self.url(resource)).data['count'], 1)
            self.assertEqual(self.client.delete(self.url(resource, f'{record.pk}/')).status_code, 403)

        self.assertEqual(self.client.get(self.url('dashboard')).data['total_campaigns'], 0)
        self.assertEqual(self.client.get(self.url('campaigns'), {'workspace': owner}).status_code, 403)
        access = self.client.get(self.url('workspaces')).data
        self.assertEqual(access['users'], [])
        self.assertFalse(access['can_manage_audience'])
        self.assertEqual(self.client.post(self.url('campaigns'), {
            'name': 'Invalid', 'contact_lists': [contact_list.pk], 'template': template.pk,
        }, format='json').status_code, 400)
        own = self.client.post(self.url('campaigns'), {
            'name': 'Private draft', 'contact_lists': [contact_list.pk],
        }, format='json')
        self.assertEqual(own.status_code, 201)
        impact = self.url('lists', f'{contact_list.pk}/delete-impact/')
        self.assertEqual(self.client.get(impact).status_code, 403)

        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(impact).data, {'draft_count': 2})
        self.assertEqual(len(self.client.get(self.url('workspaces')).data['users']), 2)
        self.assertEqual(self.client.get(self.url('campaigns'), {'workspace': owner}).data['count'], 1)
        self.assertEqual(self.client.get(self.url('campaigns'), {'workspace': 'mine'}).data['count'], 0)
        self.assertEqual(self.client.get(self.url('dashboard'), {'workspace': owner}).data['total_campaigns'], 1)

    def test_published_template_is_read_only_for_other_users_and_copied_into_drafts(self):
        published = self.client.post(self.url('templates'), {
            'name': 'Welcome', 'subject': 'Old subject', 'text_content': 'Old message', 'shared': True,
        }, format='json')
        template_url = self.url('templates', f"{published.data['id']}/")
        self.client.force_authenticate(self.bob)
        self.assertFalse(self.client.get(template_url).data['can_edit'])
        self.assertEqual(self.client.patch(template_url, {'subject': 'Unauthorized'}).status_code, 403)
        draft = self.client.post(self.url('campaigns'), {
            'name': 'Bob campaign', 'template': published.data['id'],
        })
        self.assertEqual(draft.status_code, 201)
        self.assertEqual(draft.data['text_content'], 'Old message')
        self.client.force_authenticate(self.alice)
        self.assertEqual(self.client.patch(template_url, {
            'subject': 'New subject', 'text_content': 'New message', 'shared': False,
        }, format='json').status_code, 200)
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(template_url).status_code, 404)
        draft_url = self.url('campaigns', f"{draft.data['id']}/")
        result = self.client.patch(draft_url, {'name': 'Renamed', 'template': published.data['id']})
        self.assertEqual(result.data['subject'], 'Old subject')
        self.assertEqual(result.data['text_content'], 'Old message')

    def test_campaign_exclusions_do_not_change_shared_membership(self):
        contact = Contact.objects.create(email='excluded@example.com')
        contact_list = ContactList.objects.create(name='Team list')
        contact_list.contacts.add(contact)
        created = self.client.post(self.url('campaigns'), {
            'name': 'Campaign', 'contact_lists': [contact_list.pk],
            'excluded_emails': ['EXCLUDED@example.com', 'excluded@example.com'],
        }, format='json')
        self.assertEqual(created.data['excluded_emails'], ['excluded@example.com'])
        result = self.client.post(self.url('campaigns', f"{created.data['id']}/prepare/"))
        self.assertEqual(result.data['manually_excluded'], 1)
        self.assertEqual(result.data['eligible'], 0)
        self.assertTrue(contact_list.contacts.filter(pk=contact.pk).exists())

    def test_remove_campaign_and_contact_preserves_unsubscribe_and_import_warning(self):
        owner = str(self.alice.pk)
        contact = Contact.objects.create(email='contact@example.com')
        contact_list = ContactList.objects.create(name='Customers')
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

        self.client.force_authenticate(self.admin)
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

    def test_designated_manager_can_edit_shared_audience_without_admin_access(self):
        from django.contrib.auth.models import Permission

        self.alice.user_permissions.add(Permission.objects.get(codename='manage_shared_audience'))
        alice = self.client.post(self.url('contacts'), {'email': 'shared@example.com', 'status': 'suppressed'})
        self.assertEqual(alice.status_code, 201)
        self.assertTrue(alice.data['blacklisted'])
        access = self.client.get(self.url('workspaces')).data
        self.assertTrue(access['can_manage_audience'])
        self.assertFalse(access['can_switch'])
        self.client.force_authenticate(self.bob)
        contact = self.client.get(self.url('contacts', f"{alice.data['id']}/"))
        self.assertTrue(contact.data['blacklisted'])


class SharedLibraryMigrationTests(TestCase):
    def test_preserves_historical_recipients_and_merges_membership_and_suppressions(self):
        legacy = Contact.objects.create(email='duplicate@example.com')
        duplicate = Contact.objects.create(workspace='42', email=legacy.email, status='unsubscribed')
        personal = Contact.objects.create(workspace='42', email='unique@example.com')
        Suppression.objects.create(email='removed@example.com', workspace='42', reason='manual')
        shared_list = ContactList.objects.create(name='Legacy')
        personal_list = ContactList.objects.create(workspace='42', name='Personal')
        shared_list.contacts.add(legacy)
        personal_list.contacts.add(duplicate, personal)
        legacy_template = EmailTemplate.objects.create(name='Legacy template', subject='Snapshot')
        personal_template = EmailTemplate.objects.create(workspace='42', name='Personal template')
        draft = Campaign.objects.create(name='Legacy draft', template=legacy_template)
        queued = Campaign.objects.create(workspace='42', name='Private queued campaign', status='queued')
        queued.contact_lists.add(personal_list)
        snapshot = CampaignRecipient.objects.create(campaign=queued, contact=duplicate, email=duplicate.email)

        apps = MigrationLoader(connection).project_state([('mailing', '0004_shared_library')]).apps
        migration = import_module('mailing.migrations.0005_merge_shared_audience')
        migration.merge_library(apps, SimpleNamespace(connection=connection))

        self.assertEqual(set(personal_list.contacts.values_list('pk', flat=True)), {legacy.pk, personal.pk})
        self.assertEqual(ContactList.objects.get(pk=personal_list.pk).workspace, '')
        legacy.refresh_from_db()
        duplicate.refresh_from_db()
        self.assertEqual(legacy.status, 'unsubscribed')
        self.assertIsNone(duplicate.active_record)
        self.assertEqual(duplicate.merged_into_id, legacy.pk)
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.contact_id, duplicate.pk)
        self.assertEqual(Campaign.objects.get(pk=queued.pk).workspace, '42')
        self.assertTrue(Suppression.objects.filter(email='removed@example.com', workspace='').exists())
        self.assertTrue(EmailTemplate.objects.get(pk=legacy_template.pk).shared)
        self.assertFalse(EmailTemplate.objects.get(pk=personal_template.pk).shared)
        draft.refresh_from_db()
        self.assertTrue(draft.template_copied)
        self.assertEqual(draft.subject, 'Snapshot')
