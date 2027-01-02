"""Customer / vendor tags on manual journal lines (party sub-ledger).

Run: python manage.py test apps.finance.tests.test_journal_party
"""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.advances.vendor_soa import build_vendor_soa
from apps.crm.customer_soa import build_customer_soa
from apps.crm.models import Customer
from apps.finance.forms import JournalEntryLineForm
from apps.finance.models import (
    Account, AccountingPeriod, AccountMapping, AccountType, FiscalYear, JournalEntry,
    JournalEntryLine, OpeningBalanceEntry, OpeningBalanceLine, WriteOff,
)
from apps.finance.party_ledger import open_journal_items, subledger_reconciliation
from apps.purchase.models import Vendor

DAY = date(2026, 6, 1)


class JournalPartyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('party', 'party@example.com', 'x')
        cls.fy = FiscalYear.objects.create(name='FY 2026', start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        # Reversals post at today's date
        today = date.today()
        if today.year != 2026:
            FiscalYear.objects.create(name=f'FY {today.year}', start_date=date(today.year, 1, 1),
                                      end_date=date(today.year, 12, 31))
        cls.ar = Account.objects.create(code='1100', name='AR Trade', account_type=AccountType.ASSET)
        cls.ap = Account.objects.create(code='2010', name='AP Trade', account_type=AccountType.LIABILITY)
        cls.obe = Account.objects.create(code='3060', name='Opening Balance Equity', account_type=AccountType.EQUITY)
        cls.bank = Account.objects.create(code='1030', name='Bank', account_type=AccountType.ASSET, is_cash_account=True)
        cls.bad_debt = Account.objects.create(code='6900', name='Bad Debt Expense', account_type=AccountType.EXPENSE,
                                              account_category='bad_debts')
        cls.rent = Account.objects.create(code='6100', name='Rent', account_type=AccountType.EXPENSE)
        cls.vat = Account.objects.create(code='2100', name='Output VAT', account_type=AccountType.LIABILITY,
                                         account_category='tax_payables')
        AccountMapping.objects.create(transaction_type='sales_invoice_receivable', account=cls.ar)
        AccountMapping.objects.create(transaction_type='vendor_bill_payable', account=cls.ap)
        cls.cust = Customer.objects.create(name='Customer A')
        cls.cust_b = Customer.objects.create(name='Customer B')
        cls.vend = Vendor.objects.create(name='Vendor X')

    # helpers
    def je(self, lines, **kw):
        je = JournalEntry.objects.create(date=kw.pop('d', DAY), reference=kw.pop('ref', 'T'), description='T', **kw)
        for acct, dr, cr, *party in lines:
            p = party[0] if party else None
            JournalEntryLine.objects.create(
                journal_entry=je, account=acct, debit=D(dr), credit=D(cr),
                customer=p if isinstance(p, Customer) else None,
                vendor=p if isinstance(p, Vendor) else None,
            )
        je.calculate_totals()
        return je

    def cust_bal(self, c=None):
        return build_customer_soa(c or self.cust, self.user)['soa_summary']['outstanding']

    def vend_bal(self):
        return build_vendor_soa(self.vend)['soa_summary']['outstanding']

    def assert_ties(self):
        rec = subledger_reconciliation()
        self.assertEqual(rec['ar']['difference'], 0, rec['ar'])
        self.assertEqual(rec['ap']['difference'], 0, rec['ap'])

    # A. validation
    def test_ar_without_customer_rejected(self):
        errors = self.je([(self.ar, 1000, 0), (self.obe, 0, 1000)]).validate_for_posting(user=self.user)
        self.assertTrue(any('choose the customer' in e for e in errors), errors)

    def test_ap_without_vendor_rejected(self):
        errors = self.je([(self.rent, 800, 0), (self.ap, 0, 800)]).validate_for_posting(user=self.user)
        self.assertTrue(any('choose the vendor' in e for e in errors), errors)

    def test_party_on_other_account_rejected(self):
        errors = self.je([(self.bank, 100, 0, self.cust), (self.obe, 0, 100)]).validate_for_posting(user=self.user)
        self.assertTrue(any('only be tagged on a receivable' in e for e in errors), errors)
        errors = self.je([(self.rent, 100, 0, self.vend), (self.bank, 0, 100)]).validate_for_posting(user=self.user)
        self.assertTrue(any('only be tagged on a payable' in e for e in errors), errors)

    def test_wrong_party_type_rejected(self):
        errors = self.je([(self.ar, 100, 0, self.vend), (self.obe, 0, 100)]).validate_for_posting(user=self.user)
        self.assertTrue(any('tag a customer, not a vendor' in e for e in errors), errors)
        errors = self.je([(self.rent, 100, 0), (self.ap, 0, 100, self.cust)]).validate_for_posting(user=self.user)
        self.assertTrue(any('tag a vendor, not a customer' in e for e in errors), errors)

    def test_unbalanced_rejected(self):
        errors = self.je([(self.ar, 100, 0, self.cust), (self.obe, 0, 90)]).validate_for_posting(user=self.user)
        self.assertIn('Journal entry must be balanced (Total Debit = Total Credit).', errors)

    def test_line_form_requires_matching_party(self):
        base = {'account': self.ar.pk, 'debit': '100', 'credit': '0', 'description': ''}
        self.assertFalse(JournalEntryLineForm(data=base).is_valid())
        self.assertTrue(JournalEntryLineForm(data={**base, 'customer': self.cust.pk}).is_valid())
        self.assertFalse(JournalEntryLineForm(data={**base, 'vendor': self.vend.pk}).is_valid())
        self.assertFalse(JournalEntryLineForm(
            data={'account': self.bank.pk, 'debit': '1', 'credit': '0', 'customer': self.cust.pk}).is_valid())

    # B/C. sub-ledger + settlement
    def test_customer_open_item_and_receipt(self):
        j1 = self.je([(self.ar, 1000, 0, self.cust), (self.obe, 0, 1000)])
        j1.post(self.user)
        self.assertEqual(self.cust_bal(), D('1000.00'))
        self.assertEqual(self.cust_bal(self.cust_b), D('0.00'))
        self.assertEqual(len(open_journal_items(customer=self.cust)), 1)
        self.assert_ties()
        j2 = self.je([(self.bank, 1000, 0), (self.ar, 0, 1000, self.cust)], d=date(2026, 6, 5))
        j2.post(self.user)
        self.assertEqual(self.cust_bal(), D('0.00'))
        self.assertEqual(open_journal_items(customer=self.cust), [])
        self.assertEqual(j1.lines.get(account=self.ar).settled_amount, D('1000.00'))
        self.assert_ties()

    def test_vendor_open_item_and_payment(self):
        self.je([(self.rent, 800, 0), (self.ap, 0, 800, self.vend)]).post(self.user)
        self.assertEqual(self.vend_bal(), D('800.00'))
        self.assert_ties()
        self.je([(self.ap, 300, 0, self.vend), (self.bank, 0, 300)]).post(self.user)
        self.assertEqual(self.vend_bal(), D('500.00'))
        items = open_journal_items(vendor=self.vend)
        self.assertEqual([i['open_amount'] for i in items], [D('500.00')])
        self.assert_ties()

    # D. corrections
    def test_bad_debt_write_off_reduces_customer(self):
        self.je([(self.ar, 1000, 0, self.cust), (self.obe, 0, 1000)]).post(self.user)
        wo = WriteOff.objects.create(writeoff_type='bad_debt', writeoff_date=DAY, description='bad',
                                     amount=D('250'), source_account=self.ar, expense_account=self.bad_debt,
                                     customer=self.cust)
        journal = wo.post(self.user)
        self.assertEqual(journal.lines.get(account=self.ar).customer, self.cust)
        self.assertEqual(self.cust_bal(), D('750.00'))
        self.assert_ties()

    def test_write_off_on_ar_needs_customer(self):
        wo = WriteOff.objects.create(writeoff_type='bad_debt', writeoff_date=DAY, description='bad',
                                     amount=D('10'), source_account=self.ar, expense_account=self.bad_debt)
        with self.assertRaises(ValidationError):
            wo.post(self.user)
        self.assertFalse(JournalEntry.objects.exists())

    def test_reversal_restores_party_balance_and_reopens_items(self):
        self.je([(self.ar, 1000, 0, self.cust), (self.obe, 0, 1000)]).post(self.user)
        receipt = self.je([(self.bank, 400, 0), (self.ar, 0, 400, self.cust)])
        receipt.post(self.user)
        self.assertEqual(self.cust_bal(), D('600.00'))
        rev = receipt.reverse(self.user, 'wrong customer')
        self.assertEqual(rev.lines.get(account=self.ar).customer, self.cust)
        self.assertEqual(self.cust_bal(), D('1000.00'))
        self.assertEqual([i['open_amount'] for i in open_journal_items(customer=self.cust)], [D('1000.00')])
        self.assert_ties()
        receipt.refresh_from_db()
        with self.assertRaises(ValidationError):
            receipt.reverse(self.user, 'again')

    # E. guards
    def test_posted_party_is_immutable(self):
        j = self.je([(self.ar, 100, 0, self.cust), (self.obe, 0, 100)])
        j.post(self.user)
        line = j.lines.get(account=self.ar)
        line.customer = self.cust_b
        with self.assertRaises(ValidationError):
            line.save()

    def test_period_is_derived_from_date_and_lock_applies(self):
        AccountingPeriod.objects.create(fiscal_year=self.fy, name='Jun', start_date=date(2026, 6, 1),
                                        end_date=date(2026, 6, 30), is_locked=True)
        j = self.je([(self.ar, 100, 0, self.cust), (self.obe, 0, 100)])
        self.assertIsNotNone(j.period_id)
        self.assertTrue(any('is locked' in e for e in j.validate_for_posting(user=self.user)))

    def test_party_journal_creates_no_vat_and_manual_vat_still_blocked(self):
        self.je([(self.ar, 100, 0, self.cust), (self.obe, 0, 100)]).post(self.user)
        self.assertFalse(JournalEntryLine.objects.filter(account=self.vat).exists())
        errors = self.je([(self.ar, 105, 0, self.cust), (self.obe, 0, 100), (self.vat, 0, 5)]
                         ).validate_for_posting(user=self.user)
        self.assertTrue(any('VAT control accounts' in e for e in errors), errors)

    def test_opening_balance_keeps_customer(self):
        ob = OpeningBalanceEntry.objects.create(entry_type='ar', fiscal_year=self.fy, entry_date=DAY)
        OpeningBalanceLine.objects.create(opening_balance_entry=ob, account=self.ar, debit=D('500'), customer=self.cust)
        OpeningBalanceLine.objects.create(opening_balance_entry=ob, account=self.obe, credit=D('500'))
        ob.calculate_totals()
        ob.post(self.user)
        self.assertEqual(self.cust_bal(), D('500.00'))
        self.assert_ties()

    def test_journal_create_screen_saves_party(self):
        self.client.force_login(self.user)
        data = {
            'date': '2026-06-01', 'reference': 'WEB', 'description': 'web', 'fiscal_year': self.fy.pk,
            'lines-TOTAL_FORMS': '2', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '2', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-account': self.ar.pk, 'lines-0-debit': '250', 'lines-0-credit': '0', 'lines-0-customer': self.cust.pk,
            'lines-1-account': self.obe.pk, 'lines-1-debit': '0', 'lines-1-credit': '250',
        }
        resp = self.client.post('/finance/journal/create/', data)
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and resp.context.get('lines_formset').errors)
        je = JournalEntry.objects.get(reference='WEB')
        self.assertEqual(je.lines.get(account=self.ar).customer, self.cust)
        # Missing customer → re-rendered with the error, nothing saved
        data['reference'] = 'WEB2'
        data.pop('lines-0-customer')
        resp = self.client.post('/finance/journal/create/', data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'choose the customer')
        self.assertFalse(JournalEntry.objects.filter(reference='WEB2').exists())
        # The create page renders the party pickers
        page = self.client.get('/finance/journal/create/')
        self.assertContains(page, 'party-customer-select')
        self.assertContains(page, 'journal-party-accounts')
