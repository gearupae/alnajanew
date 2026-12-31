"""Manual journals may not post to the AR / AP control accounts.

A manual journal line has no customer or vendor, so a manual AR/AP posting would
change the control account without changing any customer/vendor statement.

Run: python manage.py test apps.finance.tests.test_manual_journal_control_guard
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.finance.models import (
    Account, AccountMapping, AccountType, FiscalYear, JournalEntry, JournalEntryLine, WriteOff,
)

GUARD_TEXT = 'cannot be posted to by a manual journal'


class ManualJournalControlGuardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('guard', 'guard@example.com', 'x')
        FiscalYear.objects.create(name='FY 2026', start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        cls.ar = Account.objects.create(code='1100', name='AR Trade', account_type=AccountType.ASSET)
        cls.ap = Account.objects.create(code='2010', name='AP Trade', account_type=AccountType.LIABILITY)
        cls.obe = Account.objects.create(code='3060', name='Opening Balance Equity', account_type=AccountType.EQUITY)
        cls.bank = Account.objects.create(code='1030', name='Bank', account_type=AccountType.ASSET, is_cash_account=True)
        cls.other_asset = Account.objects.create(code='1400', name='Prepayments', account_type=AccountType.ASSET)
        cls.expense = Account.objects.create(code='5100', name='Bad Debt Expense', account_type=AccountType.EXPENSE)
        AccountMapping.objects.create(transaction_type='sales_invoice_receivable', account=cls.ar)
        AccountMapping.objects.create(transaction_type='vendor_bill_payable', account=cls.ap)

    def _je(self, lines, **kw):
        je = JournalEntry.objects.create(date=date(2026, 6, 1), reference='T', description='T', **kw)
        for acct, dr, cr in lines:
            JournalEntryLine.objects.create(journal_entry=je, account=acct, debit=Decimal(dr), credit=Decimal(cr))
        je.calculate_totals()
        return je

    def test_manual_debit_to_ar_is_rejected(self):
        je = self._je([(self.ar, 1000, 0), (self.obe, 0, 1000)])
        errors = je.validate_for_posting(user=self.user)
        self.assertTrue(any(GUARD_TEXT in e and '1100' in e for e in errors), errors)
        with self.assertRaises(ValidationError):
            je.post(self.user)
        self.ar.refresh_from_db()
        self.assertEqual(self.ar.balance, Decimal('0'))

    def test_manual_credit_to_ap_is_rejected(self):
        je = self._je([(self.expense, 800, 0), (self.ap, 0, 800)])
        errors = je.validate_for_posting(user=self.user)
        self.assertTrue(any(GUARD_TEXT in e and '2010' in e for e in errors), errors)

    def test_manual_receipt_against_ar_is_rejected(self):
        je = self._je([(self.bank, 500, 0), (self.ar, 0, 500)])
        self.assertTrue(any(GUARD_TEXT in e for e in je.validate_for_posting(user=self.user)))

    def test_manual_journal_without_control_accounts_still_posts(self):
        je = self._je([(self.other_asset, 300, 0), (self.obe, 0, 300)])
        self.assertEqual(je.validate_for_posting(user=self.user), [])
        je.post(self.user)
        self.assertEqual(je.status, 'posted')

    def test_system_sources_are_not_affected(self):
        je = self._je([(self.ar, 1000, 0), (self.obe, 0, 1000)], source_module='opening_balance', entry_type='opening')
        self.assertFalse(any(GUARD_TEXT in e for e in je.validate_for_posting(user=self.user)))
        je = self._je([(self.bank, 400, 0), (self.ar, 0, 400)], source_module='payment')
        self.assertFalse(any(GUARD_TEXT in e for e in je.validate_for_posting(user=self.user)))

    def test_reversal_of_a_control_posting_is_allowed(self):
        je = self._je([(self.ar, 200, 0), (self.obe, 0, 200)], source_module='opening_balance', entry_type='opening')
        je.post(self.user)
        reversal = je.reverse(self.user, 'test')
        self.assertEqual(reversal.status, 'posted')

    def test_write_off_against_ar_still_posts(self):
        wo = WriteOff.objects.create(
            writeoff_type='bad_debt', writeoff_date=date(2026, 6, 1), description='bad debt',
            amount=Decimal('250'), source_account=self.ar, expense_account=self.expense,
        )
        journal = wo.post(self.user)
        self.assertEqual(journal.status, 'posted')
