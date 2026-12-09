"""
Expense Claim payment GL tests.

Verifies that paying an approved claim debits the money OUT OF the exact bank/cash
account the user chooses (and no other), and that the posting is balanced:

  Dr  Employee Payable        (clears the liability)
      Cr  <chosen account GL>     (cash leaves this account)

Because the chosen account is an asset (debit_increases=True), crediting it REDUCES
its General Ledger balance by the payment amount -- i.e. the amount is "debited from"
(deducted from) the selected payment method in plain terms.

Run: DB_ENGINE=sqlite python3 manage.py test apps.purchase.tests.test_expense_claim_payment -v 2
"""
from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.contrib.auth.models import User

from apps.finance.models import (
    FiscalYear, AccountingPeriod, Account, AccountType,
    AccountMapping, TaxCode, BankAccount, CreditCard,
)
from apps.purchase.models import ExpenseClaim, ExpenseClaimItem


class ExpenseClaimPaymentGLTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('pay_user', 'pay@example.com', 'x')
        cls.employee = User.objects.create_user(
            'emp_pay', 'emppay@example.com', 'x', first_name='Pay', last_name='Emp'
        )

        today = date.today()
        cls.fy = FiscalYear.objects.create(
            name=f'FY {today.year}',
            start_date=date(today.year, 1, 1), end_date=date(today.year, 12, 31),
        )
        cls.period = AccountingPeriod.objects.create(
            fiscal_year=cls.fy, name=f'{today:%B %Y}',
            start_date=date(today.year, today.month, 1),
            end_date=date(today.year, today.month, 28),
        )

        cls.expense = Account.objects.create(code='5000', name='Expense', account_type=AccountType.EXPENSE)
        cls.vat_rec = Account.objects.create(code='1310', name='Input VAT Recoverable', account_type=AccountType.ASSET)
        cls.payable = Account.objects.create(code='2110', name='Employee Payable', account_type=AccountType.LIABILITY)

        # Two distinct payment sources to prove routing picks the chosen one
        cls.bank_gl = Account.objects.create(code='1010', name='Bank Current', account_type=AccountType.ASSET)
        cls.cash_gl = Account.objects.create(code='1020', name='Petty Cash', account_type=AccountType.ASSET)

        AccountMapping.objects.create(module='expense_claim', transaction_type='expense_claim_expense', account=cls.expense)
        AccountMapping.objects.create(module='expense_claim', transaction_type='expense_claim_vat', account=cls.vat_rec)
        AccountMapping.objects.create(module='expense_claim', transaction_type='expense_claim_payable', account=cls.payable)

        cls.vat5 = TaxCode.objects.create(code='VAT5', name='Standard 5%', rate=Decimal('5.00'), is_default=True)

        cls.bank = BankAccount.objects.create(name='Bank Current', bank_name='NBD', gl_account=cls.bank_gl)
        cls.cash = BankAccount.objects.create(name='Petty Cash', bank_name='Cash', gl_account=cls.cash_gl)

        # Credit card is backed by a LIABILITY account (money owed to the issuer)
        cls.card_gl = Account.objects.create(code='2210', name='Credit Card Payable', account_type=AccountType.LIABILITY)
        cls.card = CreditCard.objects.create(name='ADCB Visa', bank_name='ADCB', gl_account=cls.card_gl)

    def _approved_claim(self, amount='1000.00'):
        today = date.today()
        claim = ExpenseClaim.objects.create(employee=self.employee, claim_date=today, status='draft')
        ExpenseClaimItem.objects.create(
            expense_claim=claim, date=today, category='travel', description='Taxi',
            amount=Decimal(amount), tax_code=self.vat5, has_receipt=True,
        )
        claim.calculate_totals()
        claim.refresh_from_db()
        claim.status = 'approved'
        claim.save(update_fields=['status'])
        claim.post_approval_journal(user=self.user)
        claim.refresh_from_db()
        return claim

    def test_payment_debits_only_the_chosen_account(self):
        claim = self._approved_claim('1000.00')  # 1000 + 50 VAT = 1050 total

        bank_before = Account.objects.get(pk=self.bank_gl.pk).balance
        cash_before = Account.objects.get(pk=self.cash_gl.pk).balance

        # User chooses PETTY CASH as the payment method
        claim.post_payment_journal(
            bank_account=self.cash, payment_date=date.today(),
            reference='CASH-001', user=self.user,
        )

        pay_je = claim.payment_journal_entry
        # Balanced entry at the full claim total (incl. VAT)
        self.assertEqual(pay_je.total_debit, Decimal('1050.00'))
        self.assertEqual(pay_je.total_credit, Decimal('1050.00'))

        # The CHOSEN account (cash) is credited the full amount; the bank is untouched
        self.assertEqual(pay_je.lines.get(account=self.cash_gl).credit, Decimal('1050.00'))
        self.assertFalse(pay_je.lines.filter(account=self.bank_gl).exists())
        # Payable is cleared
        self.assertEqual(pay_je.lines.get(account=self.payable).debit, Decimal('1050.00'))

        # GL balances: chosen cash account dropped by 1050, bank unchanged
        bank_after = Account.objects.get(pk=self.bank_gl.pk).balance
        cash_after = Account.objects.get(pk=self.cash_gl.pk).balance
        self.assertEqual(cash_after - cash_before, Decimal('-1050.00'), 'cash GL not reduced by payment')
        self.assertEqual(bank_after, bank_before, 'bank GL should be untouched')

    def test_payable_nets_to_zero_after_approval_then_payment(self):
        payable_open = Account.objects.get(pk=self.payable.pk).balance
        claim = self._approved_claim('1000.00')

        # After approval the payable is credited: a credit raises a liability's
        # stored balance (post() adds credit - debit for non-debit_increases accounts).
        payable_after_appr = Account.objects.get(pk=self.payable.pk).balance
        self.assertEqual(payable_after_appr - payable_open, Decimal('1050.00'))

        claim.post_payment_journal(
            bank_account=self.bank, payment_date=date.today(),
            reference='BANK-001', user=self.user,
        )
        # After payment the payable is cleared back to its opening level
        payable_final = Account.objects.get(pk=self.payable.pk).balance
        self.assertEqual(payable_final, payable_open, 'employee payable did not clear to zero')

    def test_payment_on_credit_card_credits_card_liability_not_bank(self):
        """Paying on a company card must raise the card LIABILITY, not drain a bank asset."""
        claim = self._approved_claim('1000.00')  # 1050 incl VAT

        bank_before = Account.objects.get(pk=self.bank_gl.pk).balance
        cash_before = Account.objects.get(pk=self.cash_gl.pk).balance
        card_before = Account.objects.get(pk=self.card_gl.pk).balance

        claim.post_payment_journal(
            credit_card=self.card, payment_date=date.today(),
            reference='CARD-001', user=self.user,
        )
        claim.refresh_from_db()

        pay_je = claim.payment_journal_entry
        self.assertEqual(pay_je.total_debit, Decimal('1050.00'))
        self.assertEqual(pay_je.total_credit, Decimal('1050.00'))

        # Funds leg credits the CARD liability account; no bank/cash is touched
        self.assertEqual(pay_je.lines.get(account=self.card_gl).credit, Decimal('1050.00'))
        self.assertFalse(pay_je.lines.filter(account=self.bank_gl).exists())
        self.assertFalse(pay_je.lines.filter(account=self.cash_gl).exists())
        self.assertEqual(pay_je.lines.get(account=self.payable).debit, Decimal('1050.00'))

        # Claim records the card it was paid on
        self.assertEqual(claim.paid_from_card_id, self.card.pk)
        self.assertIsNone(claim.paid_from_bank_id)

        # GL: card liability rises by 1050 (now owed), bank & cash untouched
        card_after = Account.objects.get(pk=self.card_gl.pk).balance
        self.assertEqual(card_after - card_before, Decimal('1050.00'), 'card liability not increased')
        self.assertEqual(Account.objects.get(pk=self.bank_gl.pk).balance, bank_before, 'bank should be untouched')
        self.assertEqual(Account.objects.get(pk=self.cash_gl.pk).balance, cash_before, 'cash should be untouched')

    def test_cannot_pay_with_both_bank_and_card(self):
        claim = self._approved_claim('1000.00')
        with self.assertRaises(Exception):
            claim.post_payment_journal(
                bank_account=self.bank, credit_card=self.card,
                payment_date=date.today(), user=self.user,
            )

    def test_reversal_of_card_payment_unwinds_card_liability(self):
        """Reversing a card-paid claim must back the card liability back out."""
        # Capture pristine opening balances (before approval posts anything).
        card_open = Account.objects.get(pk=self.card_gl.pk).balance
        payable_open = Account.objects.get(pk=self.payable.pk).balance
        expense_open = Account.objects.get(pk=self.expense.pk).balance

        claim = self._approved_claim('1000.00')
        claim.post_payment_journal(
            credit_card=self.card, payment_date=date.today(),
            reference='CARD-002', user=self.user,
        )
        claim.refresh_from_db()
        self.assertEqual(claim.status, 'paid')

        claim.reverse_claim(user=self.user, reason='test reversal')
        claim.refresh_from_db()
        self.assertEqual(claim.status, 'reversed')

        # Full reversal unwinds BOTH journals, so every account nets back to opening:
        # card liability, employee payable and expense all return to pristine.
        self.assertEqual(Account.objects.get(pk=self.card_gl.pk).balance, card_open,
                         'card liability not unwound by reversal')
        self.assertEqual(Account.objects.get(pk=self.payable.pk).balance, payable_open,
                         'employee payable not unwound by reversal')
        self.assertEqual(Account.objects.get(pk=self.expense.pk).balance, expense_open,
                         'expense not unwound by reversal')
