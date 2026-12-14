from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from field.models import FieldProfile


class ErrorResponseTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user('ama', password='Pass-word-123')
        FieldProfile.objects.create(user=user, status=FieldProfile.Status.ACTIVE)
        self.client_ = APIClient(raise_request_exception=False)
        self.client_.force_authenticate(user)

    def test_unexpected_fault_returns_json_with_reference_and_no_internals(self):
        with patch('field.views.me_payload', side_effect=RuntimeError('db password=secret')), \
                patch('bulkmailer.errors.logger') as logger:
            response = self.client_.get('/api/field/me/')
        self.assertEqual(response.status_code, 500)
        body = response.json()
        self.assertIn('try again', body['detail'])
        self.assertEqual(len(body['reference']), 10)
        self.assertNotIn('secret', response.content.decode())
        logger.exception.assert_called_once()

    def test_unknown_api_path_returns_json_404(self):
        response = self.client_.get('/api/no-such-thing/')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'detail': 'Not found.'})
