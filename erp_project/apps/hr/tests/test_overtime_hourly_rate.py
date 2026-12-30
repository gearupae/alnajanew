"""Overtime hourly salary is monthly basic / 30 / 8."""
from decimal import Decimal as D

from django.test import SimpleTestCase

from apps.hr.overtime_payroll import basic_hourly_rate_uae
from apps.projects.labour_utils import implied_hourly_rate_from_basic


class OvertimeHourlyRateTest(SimpleTestCase):
    def test_hourly_rate_uses_30_days_and_8_hours(self):
        self.assertEqual(basic_hourly_rate_uae(D('5000.00')), D('20.8333'))
        self.assertEqual(implied_hourly_rate_from_basic(D('5000.00'), working_days=30), D('20.83'))

    def test_night_overtime_for_four_hours(self):
        hourly = basic_hourly_rate_uae(D('5000.00'))
        amount = (hourly * D('4') * D('1.50')).quantize(D('0.01'))
        self.assertEqual(amount, D('125.00'))
