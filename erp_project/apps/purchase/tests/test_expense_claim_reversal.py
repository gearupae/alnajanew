"""
Expense Claim reversal tests.

Verifies that reversing a PAID expense claim fully unwinds the General Ledger by
backing out BOTH posted journals:

  * approval journal  -> Dr Expense + Dr Input VAT / Cr Employee Payable
  * payment journal   -> Dr Employee Payable / Cr Bank

After reversal:
  * two balanced mirror reversal journals are posted (one per original),
  * the Input VAT is fully reverted (net GL effect on the VAT account = zero),
  * every GL account nets to zero across originals + reversals (expense, VAT,
    employee payable AND bank), i.e. payment is reversed too,
  * both original journals are marked 'reversed' (retained for audit, not deleted),
  * the claim lands in the terminal 'reversed' status with reversal metadata set,
  * a claim that is not 'paid' cannot be reversed, and it cannot be reversed twice.

Run: DB_ENGINE=sqlite python3 manage.py test apps.purchase.tests.test_expense_claim_reversal -v 2
"""
from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError

from apps.finance.models import (
    FiscalYear, AccountingPeriod, Account, AccountType,
    AccountMapping, TaxCode, JournalEntry, BankAccount,
)
from apps.purchase.models import ExpenseClaim, ExpenseClaimItem


class ExpenseClaimReversalTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(
            username='ec_rev_user', email='ecrev@example.com', password='x'
        )
        cls.employee = User.objects.create_user(
            username='emp1', email='emp1@example.com', password='x',
            first_name='Test', last_name='Employee',
        )

        today = date.today()
        cls.fy = FiscalYear.objects.create(
            name=f'FY {today.year}',
            start_date=date(today.year, 1, 1),
            end_date=date(today.year, 12, 31),
        )
        cls.period = AccountingPeriod.objects.create(
            fiscal_year=cls.fy,
            name=f'{today:%B %Y}',
            start_date=date(today.year, today.month, 1),
            end_date=date(today.year, today.month, 28),
        )

        # Chart of accounts
        cls.expense = Account.objects.create(code='5000', name='Expense', account_type=AccountType.EXPENSE)
        cls.vat_rec = Account.objects.create(code='1310', name='Input VAT Recoverable', account_type=AccountType.ASSET)
        cls.payable = Account.objects.create(code='2110', name='Employee Payable', account_type=AccountType.LIABILITY)
        cls.bank_gl = Account.objects.create(code='1010', name='Bank', account_type=AccountType.ASSET)

        # Account determination for expense claims
        AccountMapping.objects.create(module='expense_claim', transaction_type='expense_claim_expense', account=cls.expense)
        AccountMapping.objects.create(module='expense_claim', transaction_type='expense_claim_vat', account=cls.vat_rec)
        AccountMapping.objects.create(module='expense_claim', transaction_type='expense_claim_payable', account=cls.payable)

        cls.vat5 = TaxCode.objects.create(code='VAT5', name='Standard 5%', rate=Decimal('5.00'), is_default=True)

        cls.bank = BankAccount.objects.create(
            name='Main Bank', bank_name='Test Bank', gl_account=cls.bank_gl,
        )

    def _make_paid_claim(self):
        """Approved + posted + paid claim: AED 1000 expense + 5% VAT (with receipt)."""
        today = date.today()
        claim = ExpenseClaim.objects.create(
            employee=self.employee, claim_date=today, status='draft',
        )
        ExpenseClaimItem.objects.create(
            expense_claim=claim, date=today, category='travel',
            description='Taxi', amount=Decimal('1000.00'),
            tax_code=self.vat5, has_receipt=True,
        )
        claim.calculate_totals()
        claim.refresh_from_db()

        # Approve -> post approval journal
        claim.status = 'approved'
        claim.save(update_fields=['status'])
        claim.post_approval_journal(user=self.user)

        # Pay -> post payment journal
        claim.post_payment_journal(
            bank_account=self.bank, payment_date=today,
            reference='TEST-PAY', user=self.user,
        )
        claim.refresh_from_db()
        return claim

    def test_paid_claim_builds_expected_journals(self):
        claim = self._make_paid_claim()
        self.assertEqual(claim.status, 'paid')
        self.assertEqual(claim.total_amount, Decimal('1050.00'))
        self.assertEqual(claim.total_vat, Decimal('50.00'))

        appr = claim.journal_entry
        pay = claim.payment_journal_entry
        self.assertIsNotNone(appr)
        self.assertIsNotNone(pay)
        # Approval journal balances at 1050 (1000 expense + 50 VAT vs 1050 payable)
        self.assertEqual(appr.total_debit, Decimal('1050.00'))
        self.assertEqual(appr.total_credit, Decimal('1050.00'))
        self.assertEqual(appr.lines.get(account=self.expense).debit, Decimal('1000.00'))
        self.assertEqual(appr.lines.get(account=self.vat_rec).debit, Decimal('50.00'))
        self.assertEqual(appr.lines.get(account=self.payable).credit, Decimal('1050.00'))
        # Payment journal: Dr payable 1050 / Cr bank 1050
        self.assertEqual(pay.lines.get(account=self.payable).debit, Decimal('1050.00'))
        self.assertEqual(pay.lines.get(account=self.bank_gl).credit, Decimal('1050.00'))

    def test_reverse_backs_out_everything(self):
        claim = self._make_paid_claim()
        appr = claim.journal_entry
        pay = claim.payment_journal_entry

        claim.reverse_claim(user=self.user, reason='duplicate claim')

        # A reversal exists for BOTH originals, each balanced and mirroring amounts
        appr_rev = appr.reversed_by.first()
        pay_rev = pay.reversed_by.first()
        self.assertIsNotNone(appr_rev, 'approval journal was not reversed')
        self.assertIsNotNone(pay_rev, 'payment journal was not reversed')
        for rev, original in ((appr_rev, appr), (pay_rev, pay)):
            self.assertEqual(rev.entry_type, 'reversal')
            self.assertEqual(rev.reversal_of_id, original.pk)
            self.assertEqual(rev.total_debit, rev.total_credit)
            self.assertEqual(rev.total_debit, original.total_debit)

        # Input VAT fully reverted: Dr 50 on original, Cr 50 on reversal -> net 0
        self.assertEqual(appr.lines.get(account=self.vat_rec).debit, Decimal('50.00'))
        self.assertEqual(appr_rev.lines.get(account=self.vat_rec).credit, Decimal('50.00'))

        # Every GL account nets to zero across all four journals -> payment,
        # VAT and expense are all backed out.
        journals = [appr, pay, appr_rev, pay_rev]
        for acc in (self.expense, self.vat_rec, self.payable, self.bank_gl):
            net = Decimal('0.00')
            for je in journals:
                for ln in je.lines.filter(account=acc):
                    net += ln.debit - ln.credit
            self.assertEqual(net, Decimal('0.00'), f'account {acc.code} not net-zero after reversal')

        # Both originals retained but marked reversed (audit trail, not deleted)
        appr.refresh_from_db()
        pay.refresh_from_db()
        self.assertEqual(appr.status, 'reversed')
        self.assertEqual(pay.status, 'reversed')
        self.assertTrue(JournalEntry.objects.filter(pk=appr.pk).exists())
        self.assertTrue(JournalEntry.objects.filter(pk=pay.pk).exists())

        # Claim is terminal 'reversed' with metadata captured
        claim.refresh_from_db()
        self.assertEqual(claim.status, 'reversed')
        self.assertEqual(claim.reversed_by_id, self.user.pk)
        self.assertIsNotNone(claim.reversed_date)
        self.assertEqual(claim.reversal_reason, 'duplicate claim')

    def test_cannot_reverse_unpaid_claim(self):
        today = date.today()
        claim = ExpenseClaim.objects.create(
            employee=self.employee, claim_date=today, status='draft',
        )
        ExpenseClaimItem.objects.create(
            expense_claim=claim, date=today, category='travel',
            description='Taxi', amount=Decimal('100.00'),
            tax_code=self.vat5, has_receipt=True,
        )
        claim.calculate_totals()
        claim.status = 'approved'
        claim.save(update_fields=['status'])
        claim.post_approval_journal(user=self.user)  # approved, not paid
        claim.refresh_from_db()
        with self.assertRaises(ValidationError):
            claim.reverse_claim(user=self.user)

    def test_cannot_reverse_twice(self):
        claim = self._make_paid_claim()
        claim.reverse_claim(user=self.user)
        claim.refresh_from_db()
        self.assertEqual(claim.status, 'reversed')
        with self.assertRaises(ValidationError):
            claim.reverse_claim(user=self.user)
