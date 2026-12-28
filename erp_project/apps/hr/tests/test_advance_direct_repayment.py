"""Employee salary advance: issue, payroll recovery and direct (cash/bank) repayment.

All recovery paths credit the SAME receivable (mapping ``payroll_employee_advance``),
so the Employee Advance GL balance always equals the sum of remaining advances.

Run: DB_ENGINE=sqlite python3 manage.py test apps.hr.tests.test_advance_direct_repayment -v 2
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from apps.finance.models import (
    Account, AccountingPeriod, AccountMapping, AccountType, BankAccount, FiscalYear, JournalEntryLine,
)
from apps.hr.advance_accounting import (
    post_advance_issue, record_direct_repayment, reverse_direct_repayment,
)
from apps.hr.models import Employee, Payroll
from apps.hr.models_extended import AdvanceRepayment, EmployeeAdvance, PayrollDeductionLine

D = Decimal


def gl(account):
    agg = JournalEntryLine.objects.filter(account=account, journal_entry__status__in=['posted', 'reversed']).aggregate(
        d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


def journal_lines(journal):
    return sorted((l.account.code, l.debit, l.credit) for l in journal.lines.all())


class AdvanceDirectRepaymentTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(username='adv_admin', email='a@example.com', password='x')
        today = date.today()
        cls.fy = FiscalYear.objects.create(name=f'FY {today.year}', start_date=date(today.year, 1, 1),
                                           end_date=date(today.year, 12, 31))
        AccountingPeriod.objects.create(fiscal_year=cls.fy, name='Current', start_date=date(today.year, 1, 1),
                                        end_date=date(today.year, 12, 31))
        A = AccountType
        cls.bank_gl = Account.objects.create(code='1030', name='Bank', account_type=A.ASSET, is_cash_account=True)
        cls.cash_gl = Account.objects.create(code='1010', name='Cash', account_type=A.ASSET, is_cash_account=True)
        cls.emp_adv = Account.objects.create(code='1230', name='Employee Salary Advances', account_type=A.ASSET)
        cls.sal_exp = Account.objects.create(code='6010', name='Salaries', account_type=A.EXPENSE)
        cls.sal_pay = Account.objects.create(code='2300', name='Salary Payable', account_type=A.LIABILITY)
        cls.obe = Account.objects.create(code='3060', name='Opening Balance Equity', account_type=A.EQUITY)
        for tt, acct in [('payroll_salary_expense', cls.sal_exp), ('payroll_salary_payable', cls.sal_pay),
                         ('payroll_employee_advance', cls.emp_adv)]:
            AccountMapping.objects.create(module='payroll', transaction_type=tt, account=acct)
        cls.bank = BankAccount.objects.create(name='ADCB', bank_name='ADCB', gl_account=cls.bank_gl)
        cls.cash = BankAccount.objects.create(name='Cash in Hand', bank_name='Cash', gl_account=cls.cash_gl,
                                              kind=BankAccount.KIND_CASH)
        cls.emp = Employee.objects.create(employee_code='E001', first_name='Test', last_name='Worker',
                                          email='w@example.com', basic_salary=D('3000'))

    # ---------------------------------------------------------------- helpers
    def _issue(self, amount='600.00', months=3):
        adv = EmployeeAdvance.objects.create(employee=self.emp, amount=D(amount), date_issued=date.today(),
                                             repayment_months=months, funding_account=self.bank)
        post_advance_issue(adv, user=self.user)
        adv.refresh_from_db()
        return adv

    def _payroll(self, adv, amount, month):
        pr = Payroll.objects.create(employee=self.emp, month=month, basic_salary=D('3000'), allowances=D('0'),
                                    gross_salary=D('3000'), deductions=D(amount))
        PayrollDeductionLine.objects.create(payroll=pr, code=PayrollDeductionLine.CODE_ADVANCE_REPAYMENT,
                                            label=f'Advance repayment (Salary Advance) [id:{adv.pk}]',
                                            amount=D(amount))
        pr.calculate_net()
        return pr

    def _assert_receivable_ties(self):
        rem = EmployeeAdvance.objects.aggregate(s=Sum('amount_remaining'))['s'] or D('0')
        self.assertEqual(gl(self.emp_adv), rem, 'Employee Advance GL must equal Σ remaining advances')

    # ---------------------------------------------------------------- scenarios
    def test_issue_posts_receivable_against_funding_account(self):
        adv = self._issue()
        self.assertEqual(journal_lines(adv.issue_journal),
                         [('1030', D('0'), D('600.00')), ('1230', D('600.00'), D('0'))])
        self.assertEqual(adv.issue_journal.status, 'posted')
        self._assert_receivable_ties()

    def test_full_flow_direct_payroll_direct(self):
        adv = self._issue()
        # 1. Direct repayment 200 into bank
        rep = record_direct_repayment(adv, amount=D('200'), date=date.today(), payment_account=self.bank,
                                      notes='Returned cash', user=self.user)
        adv.refresh_from_db()
        self.assertEqual(journal_lines(rep.journal_entry),
                         [('1030', D('200.00'), D('0')), ('1230', D('0'), D('200.00'))])
        self.assertEqual(adv.amount_remaining, D('400.00'))
        self.assertEqual(rep.source, 'direct')
        self.assertEqual(rep.method_display, 'Bank')
        self.assertIn(rep, adv.repayments.all())
        self._assert_receivable_ties()

        # 2. Payroll deducts 200 → Dr Salary Payable / Cr Employee Advance
        pr = self._payroll(adv, '200.00', date(date.today().year, 1, 1))
        journal = pr.post_to_accounting(user=self.user)
        adv.refresh_from_db()
        lines = journal_lines(journal)
        self.assertIn(('1230', D('0'), D('200.00')), lines)
        self.assertIn(('2300', D('200.00'), D('0')), lines)
        self.assertEqual(adv.amount_remaining, D('200.00'))
        pay_rep = adv.repayments.get(payroll=pr)
        self.assertEqual((pay_rep.source, pay_rep.journal_entry_id), ('payroll', journal.pk))
        self.assertEqual(adv.repayments.count(), 2)
        self._assert_receivable_ties()
        # salary payable still carries exactly the net salary
        self.assertEqual(-gl(self.sal_pay), pr.net_salary)

        # 3. Final repayment in cash clears it → Closed
        record_direct_repayment(adv, amount=D('200'), date=date.today(), payment_account=self.cash, user=self.user)
        adv.refresh_from_db()
        self.assertEqual(adv.amount_remaining, D('0.00'))
        self.assertEqual(adv.status, EmployeeAdvance.STATUS_FULLY_REPAID)
        self.assertEqual(adv.get_status_display(), 'Closed (fully repaid)')
        self.assertEqual(gl(self.emp_adv), D('0.00'))
        self._assert_receivable_ties()

    def test_over_repayment_blocked(self):
        adv = self._issue()
        record_direct_repayment(adv, amount=D('500'), date=date.today(), payment_account=self.bank, user=self.user)
        for bad in ('100.01', '0', '-5'):
            with self.assertRaises(ValidationError):
                record_direct_repayment(adv, amount=D(bad), date=date.today(), payment_account=self.bank,
                                        user=self.user)
        adv.refresh_from_db()
        self.assertEqual(adv.amount_remaining, D('100.00'))
        self.assertEqual(AdvanceRepayment.objects.count(), 1)
        self._assert_receivable_ties()

    def test_payroll_cannot_recover_what_was_repaid_directly(self):
        adv = self._issue()
        pr = self._payroll(adv, '200.00', date(date.today().year, 1, 1))  # draft computed at 200
        record_direct_repayment(adv, amount=D('500'), date=date.today(), payment_account=self.bank, user=self.user)
        with self.assertRaises(ValidationError):
            pr.post_to_accounting(user=self.user)
        adv.refresh_from_db()
        self.assertEqual(adv.amount_remaining, D('100.00'))
        pr.refresh_from_db()
        self.assertEqual(pr.status, 'draft')
        self.assertIsNone(pr.journal_entry)
        self._assert_receivable_ties()

    def test_reversal_restores_balance_and_reopens(self):
        adv = self._issue()
        rep = record_direct_repayment(adv, amount=D('600'), date=date.today(), payment_account=self.bank,
                                      user=self.user)
        adv.refresh_from_db()
        self.assertEqual(adv.status, EmployeeAdvance.STATUS_FULLY_REPAID)
        with self.assertRaises(ValidationError):
            reverse_direct_repayment(rep, reason='', user=self.user)
        reversal = reverse_direct_repayment(rep, reason='Bounced transfer', user=self.user)
        self.assertEqual(journal_lines(reversal),
                         [('1030', D('0'), D('600.00')), ('1230', D('600.00'), D('0'))])
        rep.refresh_from_db()
        adv.refresh_from_db()
        self.assertEqual(rep.status, 'reversed')
        self.assertEqual(rep.journal_entry.status, 'reversed')
        self.assertEqual(adv.amount_remaining, D('600.00'))
        self.assertEqual(adv.status, EmployeeAdvance.STATUS_ACTIVE)
        with self.assertRaises(ValidationError):
            reverse_direct_repayment(rep, reason='again', user=self.user)
        self._assert_receivable_ties()

    def test_unmapped_receivable_fails_loud(self):
        adv = self._issue()
        AccountMapping.objects.filter(transaction_type='payroll_employee_advance').delete()
        with self.assertRaisesMessage(ValidationError, 'payroll_employee_advance'):
            record_direct_repayment(adv, amount=D('100'), date=date.today(), payment_account=self.bank,
                                    user=self.user)
        pr = self._payroll(adv, '200.00', date(date.today().year, 1, 1))
        with self.assertRaisesMessage(ValidationError, 'payroll_employee_advance'):
            pr.post_to_accounting(user=self.user)
        adv.refresh_from_db()
        self.assertEqual(adv.amount_remaining, D('600.00'))
        self.assertEqual(AdvanceRepayment.objects.count(), 0)

    def test_locked_period_blocks_repayment(self):
        adv = self._issue()
        AccountingPeriod.objects.update(is_locked=True)
        with self.assertRaises(ValidationError):
            record_direct_repayment(adv, amount=D('100'), date=date.today(), payment_account=self.bank,
                                    user=User.objects.create_user('clerk', password='x'))
        adv.refresh_from_db()
        self.assertEqual(adv.amount_remaining, D('600.00'))
        self.assertEqual(AdvanceRepayment.objects.count(), 0)

    def test_opening_advance_repaid_directly(self):
        # Opening receivable from the trial balance: no issue journal, only the opening GL line.
        from apps.finance.models import JournalEntry
        adv = EmployeeAdvance.objects.create(employee=self.emp, amount=D('600'), date_issued=date.today(),
                                             is_opening_balance=True)
        je = JournalEntry.objects.create(date=date.today(), description='Opening TB', source_module='opening_balance')
        JournalEntryLine.objects.create(journal_entry=je, account=self.emp_adv, debit=D('600'), credit=D('0'))
        JournalEntryLine.objects.create(journal_entry=je, account=self.obe, debit=D('0'), credit=D('600'))
        je.calculate_totals()
        je.post(self.user)
        with self.assertRaises(ValidationError):
            post_advance_issue(adv, user=self.user)
        record_direct_repayment(adv, amount=D('200'), date=date.today(), payment_account=self.cash, user=self.user)
        adv.refresh_from_db()
        self.assertEqual(adv.amount_remaining, D('400.00'))
        self._assert_receivable_ties()

    def test_views(self):
        self.client.force_login(self.user)
        adv = self._issue()
        url = reverse('hr:payroll_advance_detail', args=[adv.pk])
        self.assertContains(self.client.get(url), 'Record repayment')
        repay_url = reverse('hr:payroll_advance_repay', args=[adv.pk])
        self.assertEqual(self.client.get(repay_url).status_code, 200)
        # over-repayment rejected by the form
        r = self.client.post(repay_url, {'amount': '600.01', 'date': date.today().isoformat(), 'method': 'bank',
                                         'payment_account': self.bank.pk})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Cannot exceed the remaining balance')
        # method / account mismatch rejected
        r = self.client.post(repay_url, {'amount': '100', 'date': date.today().isoformat(), 'method': 'cash',
                                         'payment_account': self.bank.pk})
        self.assertContains(r, 'Choose a cash account')
        r = self.client.post(repay_url, {'amount': '200', 'date': date.today().isoformat(), 'method': 'bank',
                                         'payment_account': self.bank.pk, 'notes': 'by transfer'})
        self.assertRedirects(r, url)
        page = self.client.get(url)
        self.assertContains(page, 'by transfer')
        self.assertContains(page, 'Reverse')
        rep = AdvanceRepayment.objects.get()
        r = self.client.post(reverse('hr:payroll_advance_repayment_reverse', args=[rep.pk]), {'reason': 'typo'})
        self.assertRedirects(r, url)
        rep.refresh_from_db()
        self.assertEqual(rep.status, 'reversed')
        # create view posts the issue journal
        r = self.client.post(reverse('hr:payroll_advance_create'), {
            'employee': self.emp.pk, 'advance_type': 'salary_advance', 'amount': '300', 'date_issued':
            date.today().isoformat(), 'repayment_months': 1, 'funding_account': self.cash.pk})
        new = EmployeeAdvance.objects.exclude(pk=adv.pk).get()
        self.assertRedirects(r, reverse('hr:payroll_advance_detail', args=[new.pk]))
        self.assertEqual(journal_lines(new.issue_journal),
                         [('1010', D('0'), D('300.00')), ('1230', D('300.00'), D('0'))])
        self._assert_receivable_ties()

    # ---------------------------------------------------------------- "Received into"
    def _repay_form(self, adv):
        return self.client.get(reverse('hr:payroll_advance_repay', args=[adv.pk])).context['form']

    def test_received_into_is_required(self):
        self.client.force_login(self.user)
        adv = self._issue()
        r = self.client.post(reverse('hr:payroll_advance_repay', args=[adv.pk]), {
            'amount': '600', 'date': date.today().isoformat(), 'method': 'bank', 'payment_account': ''})
        self.assertContains(r, 'Select the bank / cash account the repayment was received into.')
        self.assertFalse(adv.repayments.exists())
        with self.assertRaises(ValidationError):
            record_direct_repayment(adv, amount=D('600'), date=date.today(), payment_account=None, user=self.user)
        self._assert_receivable_ties()

    def test_received_into_lists_only_bank_and_cash_accounts(self):
        self.client.force_login(self.user)
        wrong = BankAccount.objects.create(name='Not cash', bank_name='x', gl_account=self.sal_pay)
        BankAccount.objects.create(name='Closed', bank_name='x', gl_account=self.bank_gl, is_active=False)
        adv = self._issue()
        self.assertEqual(set(self._repay_form(adv).fields['payment_account'].queryset), {self.bank, self.cash})
        with self.assertRaises(ValidationError):
            record_direct_repayment(adv, amount=D('1'), date=date.today(), payment_account=wrong, user=self.user)

    def test_received_into_defaults_follow_account_mapping(self):
        self.client.force_login(self.user)
        adv = self._issue()
        # One account of each kind: used without any mapping.
        self.assertEqual(self._repay_form(adv).account_options['defaults'],
                         {'bank': self.bank.pk, 'cash': self.cash.pk})
        petty_gl = Account.objects.create(code='1020', name='Petty', account_type=AccountType.ASSET,
                                          is_cash_account=True)
        petty = BankAccount.objects.create(name='Petty Cash', bank_name='Cash', gl_account=petty_gl,
                                           kind=BankAccount.KIND_CASH)
        # Two cash accounts and no mapping: never guess.
        self.assertIsNone(self._repay_form(adv).account_options['defaults']['cash'])
        AccountMapping.objects.create(module='payroll', transaction_type='payroll_advance_repayment_cash',
                                      account=petty_gl)
        form = self._repay_form(adv)
        self.assertEqual(form.account_options['defaults']['cash'], petty.pk)
        self.assertEqual(form['payment_account'].value(), self.bank.pk)
        # The default is only a starting point.
        rep = record_direct_repayment(adv, amount=D('600'), date=date.today(), payment_account=self.cash,
                                      user=self.user)
        self.assertEqual(rep.payment_account, self.cash)
