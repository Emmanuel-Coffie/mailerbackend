import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from django.core.cache import cache
from django.test import TestCase, override_settings
from mailing.drafting import DraftError, audience_summary, clean_draft, draft_campaign_content, generate_draft
from mailing.models import Contact
from mailing.tests.test_backend import BackendFixture

BRIEF = 'Offer our weekly waste collection for offices. Book a call at https://greenhaul.example/book'
JOB_ID = '0f0e9a43-5d2c-4c1e-9b7a-3f9a1c2b4d5e'


def claude_response(payload, stop_reason='end_turn'):
    return SimpleNamespace(
        model='claude-opus-5-5', stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=900, output_tokens=400),
        content=[SimpleNamespace(type='thinking', thinking=''), SimpleNamespace(type='text', text=json.dumps(payload))])


@override_settings(ANTHROPIC_API_KEY='fake-for-tests', CLAUDE_DRAFT_MODEL='claude-opus-5-5', CLAUDE_DRAFT_EFFORT='medium',
                   CLAUDE_DRAFT_RATE='3/hour')
class DraftingTests(BackendFixture, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.contact.position = 'Facilities Manager'
        self.contact.last_name = 'Lovelace'
        self.contact.save()
        other = Contact.objects.create(email='two@example.com', first_name='Grace', company='Original', position='Office Manager')
        self.list.contacts.add(other)

    def draft(self, payload, stop_reason='end_turn'):
        client = MagicMock()
        client.beta.messages.create.return_value = claude_response(payload, stop_reason)
        with patch('mailing.drafting.anthropic.Anthropic', return_value=client):
            result = generate_draft([self.list.pk], BRIEF, 'friendly', '')
        return result, client.beta.messages.create.call_args.kwargs

    def test_audience_summary_is_group_level_only(self):
        summary = audience_summary([self.list.pk])
        self.assertEqual(summary['active_contacts'], 2)
        self.assertEqual(summary['top_companies'], [{'name': 'Original', 'contacts': 2}])
        text = json.dumps(summary)
        for private in ('one@example.com', 'two@example.com', 'Ada', 'Grace', 'Lovelace'):
            self.assertNotIn(private, text)
        with self.assertRaises(DraftError):
            audience_summary([self.list.pk, 999999])

    def test_generate_draft_sends_summary_and_cleans_result(self):
        result, request = self.draft({'subject': 'Cleaner offices for {{company}} {{secret}}', 'blocks': [
            {'kind': 'heading', 'text': 'Less waste, less hassle', 'secondary': 'ignored', 'url': 'https://evil.example'},
            {'kind': 'text', 'text': 'Hi {{first_name}},\n\nWe collect weekly. {{email}}', 'secondary': '', 'url': ''},
            {'kind': 'button', 'text': 'Book a call', 'secondary': '', 'url': 'https://greenhaul.example/book'},
            {'kind': 'button', 'text': 'Invented link', 'secondary': '', 'url': 'https://made-up.example'},
            {'kind': 'footer', 'text': 'Not allowed', 'secondary': '', 'url': ''},
        ]})
        self.assertEqual(request['model'], 'claude-opus-5-5')
        self.assertEqual(request['output_config']['effort'], 'medium')
        self.assertEqual(request['output_config']['format']['type'], 'json_schema')
        self.assertEqual(request['fallbacks'], 'default')
        prompt = request['messages'][0]['content']
        self.assertIn('Facilities Manager', prompt)
        self.assertIn(BRIEF, prompt)
        self.assertNotIn('one@example.com', prompt)
        self.assertNotIn('Lovelace', prompt)
        self.assertEqual(result['subject'], 'Cleaner offices for {{company}}')
        self.assertEqual([b['kind'] for b in result['blocks']], ['heading', 'text', 'button', 'button'])
        self.assertEqual(result['blocks'][0], {'kind': 'heading', 'text': 'Less waste, less hassle', 'secondary': '', 'url': ''})
        self.assertEqual(result['blocks'][1]['text'], 'Hi {{first_name}},\n\nWe collect weekly.')
        self.assertEqual(result['blocks'][2]['url'], 'https://greenhaul.example/book')
        self.assertEqual(result['blocks'][3]['url'], '')

    def test_refusal_truncation_and_empty_drafts_raise_readable_errors(self):
        for payload, stop_reason in (({'subject': 'x', 'blocks': []}, 'refusal'),
                                     ({'subject': 'x', 'blocks': []}, 'max_tokens'),
                                     ({'subject': '', 'blocks': []}, 'end_turn')):
            with self.assertRaises(DraftError):
                self.draft(payload, stop_reason)

    def test_clean_draft_caps_block_count(self):
        many = {'subject': 'Hello', 'blocks': [{'kind': 'text', 'text': f'Paragraph {n}', 'secondary': '', 'url': ''} for n in range(30)]}
        self.assertEqual(len(clean_draft(many, BRIEF)['blocks']), 12)

    def test_task_returns_owner_and_error(self):
        with override_settings(ANTHROPIC_API_KEY=''):
            result = draft_campaign_content.run(self.staff.pk, [self.list.pk], BRIEF, 'friendly', '')
        self.assertEqual(result, {'owner': self.staff.pk, 'error': 'Drafting with Claude is not configured.'})

    def test_start_draft_validates_queues_and_throttles(self):
        url = '/api/email/campaigns/draft/'
        self.assertEqual(self.client.post(url, {'contact_lists': [], 'brief': 'short'}, format='json').status_code, 400)
        with patch('mailing.views.draft_campaign_content.delay', return_value=SimpleNamespace(id=JOB_ID)) as delay:
            response = self.client.post(url, {'contact_lists': [self.list.pk, self.list.pk], 'brief': BRIEF, 'tone': 'friendly'}, format='json')
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.data, {'id': JOB_ID, 'status': 'pending'})
            delay.assert_called_once_with(self.staff.pk, [self.list.pk], BRIEF, 'friendly', '')
            self.assertEqual(self.client.post(url, {'contact_lists': [self.list.pk], 'brief': BRIEF}, format='json').status_code, 202)
            self.assertEqual(self.client.post(url, {'contact_lists': [self.list.pk], 'brief': BRIEF}, format='json').status_code, 429)
        with override_settings(ANTHROPIC_API_KEY=''):
            cache.clear()
            self.assertEqual(self.client.post(url, {'contact_lists': [self.list.pk], 'brief': BRIEF}, format='json').status_code, 503)

    def test_draft_result_is_only_visible_to_its_owner(self):
        url = f'/api/email/campaigns/draft/{JOB_ID}/'
        draft = {'subject': 'Hello', 'blocks': [{'kind': 'text', 'text': 'Hi', 'secondary': '', 'url': ''}]}
        job = SimpleNamespace(ready=lambda: True, successful=lambda: True, result={'owner': self.staff.pk, 'draft': draft})
        with patch('mailing.views.AsyncResult', return_value=job):
            self.assertEqual(self.client.get(url).data, {'status': 'done', 'draft': draft})
            job.result = {'owner': self.staff.pk + 1, 'draft': draft}
            self.assertEqual(self.client.get(url).status_code, 404)
            job.result = {'owner': self.staff.pk, 'error': 'Claude is busy right now. Try again in a minute.'}
            self.assertEqual(self.client.get(url).data['status'], 'failed')
        pending = SimpleNamespace(ready=lambda: False)
        with patch('mailing.views.AsyncResult', return_value=pending):
            self.assertEqual(self.client.get(url).data, {'status': 'pending'})
