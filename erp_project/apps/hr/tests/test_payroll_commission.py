"""Monthly payroll commission is entered per employee and added to payroll."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

from apps.hr.models import Employee, Payroll
from apps.hr.models_extended import AttendanceRecord, PayrollAllowanceLine, PayrollTemplate
from apps.hr.payroll_allowances import replace_allowance_lines_from_post
from apps.hr.payroll_commissions import add_commission_for_employee_month, delete_commission_line
from apps.hr.payroll_generation_service import generate_draft_payrolls_for_month
from apps.hr.salary_payroll_utils import (
    seed_allowance_lines_from_template,
    structural_allowances_total,
    total_salary_for_daily_rate,
)


class PayrollCommissionTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(username='comm_admin', email='c@example.com', password='x')
        cls.emp = Employee.objects.create(
            employee_code='C001',
            first_name='Sales',
            last_name='Person',
            email='sales.person@example.com',
            basic_salary=D('5000.00'),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_commission_creates_draft_and_increases_net(self):
        payroll = add_commission_for_employee_month(
            employee=self.emp,
            month_first=date(2026, 12, 1),
            amount=D('750.00'),
            description='December sales commission',
        )
        payroll.refresh_from_db()
        self.assertEqual(payroll.status, 'draft')
        self.assertEqual(payroll.allowances, D('750.00'))
        self.assertEqual(payroll.net_salary, D('5750.00'))
        self.assertEqual(structural_allowances_total(payroll), D('0.00'))
        self.assertEqual(total_salary_for_daily_rate(payroll), D('5000.00'))
        line = payroll.allowance_lines.get(code=PayrollAllowanceLine.CODE_COMMISSION)
        self.assertEqual(line.amount, D('750.00'))
        self.assertEqual(line.description, 'December sales commission')

    def test_payroll_form_save_keeps_commission(self):
        payroll = add_commission_for_employee_month(
            employee=self.emp,
            month_first=date(2026, 12, 1),
            amount=D('200.00'),
        )
        PayrollAllowanceLine.objects.create(
            payroll=payroll,
            code=PayrollAllowanceLine.CODE_HOUSING,
            description='Housing allowance',
            amount=D('500.00'),
            source=PayrollAllowanceLine.SOURCE_MANUAL,
        )
        post = QueryDict(mutable=True)
        post.setlist('allowance_code[]', ['HOUSING'])
        post.setlist('allowance_description[]', ['Housing allowance'])
        post.setlist('allowance_amount[]', ['500.00'])
        replace_allowance_lines_from_post(payroll, post)
        self.assertTrue(payroll.allowance_lines.filter(code=PayrollAllowanceLine.CODE_COMMISSION, amount=D('200.00')).exists())
        self.assertEqual(payroll.allowance_lines.filter(code=PayrollAllowanceLine.CODE_HOUSING).count(), 1)

    def test_template_seed_keeps_commission(self):
        payroll = add_commission_for_employee_month(
            employee=self.emp,
            month_first=date(2026, 12, 1),
            amount=D('300.00'),
        )
        tmpl = PayrollTemplate.objects.create(
            name='Sales template',
            basic_salary=D('5000.00'),
            allowance_lines=[{'code': 'TRANSPORT', 'description': 'Transport', 'amount': '400.00'}],
        )
        seed_allowance_lines_from_template(payroll, tmpl)
        self.assertTrue(payroll.allowance_lines.filter(code=PayrollAllowanceLine.CODE_COMMISSION, amount=D('300.00')).exists())
        self.assertTrue(payroll.allowance_lines.filter(code=PayrollAllowanceLine.CODE_TRANSPORT, amount=D('400.00')).exists())

    def test_generate_drafts_does_not_copy_last_month_commission(self):
        last = Payroll.objects.create(
            employee=self.emp,
            month=date(2026, 11, 1),
            basic_salary=D('5000.00'),
            status='paid',
        )
        PayrollAllowanceLine.objects.create(
            payroll=last,
            code=PayrollAllowanceLine.CODE_COMMISSION,
            description='November commission',
            amount=D('900.00'),
            source=PayrollAllowanceLine.SOURCE_MANUAL,
        )
        PayrollAllowanceLine.objects.create(
            payroll=last,
            code=PayrollAllowanceLine.CODE_HOUSING,
            description='Housing allowance',
            amount=D('600.00'),
            source=PayrollAllowanceLine.SOURCE_AUTO,
        )
        AttendanceRecord.objects.create(employee=self.emp, date=date(2026, 12, 1), status='present')
        generate_draft_payrolls_for_month(2026, 12)
        draft = Payroll.objects.get(employee=self.emp, month=date(2026, 12, 1))
        self.assertFalse(draft.allowance_lines.filter(code=PayrollAllowanceLine.CODE_COMMISSION).exists())
        self.assertTrue(draft.allowance_lines.filter(code=PayrollAllowanceLine.CODE_HOUSING, amount=D('600.00')).exists())

    def test_delete_commission_updates_net(self):
        payroll = add_commission_for_employee_month(
            employee=self.emp,
            month_first=date(2026, 12, 1),
            amount=D('150.00'),
        )
        line = payroll.allowance_lines.get(code=PayrollAllowanceLine.CODE_COMMISSION)
        delete_commission_line(line)
        payroll.refresh_from_db()
        self.assertEqual(payroll.allowances, D('0.00'))
        self.assertEqual(payroll.net_salary, D('5000.00'))

    def test_commission_pages(self):
        list_page = self.client.get(reverse('hr:payroll_commission_list'))
        self.assertEqual(list_page.status_code, 200)
        self.assertContains(list_page, 'Payroll commission')

        create_page = self.client.get(reverse('hr:payroll_commission_create'))
        self.assertEqual(create_page.status_code, 200)

        resp = self.client.post(
            reverse('hr:payroll_commission_create'),
            {
                'employee': self.emp.pk,
                'month': '2026-12',
                'amount': '425.50',
                'description': 'December commission',
            },
        )
        self.assertEqual(resp.status_code, 302)
        payroll = Payroll.objects.get(employee=self.emp, month=date(2026, 12, 1))
        self.assertEqual(payroll.allowances, D('425.50'))
        self.assertEqual(payroll.net_salary, D('5425.50'))

        payroll_list = self.client.get(reverse('hr:payroll_list'))
        self.assertContains(payroll_list, reverse('hr:payroll_commission_list'))
        self.assertContains(payroll_list, 'Commission')
        self.assertContains(payroll_list, '425.50')
        detail = self.client.get(reverse('hr:payroll_detail', args=[payroll.pk]))
        self.assertContains(detail, 'COMMISSION')
        self.assertContains(detail, '425.50')
