from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.purchase.models import PurchaseOrder, PurchaseOrderItem, Vendor
from apps.purchase.po_approval_rules import (
    po_requires_approval,
    user_can_act_on_purchase_order,
    user_can_confirm_purchase_order,
    user_can_submit_purchase_order,
)
from apps.settings_app.models import ApprovalConfiguration


User = get_user_model()


class PurchaseOrderApprovalRulesTests(TestCase):
    def setUp(self):
        self.vendor = Vendor.objects.create(name='Supplier Co')
        self.approver = User.objects.create_user('po-approver', 'poa@example.com', 'pass')
        self.clerk = User.objects.create_user('po-clerk', 'poc@example.com', 'pass')
        self.clerk.is_superuser = True
        self.clerk.save()
        self.po = PurchaseOrder.objects.create(
            vendor=self.vendor,
            order_date=date(2026, 12, 9),
            status='draft',
            total_amount=Decimal('250.00'),
        )
        PurchaseOrderItem.objects.create(
            purchase_order=self.po,
            description='Pipe',
            quantity=Decimal('1'),
            unit_price=Decimal('250.00'),
            total=Decimal('250.00'),
        )

    def test_no_config_still_requires_submit(self):
        self.assertTrue(po_requires_approval(self.po))
        self.assertTrue(user_can_submit_purchase_order(self.clerk, self.po))
        self.assertFalse(user_can_confirm_purchase_order(self.clerk, self.po))

    def test_config_blocks_confirm_until_approved(self):
        ApprovalConfiguration.objects.create(
            module='purchase_order',
            approval_type='single',
            default_approver=self.approver,
        )
        self.assertTrue(po_requires_approval(self.po))
        self.assertTrue(user_can_submit_purchase_order(self.clerk, self.po))
        self.assertFalse(user_can_confirm_purchase_order(self.clerk, self.po))

        self.po.approval_status = 'pending'
        self.po.save(update_fields=['approval_status'])
        self.assertTrue(user_can_act_on_purchase_order(self.approver, self.po))
        self.assertFalse(user_can_act_on_purchase_order(self.clerk, self.po))

        self.po.approval_status = 'approved'
        self.po.save(update_fields=['approval_status'])
        self.assertTrue(user_can_confirm_purchase_order(self.clerk, self.po))


class PurchaseOrderPdfGateTests(TestCase):
    """PO PDF is available only when approval_status is 'approved'."""

    def setUp(self):
        from django.urls import reverse
        self.reverse = reverse
        self.user = User.objects.create_superuser('po-admin', 'poadmin@example.com', 'pass')
        self.client.force_login(self.user)
        self.po = PurchaseOrder.objects.create(
            vendor=Vendor.objects.create(name='Gate Vendor'),
            order_date=date(2026, 12, 9),
            status='draft',
            total_amount=Decimal('100.00'),
        )
        PurchaseOrderItem.objects.create(
            purchase_order=self.po, description='Pipe', quantity=Decimal('1'),
            unit_price=Decimal('100.00'), total=Decimal('100.00'),
        )

    def _set(self, status, approval_status):
        PurchaseOrder.objects.filter(pk=self.po.pk).update(status=status, approval_status=approval_status)
        self.po.refresh_from_db()

    def test_rule(self):
        from apps.purchase.po_approval_rules import po_pdf_available
        for status, appr, expected in [
            ('draft', 'none', False), ('draft', 'pending', False), ('draft', 'rejected', False),
            ('received', 'none', False), ('confirmed', 'none', False), ('sent', 'none', False),
            ('draft', 'approved', True), ('received', 'approved', True),
            ('cancelled', 'approved', False),
        ]:
            self._set(status, appr)
            self.assertEqual(po_pdf_available(self.po), expected, (status, appr))

    def test_unapproved_pdf_url_redirects_and_button_disabled(self):
        self._set('received', 'none')
        r = self.client.get(self.reverse('purchase:po_pdf', args=[self.po.pk]))
        self.assertRedirects(r, self.reverse('purchase:po_detail', args=[self.po.pk]), fetch_redirect_response=False)
        r = self.client.get(self.reverse('purchase:po_pdf', args=[self.po.pk]) + '?format=pdf')
        self.assertEqual(r.status_code, 302)
        detail = self.client.get(self.reverse('purchase:po_detail', args=[self.po.pk])).content.decode()
        self.assertNotIn(self.reverse('purchase:po_pdf', args=[self.po.pk]), detail)
        self.assertIn('must be approved before its PDF', detail)

    def test_approved_pdf_available(self):
        self._set('draft', 'approved')
        r = self.client.get(self.reverse('purchase:po_pdf', args=[self.po.pk]))
        self.assertEqual(r.status_code, 200)
        detail = self.client.get(self.reverse('purchase:po_detail', args=[self.po.pk])).content.decode()
        self.assertIn(self.reverse('purchase:po_pdf', args=[self.po.pk]), detail)
