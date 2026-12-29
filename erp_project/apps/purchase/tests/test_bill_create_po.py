"""
Create a PO from a vendor bill that has no PO, receive the items,
and keep the original bill linked so a second bill is not created.
"""
from calendar import monthrange
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from apps.finance.models import (
    Account,
    AccountMapping,
    AccountType,
    AccountingPeriod,
    FiscalYear,
    TaxCode,
)
from apps.inventory.models import Item, Stock, Warehouse
from apps.purchase.bill_po import (
    bill_can_create_po,
    create_po_from_vendor_bill,
    match_inventory_for_description,
    sync_linked_bills_after_receipt,
)
from apps.purchase.models import Vendor, VendorBill, VendorBillItem
from apps.purchase.po_billing import po_has_billable_items
from apps.purchase.receiving import process_goods_receipt


class BillCreatePoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(
            username='bill_po_user', email='billpo@example.com', password='x'
        )
        today = date.today()
        cls.fy = FiscalYear.objects.create(
            name=f'FY {today.year}',
            start_date=date(today.year, 1, 1),
            end_date=date(today.year, 12, 31),
        )
        AccountingPeriod.objects.create(
            fiscal_year=cls.fy,
            name=f'{today:%B %Y}',
            start_date=date(today.year, today.month, 1),
            end_date=date(today.year, today.month, monthrange(today.year, today.month)[1]),
        )
        cls.expense = Account.objects.create(code='5000', name='Expense', account_type=AccountType.EXPENSE)
        cls.vat_rec = Account.objects.create(code='1310', name='Input VAT Recoverable', account_type=AccountType.ASSET)
        cls.ap = Account.objects.create(code='2100', name='Accounts Payable', account_type=AccountType.LIABILITY)
        cls.inventory = Account.objects.create(code='1300', name='Inventory Asset', account_type=AccountType.ASSET)
        cls.cogs = Account.objects.create(code='5010', name='COGS', account_type=AccountType.EXPENSE)
        cls.grn = Account.objects.create(code='2010', name='GRN Clearing', account_type=AccountType.LIABILITY)
        AccountMapping.objects.create(module='purchase', transaction_type='vendor_bill_payable', account=cls.ap)
        AccountMapping.objects.create(module='purchase', transaction_type='vendor_bill_expense', account=cls.expense)
        AccountMapping.objects.create(module='purchase', transaction_type='vendor_bill_vat', account=cls.vat_rec)
        AccountMapping.objects.create(module='inventory', transaction_type='inventory_asset', account=cls.inventory)
        AccountMapping.objects.create(module='inventory', transaction_type='inventory_cogs', account=cls.cogs)
        AccountMapping.objects.create(module='inventory', transaction_type='inventory_grn_clearing', account=cls.grn)
        cls.vat5 = TaxCode.objects.create(code='VAT5', name='Standard 5%', rate=Decimal('5.00'), is_default=True)
        cls.vendor = Vendor.objects.create(name='Acme Supplies')
        cls.item = Item.objects.create(
            name='Paint brush 2"',
            status='active',
            purchase_price=Decimal('4.50'),
        )
        cls.warehouse = Warehouse.objects.create(name='Main Warehouse', status='active')

    def _draft_bill(self):
        bill = VendorBill.objects.create(
            vendor=self.vendor,
            bill_date=date.today(),
            due_date=date.today(),
            status='draft',
        )
        VendorBillItem.objects.create(
            bill=bill,
            description=f'{self.item.item_code} - {self.item.name}',
            quantity=Decimal('2.00'),
            unit_price=Decimal('4.50'),
            tax_code=self.vat5,
        )
        bill.calculate_totals()
        return bill

    def test_match_inventory_from_bill_description(self):
        matched = match_inventory_for_description(f'{self.item.item_code} - {self.item.name}')
        self.assertEqual(matched.pk, self.item.pk)

    def test_create_po_links_existing_bill_and_receive_does_not_need_new_bill(self):
        bill = self._draft_bill()
        self.assertTrue(bill_can_create_po(bill))
        line = bill.items.get()

        po = create_po_from_vendor_bill(bill, {line.pk: self.item.pk}, user=self.user)
        bill.refresh_from_db()
        line.refresh_from_db()

        self.assertEqual(bill.purchase_order_id, po.pk)
        self.assertEqual(line.purchase_order_item.purchase_order_id, po.pk)
        self.assertFalse(bill_can_create_po(bill))
        self.assertEqual(VendorBill.objects.filter(purchase_order=po, is_active=True).count(), 1)

        po.status = 'confirmed'
        po.save(update_fields=['status'])
        po_line = po.items.get()
        process_goods_receipt(
            po.pk,
            self.warehouse.pk,
            date.today(),
            'Received from bill',
            [{
                'purchase_order_item_id': po_line.pk,
                'qty_raw': '2',
                'unit_price_raw': '4.50',
            }],
            self.user,
        )
        po.refresh_from_db()
        sync_linked_bills_after_receipt(po, user=self.user)
        bill.refresh_from_db()

        self.assertEqual(po.status, 'received')
        self.assertTrue(bill.goods_received)
        self.assertFalse(po_has_billable_items(po))
        self.assertEqual(VendorBill.objects.filter(is_active=True).count(), 1)
        stock = Stock.objects.get(item=self.item, warehouse=self.warehouse)
        self.assertEqual(stock.quantity, Decimal('2.00'))

    def test_bill_detail_shows_create_po_action(self):
        bill = self._draft_bill()
        self.client.force_login(self.user)
        response = self.client.get(reverse('purchase:bill_detail', args=[bill.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Create PO')
        self.assertContains(response, reverse('purchase:bill_create_po', args=[bill.pk]))

    def test_create_po_view_links_bill(self):
        bill = self._draft_bill()
        line = bill.items.get()
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('purchase:bill_create_po', args=[bill.pk]),
            {f'inventory_item_{line.pk}': str(self.item.pk)},
        )
        bill.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(bill.purchase_order_id)
        po_page = self.client.get(reverse('purchase:po_detail', args=[bill.purchase_order_id]))
        self.assertContains(po_page, bill.bill_number)
        self.assertNotContains(po_page, 'Bill received items')
