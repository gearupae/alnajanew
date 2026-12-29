"""Posting an invoice issues its products from stock, once, and never below zero.

Run: DB_ENGINE=sqlite python3 manage.py test apps.sales.tests.test_invoice_stock -v 2
"""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from apps.crm.models import Customer
from apps.finance.models import Account, AccountMapping, AccountType as T, FiscalYear, JournalEntryLine
from apps.inventory.models import Item, Stock, StockMovement, Warehouse
from apps.projects.item_delivery import deliver_items_to_project, project_item_delivered_qty
from apps.projects.models import Project
from apps.sales.invoice_project_link import save_invoice_project_link
from apps.sales.models import Invoice, InvoiceItem


class InvoiceStockTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('stock_admin', 's@example.com', 'x')
        year = date.today().year
        FiscalYear.objects.create(name=f'FY {year}', start_date=date(year, 1, 1), end_date=date(year, 12, 31))
        accounts = {}
        for code, name, typ in [
            ('1100', 'Receivable', T.ASSET), ('1300', 'Inventory', T.ASSET), ('2025', 'GRN Clearing', T.LIABILITY),
            ('2100', 'VAT', T.LIABILITY), ('4100', 'Sales', T.INCOME), ('5010', 'Cost of goods', T.EXPENSE),
        ]:
            accounts[code] = Account.objects.create(code=code, name=name, account_type=typ)
        for module, tt, code in [
            ('sales', 'sales_invoice_receivable', '1100'), ('sales', 'sales_invoice_revenue', '4100'),
            ('sales', 'sales_invoice_vat', '2100'), ('inventory', 'inventory_asset', '1300'),
            ('inventory', 'inventory_cogs', '5010'), ('inventory', 'inventory_grn_clearing', '2025'),
        ]:
            AccountMapping.objects.create(module=module, transaction_type=tt, account=accounts[code])
        cls.acc = accounts
        cls.customer = Customer.objects.create(name='Acme', customer_type='customer')
        cls.wh = Warehouse.objects.create(name='Main', status='active')
        cls.valve = cls._item('Ball Valve', 'product')
        cls.pipe = cls._item('Pipe', 'product')
        cls.labour = cls._item('Installation', 'service')

    @staticmethod
    def _item(name, kind):
        return Item.objects.create(name=name, item_type=kind, status='active', purchase_price=D('10'),
                                   selling_price=D('20'))

    def setUp(self):
        self.client.force_login(self.user)
        Stock.objects.create(item=self.valve, warehouse=self.wh, quantity=D('5'))

    def _invoice(self, *lines, project=None):
        inv = Invoice.objects.create(customer=self.customer, invoice_date=date.today(), due_date=date.today())
        for item, qty in lines:
            InvoiceItem.objects.create(invoice=inv, inventory_item=item, description=item.name, quantity=D(qty),
                                       unit_price=D('20'))
        inv.calculate_totals()
        if project:
            save_invoice_project_link(inv, project)
        return inv

    def _post(self, inv):
        r = self.client.post(reverse('sales:invoice_post', args=[inv.pk]), follow=True)
        inv.refresh_from_db()
        return r

    def _qty(self, item=None):
        return Stock.objects.filter(item=item or self.valve).aggregate(q=Sum('quantity'))['q'] or D('0')

    def _gl(self, code):
        a = JournalEntryLine.objects.filter(account=self.acc[code]).aggregate(d=Sum('debit'), c=Sum('credit'))
        return (a['d'] or D('0')) - (a['c'] or D('0'))

    def test_posting_deducts_and_records_movement(self):
        inv = self._invoice((self.valve, '2'), (self.valve, '1.5'), (self.labour, '1'))
        self.assertContains(self._post(inv), 'Stock movements')
        self.assertEqual(inv.status, 'posted')
        self.assertEqual(self._qty(), D('1.50'))
        m = StockMovement.objects.get()
        self.assertEqual((m.movement_type, m.source, m.quantity, m.reference, m.created_by, m.stock_applied),
                         ('out', 'sales', D('3.50'), inv.invoice_number, self.user, True))
        self.assertEqual((self._gl('5010'), self._gl('1300')), (D('35'), D('-35')))

    def test_no_stock_blocks_whole_invoice_with_every_shortage(self):
        inv = self._invoice((self.valve, '6'), (self.pipe, '3'))
        self.assertContains(self.client.get(reverse('sales:invoice_detail', args=[inv.pk])), 'cannot be posted yet')
        r = self._post(inv)
        text = [str(m) for m in r.context['messages']]
        self.assertIn('Not enough stock to post this invoice. Nothing was posted.', text)
        self.assertTrue(any('Ball Valve: needs 6, in stock 5, short by 1.' in t for t in text), text)
        self.assertTrue(any('Pipe: needs 3, in stock 0, short by 3.' in t for t in text), text)
        self.assertEqual((inv.status, inv.journal_entry), ('draft', None))
        self.assertEqual(self._qty(), D('5'))
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(JournalEntryLine.objects.exists())

    def test_cannot_post_twice(self):
        inv = self._invoice((self.valve, '2'))
        stale = Invoice.objects.get(pk=inv.pk)
        self._post(inv)
        with self.assertRaises(ValidationError):
            stale.post_to_accounting(user=self.user)
        self.assertEqual(self._qty(), D('3'))

    def test_accounting_failure_leaves_stock_alone(self):
        inv = self._invoice((self.valve, '2'))
        AccountMapping.objects.filter(transaction_type='inventory_cogs').delete()
        self._post(inv)
        self.assertEqual(inv.status, 'draft')
        self.assertEqual(self._qty(), D('5'))
        self.assertFalse(StockMovement.objects.exists())

    def test_reversal_returns_stock_and_can_be_posted_again(self):
        inv = self._invoice((self.valve, '2'))
        for _ in range(2):
            self._post(inv)
            self.assertEqual((inv.status, self._qty()), ('posted', D('3')))
            self.client.post(reverse('finance:journal_reverse', args=[inv.journal_entry_id]), {'reason': 'fix'})
            inv.refresh_from_db()
            self.assertEqual((inv.status, self._qty()), ('draft', D('5')))
            self.assertEqual((self._gl('5010'), self._gl('1300'), self._gl('2025')), (D('0'), D('0'), D('0')))
        self.assertEqual(StockMovement.objects.filter(source='return').count(), 2)

    def test_project_deliveries_are_not_deducted_twice(self):
        project = Project.objects.create(name='Tower', customer=self.customer)
        deliver_items_to_project(project, self.valve, D('3'), date.today(), self.user)
        self.assertEqual(self._qty(), D('2'))
        first = self._invoice((self.valve, '2'), project=project)
        self._post(first)
        self.assertEqual((first.status, self._qty()), ('posted', D('2')))
        # 1 delivered unit is still unbilled: only 1 more leaves stock, as a project delivery.
        second = self._invoice((self.valve, '2'), project=project)
        self._post(second)
        self.assertEqual((second.status, self._qty()), ('posted', D('1')))
        self.assertEqual(project_item_delivered_qty(project, self.valve), D('4'))
        # Reversing keeps the goods on site; posting again deducts nothing more.
        self.client.post(reverse('finance:journal_reverse', args=[second.journal_entry_id]), {'reason': 'fix'})
        second.refresh_from_db()
        self._post(second)
        self.assertEqual((second.status, self._qty()), ('posted', D('1')))
        third = self._invoice((self.valve, '2'), project=project)
        self._post(third)
        self.assertEqual((third.status, self._qty()), ('draft', D('1')))

    def test_database_refuses_negative_stock(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Stock.objects.filter(item=self.valve).update(quantity=D('-1'))
