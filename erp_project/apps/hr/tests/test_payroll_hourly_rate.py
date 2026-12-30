"""Payroll absence and leave use hourly salary: amount / working days / 8."""
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from apps.hr.models import Employee, Payroll
from apps.hr.models_extended import AttendanceRecord, PayrollSettings
from apps.hr.payroll_processing import apply_payroll_computations
from apps.hr.salary_payroll_utils import (
    amount_for_payroll_hours,
    display_hourly_rate,
    payroll_hourly_rate,
    payroll_hours_from_days,
)


class PayrollHourlyRateTest(SimpleTestCase):
    def setUp(self):
        self.settings = SimpleNamespace(working_days_in_month=30)

    def test_hourly_rate_is_salary_over_30_over_8(self):
        self.assertEqual(
            payroll_hourly_rate(D('11000.00'), self.settings).quantize(D('0.0001')),
            D('45.8333'),
        )
        self.assertEqual(display_hourly_rate(D('11000.00'), self.settings), D('45.83'))

    def test_full_absent_day_is_eight_hours(self):
        self.assertEqual(payroll_hours_from_days(D('1')), D('8.00'))
        self.assertEqual(payroll_hours_from_days(D('0.5')), D('4.00'))
        self.assertEqual(
            amount_for_payroll_hours(D('11000.00'), D('8'), self.settings),
            D('366.67'),
        )

    def test_twenty_five_absent_days_use_200_hours(self):
        hours = payroll_hours_from_days(D('25'))
        self.assertEqual(hours, D('200.00'))
        self.assertEqual(
            amount_for_payroll_hours(D('11000.00'), hours, self.settings),
            D('9166.67'),
        )


class PayrollNoAttendanceTest(TestCase):
    def test_no_attendance_record_makes_net_zero(self):
        PayrollSettings.objects.update_or_create(pk=1, defaults={'working_days_in_month': 30})
        emp = Employee.objects.create(
            employee_code='NA001',
            first_name='No',
            last_name='Attendance',
            email='no.attendance@example.com',
            basic_salary=D('11000.00'),
        )
        payroll = Payroll.objects.create(
            employee=emp,
            month=date(2026, 11, 1),
            basic_salary=D('11000.00'),
            status='draft',
        )
        apply_payroll_computations(payroll)
        payroll.refresh_from_db()
        self.assertEqual(payroll.deductions, D('11000.00'))
        self.assertEqual(payroll.net_salary, D('0.00'))
        line = payroll.deduction_lines.get()
        self.assertIn('No attendance recorded', line.label)
        self.assertIn('240.00 hrs', line.label)

    def test_attendance_keeps_hourly_absence_for_unmarked_days(self):
        PayrollSettings.objects.update_or_create(pk=1, defaults={'working_days_in_month': 30})
        emp = Employee.objects.create(
            employee_code='NA002',
            first_name='Partial',
            last_name='Attendance',
            email='partial.attendance@example.com',
            basic_salary=D('11000.00'),
        )
        AttendanceRecord.objects.create(employee=emp, date=date(2026, 11, 2), status='present')
        payroll = Payroll.objects.create(
            employee=emp,
            month=date(2026, 11, 1),
            basic_salary=D('11000.00'),
            status='draft',
        )
        apply_payroll_computations(payroll)
        payroll.refresh_from_db()
        self.assertGreater(payroll.net_salary, D('0.00'))
        self.assertTrue(payroll.deduction_lines.filter(label__startswith='Absent Deduction').exists())
