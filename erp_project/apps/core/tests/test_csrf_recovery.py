"""Stale CSRF tokens and repeat login should not land on Django's Forbidden page."""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse


class CsrfRecoveryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('csrf-admin', 'csrf@example.com', 'pass')
        self.client = Client(enforce_csrf_checks=True)

    def _login(self):
        login_page = self.client.get(reverse('login'))
        token = login_page.cookies['csrftoken'].value
        response = self.client.post(reverse('login'), {
            'username': 'csrf-admin',
            'password': 'pass',
            'csrfmiddlewaretoken': token,
        })
        self.assertEqual(response.status_code, 302)
        return self.client.cookies['csrftoken'].value

    def test_authenticated_login_does_not_rotate_session(self):
        token = self._login()
        session_before = self.client.cookies['sessionid'].value
        response = self.client.get(reverse('login'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.cookies['sessionid'].value, session_before)

        response = self.client.post(reverse('login'), {
            'username': 'csrf-admin',
            'password': 'pass',
            'csrfmiddlewaretoken': token,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.cookies['sessionid'].value, session_before)

        create = self.client.get(reverse('sales:invoice_create'))
        self.assertEqual(create.status_code, 200)

    def test_stale_invoice_post_redirects_back_to_form(self):
        self._login()
        create = self.client.get(reverse('sales:invoice_create'))
        self.assertEqual(create.status_code, 200)
        response = self.client.post(
            reverse('sales:invoice_create'),
            {'csrfmiddlewaretoken': 'stale-token'},
            HTTP_REFERER='http://testserver/sales/invoices/create/',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'http://testserver/sales/invoices/create/')
        follow = self.client.get(response.url)
        self.assertContains(follow, 'This page was out of date after a login or session change.')
        self.assertNotContains(follow, 'CSRF verification failed')

    def test_ajax_csrf_failure_returns_json(self):
        self._login()
        response = self.client.post(
            reverse('sales:invoice_create'),
            {'csrfmiddlewaretoken': 'stale-token'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['ok'], False)
        self.assertIn('out of date', response.json()['error'])
