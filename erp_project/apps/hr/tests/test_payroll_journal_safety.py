"""Finance cannot reverse payroll / advance journals behind the advance's back, and a
payroll run that fails leaves the draft untouched so a retry deducts once.

Run: DB_ENGINE=sqlite python3 manage.py test apps.hr.tests.test_payroll_journal_safety -v 2
"""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from apps.finance.models import (
    Account, AccountMapping, AccountType, AccountingPeriod, BankAccount, FiscalYear, JournalEntry,
    JournalEntryLine,
)
from apps.hr.advance_accounting import (
    post_advance_issue, record_direct_repayment, reverse_direct_repayment,
)
from apps.hr.leave_utils import is_company_weekend
from apps.hr.models import Employee, Payroll
from apps.hr.models_extended import AttendanceRecord, AttendanceSummary, EmployeeAdvance


class PayrollJournalSafetyTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(username='pay_admin', email='p@example.com', password='x')
        today = date.today()
        fy = FiscalYear.objects.create(name=f'FY {today.year}', start_date=date(today.year, 1, 1),
                                       end_date=date(today.year, 12, 31))
        AccountingPeriod.objects.create(fiscal_year=fy, name='Current', start_date=fy.start_date, end_date=fy.end_date)
        A = AccountType
        bank_gl = Account.objects.create(code='1030', name='Bank', account_type=A.ASSET, is_cash_account=True)
        cls.adv_gl = Account.objects.create(code='1230', name='Employee Advances', account_type=A.ASSET)
        expense = Account.objects.create(code='6010', name='Salaries', account_type=A.EXPENSE)
        payable = Account.objects.create(code='2300', name='Salary Payable', account_type=A.LIABILITY)
        for tt, acct in [('payroll_salary_expense', expense), ('payroll_salary_payable', payable),
                         ('payroll_employee_advance', cls.adv_gl)]:
            AccountMapping.objects.create(module='payroll', transaction_type=tt, account=acct)
        cls.bank = BankAccount.objects.create(name='Bank', bank_name='Bank', gl_account=bank_gl)
        cls.emp = Employee.objects.create(employee_code='E001', first_name='Test', last_name='Worker',
                                          email='w@example.com', basic_salary=D('3000'))
        cls.adv = EmployeeAdvance.objects.create(employee=cls.emp, amount=D('600'), date_issued=today,
                                                 repayment_months=3, funding_account=cls.bank)
        post_advance_issue(cls.adv, user=cls.user)
        month_start = today.replace(day=1)
        AttendanceSummary.objects.create(employee=cls.emp, month=month_start, is_finalized=True)
        from calendar import monthrange

        last = monthrange(today.year, today.month)[1]
        for day in range(1, last + 1):
            d = date(today.year, today.month, day)
            if is_company_weekend(d):
                continue
            AttendanceRecord.objects.create(
                employee=cls.emp,
                date=d,
                status='present',
            )

    def setUp(self):
        self.client.force_login(self.user)

    def _payroll(self):
        return Payroll.objects.create(employee=self.emp, month=date.today().replace(day=1),
                                      basic_salary=D('3000'), allowances=D('0'), gross_salary=D('3000'))

    def _process(self, payroll, bulk=False):
        if bulk:
            self.client.post(reverse('hr:payroll_bulk_process'), {'month': payroll.month.strftime('%Y-%m')})
        else:
            self.client.post(reverse('hr:payroll_process', args=[payroll.pk]))
        payroll.refresh_from_db()

    def _assert_blocked(self, journal, text):
        page = self.client.get(reverse('finance:journal_detail', args=[journal.pk]))
        self.assertContains(page, text)
        self.assertNotContains(page, 'id="reverseModal"')
        self.assertNotContains(self.client.get(reverse('finance:journal_list')), f'id="reverseModal{journal.pk}"')
        r = self.client.post(reverse('finance:journal_reverse', args=[journal.pk]), {'reason': 'x'}, follow=True)
        self.assertContains(r, text)
        journal.refresh_from_db()
        self.assertEqual(journal.status, 'posted')
        self.assertFalse(JournalEntry.objects.filter(reversal_of=journal).exists())

    def _assert_ties(self):
        agg = JournalEntryLine.objects.filter(
            account=self.adv_gl, journal_entry__status__in=['posted', 'reversed']).aggregate(d=Sum('debit'), c=Sum('credit'))
        self.adv.refresh_from_db()
        self.assertEqual((agg['d'] or 0) - (agg['c'] or 0), self.adv.amount_remaining)

    def test_finance_cannot_reverse_advance_or_payroll_journals(self):
        rep = record_direct_repayment(self.adv, amount=D('200'), date=date.today(), payment_account=self.bank,
                                      user=self.user)
        self._assert_blocked(self.adv.__class__.objects.get(pk=self.adv.pk).issue_journal, 'would stay outstanding')
        self._assert_blocked(rep.journal_entry, 'Reverse it from the advance page')
        payroll = self._payroll()
        self._process(payroll)
        self.assertEqual(payroll.status, 'processed')
        self._assert_blocked(payroll.journal_entry, 'This is a payroll journal')
        self._assert_ties()
        # The advance page still reverses, and that reversal cannot be undone from Finance.
        reversal = reverse_direct_repayment(rep, reason='Bounced', user=self.user)
        self._assert_blocked(reversal, 'Record a new repayment')
        self._assert_ties()

    def test_other_journals_can_still_be_reversed(self):
        other = Account.objects.create(code='1900', name='Other asset', account_type=AccountType.ASSET)
        je = JournalEntry.objects.create(date=date.today(), description='Manual', source_module='manual')
        JournalEntryLine.objects.create(journal_entry=je, account=other, debit=D('10'), credit=D('0'))
        JournalEntryLine.objects.create(journal_entry=je, account=self.adv_gl, debit=D('0'), credit=D('10'))
        je.calculate_totals()
        je.post(self.user)
        self.assertContains(self.client.get(reverse('finance:journal_detail', args=[je.pk])), 'id="reverseModal"')
        self.client.post(reverse('finance:journal_reverse', args=[je.pk]), {'reason': 'x'})
        je.refresh_from_db()
        self.assertEqual(je.status, 'reversed')

    def _fail_then_retry(self, bulk):
        payroll = self._payroll()
        mapping = AccountMapping.objects.get(transaction_type='payroll_employee_advance')
        mapping.delete()
        self._process(payroll, bulk)
        self.assertEqual((payroll.status, payroll.deductions), ('draft', D('0')))
        self.assertEqual(payroll.deduction_lines.count(), 0)
        AccountMapping.objects.create(module='payroll', transaction_type='payroll_employee_advance',
                                      account=self.adv_gl)
        self._process(payroll, bulk)
        self.assertEqual(payroll.status, 'processed')
        self.assertFalse(payroll.deduction_lines.filter(code='manual_misc').exists())
        self.assertEqual(payroll.deductions, D('205.25'))  # advance 200 + ILOE 5.25
        self.assertEqual(payroll.net_salary, D('2794.75'))
        self._assert_ties()

    def test_failed_payroll_retry_does_not_double_deductions(self):
        self._fail_then_retry(bulk=False)

    def test_failed_bulk_payroll_retry_does_not_double_deductions(self):
        self._fail_then_retry(bulk=True)
