from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.crm.models import Customer
from apps.sales.invoice_approval_rules import (
    invoice_requires_approval,
    user_can_act_on_invoice,
    user_can_post_invoice,
    user_can_submit_invoice,
)
from apps.sales.models import Invoice
from apps.settings_app.models import ApprovalConfiguration


User = get_user_model()


class InvoiceApprovalRulesTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Acme', customer_type='customer')
        self.approver = User.objects.create_user('approver', 'a@example.com', 'pass')
        self.clerk = User.objects.create_user('clerk', 'c@example.com', 'pass')
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_date=date(2026, 12, 9),
            status='draft',
            total_amount=Decimal('100.00'),
        )

    def test_no_config_allows_post_without_submit(self):
        self.assertFalse(invoice_requires_approval(self.invoice))
        self.clerk.is_superuser = True
        self.clerk.save()
        self.assertTrue(user_can_post_invoice(self.clerk, self.invoice))
        self.assertFalse(user_can_submit_invoice(self.clerk, self.invoice))

    def test_config_blocks_post_until_approved(self):
        ApprovalConfiguration.objects.create(
            module='invoice',
            approval_type='single',
            default_approver=self.approver,
        )
        self.clerk.is_superuser = True
        self.clerk.save()
        self.assertTrue(invoice_requires_approval(self.invoice))
        self.assertTrue(user_can_submit_invoice(self.clerk, self.invoice))
        self.assertFalse(user_can_post_invoice(self.clerk, self.invoice))

        self.invoice.approval_status = 'pending'
        self.invoice.status = 'pending_approval'
        self.invoice.save(update_fields=['approval_status', 'status'])
        self.assertTrue(user_can_act_on_invoice(self.approver, self.invoice))
        self.assertFalse(user_can_act_on_invoice(self.clerk, self.invoice))

        self.invoice.approval_status = 'approved'
        self.invoice.status = 'approved'
        self.invoice.save(update_fields=['approval_status', 'status'])
        self.assertTrue(user_can_post_invoice(self.clerk, self.invoice))

    def test_pos_invoices_skip_approval(self):
        ApprovalConfiguration.objects.create(
            module='invoice',
            approval_type='single',
            default_approver=self.approver,
        )
        self.invoice.source = 'pos'
        self.invoice.save(update_fields=['source'])
        self.clerk.is_superuser = True
        self.clerk.save()
        self.assertFalse(invoice_requires_approval(self.invoice))
        self.assertTrue(user_can_post_invoice(self.clerk, self.invoice))
