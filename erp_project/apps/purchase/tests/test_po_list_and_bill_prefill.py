import re
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.purchase.models import PurchaseOrder, PurchaseOrderItem, Vendor


def _selected(html, name):
    m = re.search(r'<select[^>]*name="%s".*?</select>' % name, html, re.S)
    return re.findall(r'<option value="([^"]*)"[^>]*selected', m.group(0)) if m else None


class PurchaseOrderListPaginationTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser('a', 'a@example.com', 'x'))
        v = Vendor.objects.create(name='Pager Vendor')
        for _ in range(30):
            PurchaseOrder.objects.create(vendor=v, order_date=date(2026, 12, 1), status='draft')

    def test_pager_shown_and_page_two_reachable(self):
        r = self.client.get(reverse('purchase:po_list'))
        self.assertEqual(len(r.context['purchase_orders']), 25)
        self.assertContains(r, 'Showing 1–25 of 30 purchase orders')
        self.assertContains(r, '?page=2')
        r2 = self.client.get(reverse('purchase:po_list'), {'page': 2})
        self.assertEqual(len(r2.context['purchase_orders']), 5)

    def test_filters_kept_in_page_links(self):
        r = self.client.get(reverse('purchase:po_list'), {'status': 'draft'})
        self.assertContains(r, '?page=2&amp;status=draft')


class BillFromPurchaseOrderPrefillTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.finance.models import Account, AccountMapping, AccountType
        for code, name, typ, module, tx in [
            ('2100', 'Accounts Payable', AccountType.LIABILITY, 'purchase', 'vendor_bill_payable'),
            ('5000', 'Expense', AccountType.EXPENSE, 'purchase', 'vendor_bill_expense'),
            ('1310', 'Input VAT', AccountType.ASSET, 'purchase', 'vendor_bill_vat'),
        ]:
            acc = Account.objects.create(code=code, name=name, account_type=typ)
            AccountMapping.objects.create(module=module, transaction_type=tx, account=acc)

    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser('a', 'a@example.com', 'x'))
        Vendor.objects.create(name='Other Vendor')
        self.vendor = Vendor.objects.create(name='PO Vendor')
        self.po = PurchaseOrder.objects.create(vendor=self.vendor, order_date=date(2026, 12, 1), status='confirmed')
        PurchaseOrderItem.objects.create(purchase_order=self.po, description='Pipe', quantity=Decimal('2'),
                                         unit_price=Decimal('5'), total=Decimal('10'))

    def test_vendor_and_po_preselected(self):
        html = self.client.get(reverse('purchase:bill_create'), {'po': self.po.pk, 'from_received': '1'}).content.decode()
        self.assertEqual(_selected(html, 'vendor'), [str(self.vendor.pk)])
        self.assertEqual(_selected(html, 'purchase_order'), [str(self.po.pk)])

    def test_bad_po_param_ignored(self):
        r = self.client.get(reverse('purchase:bill_create'), {'po': 'abc'})
        self.assertEqual(r.status_code, 200)
        r = self.client.get(reverse('purchase:bill_create'), {'po': '999999'})
        self.assertEqual(r.status_code, 200)
        self.assertIn(_selected(r.content.decode(), 'vendor'), ([], ['']))

    def test_edit_keeps_po_option(self):
        from apps.purchase.models import VendorBill
        bill = VendorBill.objects.create(vendor=self.vendor, purchase_order=self.po,
                                         bill_date=date(2026, 12, 2), due_date=date(2026, 12, 2), status='draft')
        html = self.client.get(reverse('purchase:bill_edit', args=[bill.pk])).content.decode()
        self.assertEqual(_selected(html, 'purchase_order'), [str(self.po.pk)])
        self.assertIn('data-vendor-id="%s"' % self.vendor.pk, html)

    def test_po_items_payload_has_names(self):
        data = self.client.get(f'/purchase/orders/{self.po.pk}/items/').json()
        self.assertEqual(data['vendor_name'], 'PO Vendor')
