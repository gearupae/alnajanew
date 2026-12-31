"""PO create/edit forms cannot change workflow status directly."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.purchase.models import PurchaseOrder, PurchaseOrderItem, Vendor


class PurchaseOrderStatusLockedTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser('po-admin', 'poadmin@example.com', 'pass'))
        self.vendor = Vendor.objects.create(name='Status Vendor')
        self.po = PurchaseOrder.objects.create(
            vendor=self.vendor,
            order_date=date(2026, 12, 31),
            status='received',
            total_amount=Decimal('87.00'),
        )
        self.item = PurchaseOrderItem.objects.create(
            purchase_order=self.po,
            description='Pipe',
            quantity=Decimal('1'),
            unit_price=Decimal('87.00'),
            total=Decimal('87.00'),
        )

    def _form_data(self, **extra):
        data = {
            'order_date': '2026-12-31',
            'vendor': self.vendor.pk,
            'status': 'draft',
            'prices_include_vat': 'no',
            'discount_type': 'none',
            'discount_value': '0',
            'round_off': '0',
            'is_active': 'true',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': self.item.pk,
            'items-0-purchase_order': self.po.pk,
            'items-0-description': 'Pipe',
            'items-0-quantity': '1',
            'items-0-unit_price': '87',
        }
        data.update(extra)
        return data

    def test_edit_page_shows_status_without_dropdown(self):
        html = self.client.get(f'/purchase/orders/{self.po.pk}/edit/').content.decode()
        self.assertNotIn('name="status"', html)
        self.assertIn('Received', html)
        self.assertIn('Status changes through approval, confirm, receive, or email.', html)

    def test_edit_post_cannot_change_status(self):
        response = self.client.post(
            f'/purchase/orders/{self.po.pk}/edit/',
            self._form_data(status='cancelled'),
        )
        self.assertEqual(response.status_code, 302)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'received')

    def test_create_post_cannot_skip_draft(self):
        response = self.client.post('/purchase/orders/create/', {
            'order_date': '2026-12-31',
            'vendor': self.vendor.pk,
            'status': 'received',
            'prices_include_vat': 'no',
            'discount_type': 'none',
            'discount_value': '0',
            'round_off': '0',
            'is_active': 'true',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-description': 'Pipe',
            'items-0-quantity': '1',
            'items-0-unit_price': '10',
        })
        self.assertEqual(response.status_code, 302)
        created = PurchaseOrder.objects.exclude(pk=self.po.pk).get()
        self.assertEqual(created.status, 'draft')
