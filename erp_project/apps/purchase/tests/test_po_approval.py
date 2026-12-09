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
