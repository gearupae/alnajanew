"""
Vendor Bill credit-card payment GL test.

Verifies that paying a posted vendor bill on a company credit card:
  * posts a balanced clearing journal (Dr Accounts Payable, Cr Credit Card liability),
  * CREDITS the card's liability account (money now owed to the issuer) and does
    NOT touch any bank/cash asset,
  * stores the credit card on the Payment record.

Run: DB_ENGINE=sqlite python3 manage.py test apps.purchase.tests.test_bill_payment_card -v 2
"""
from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.contrib.auth.models import User

from apps.finance.models import (
    FiscalYear, AccountingPeriod, Account, AccountType,
    AccountMapping, TaxCode, BankAccount, CreditCard,
)
from apps.purchase.models import Vendor, VendorBill, VendorBillItem
from apps.purchase.vendor_bill_payment import record_vendor_bill_payment


class VendorBillCardPaymentTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('bill_card', 'bc@example.com', 'x')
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
        cls.ap = Account.objects.create(code='2100', name='Accounts Payable', account_type=AccountType.LIABILITY)
        cls.bank_gl = Account.objects.create(code='1010', name='Bank Current', account_type=AccountType.ASSET)
        cls.card_gl = Account.objects.create(code='2210', name='Credit Card Payable', account_type=AccountType.LIABILITY)

        AccountMapping.objects.create(module='purchase', transaction_type='vendor_bill_payable', account=cls.ap)
        AccountMapping.objects.create(module='purchase', transaction_type='vendor_bill_expense', account=cls.expense)
        AccountMapping.objects.create(module='purchase', transaction_type='vendor_bill_vat', account=cls.vat_rec)
        AccountMapping.objects.create(module='purchase', transaction_type='vendor_payment_ap_clear', account=cls.ap)

        cls.vat5 = TaxCode.objects.create(code='VAT5', name='Standard 5%', rate=Decimal('5.00'), is_default=True)
        cls.vendor = Vendor.objects.create(name='Acme Supplies')
        cls.bank = BankAccount.objects.create(name='Bank Current', bank_name='NBD', gl_account=cls.bank_gl)
        cls.card = CreditCard.objects.create(name='ADCB Visa', bank_name='ADCB', gl_account=cls.card_gl)

    def _posted_bill(self):
        today = date.today()
        bill = VendorBill.objects.create(vendor=self.vendor, bill_date=today, due_date=today)
        VendorBillItem.objects.create(
            bill=bill, description='Materials', quantity=Decimal('1'),
            unit_price=Decimal('1000.00'), tax_code=self.vat5,
        )
        bill.calculate_totals()
        bill.refresh_from_db()
        bill.post_to_accounting(user=self.user)
        bill.refresh_from_db()
        return bill

    def test_card_payment_credits_card_liability_not_bank(self):
        bill = self._posted_bill()
        total = bill.balance  # 1050 incl 5% VAT

        bank_before = Account.objects.get(pk=self.bank_gl.pk).balance
        card_before = Account.objects.get(pk=self.card_gl.pk).balance

        payment, error = record_vendor_bill_payment(
            bill, total, 'card', None, date.today(), 'CARD-BILL-001',
            self.user, credit_card=self.card,
        )
        self.assertIsNone(error, f'unexpected error: {error}')
        self.assertIsNotNone(payment)

        je = payment.journal_entry
        self.assertEqual(je.total_debit, je.total_credit)
        self.assertEqual(je.lines.get(account=self.ap).debit, total)
        self.assertEqual(je.lines.get(account=self.card_gl).credit, total)
        self.assertFalse(je.lines.filter(account=self.bank_gl).exists())

        # Payment stored the card, not a bank account
        self.assertEqual(payment.credit_card_id, self.card.pk)
        self.assertIsNone(payment.bank_account_id)
        self.assertEqual(payment.get_funds_gl_account(), self.card_gl)

        # GL: card liability up by the paid amount; bank untouched
        self.assertEqual(Account.objects.get(pk=self.card_gl.pk).balance - card_before, total)
        self.assertEqual(Account.objects.get(pk=self.bank_gl.pk).balance, bank_before)

    def test_card_payment_requires_a_card(self):
        bill = self._posted_bill()
        payment, error = record_vendor_bill_payment(
            bill, bill.balance, 'card', None, date.today(), '', self.user, credit_card=None,
        )
        self.assertIsNone(payment)
        self.assertIn('credit card', error.lower())
