"""UAE gratuity uses salary-template total, with a 2,500 full-salary threshold."""
from datetime import date
from decimal import Decimal as D

from django.test import TestCase

from apps.hr.models import Employee
from apps.hr.models_extended import PayrollTemplate
from apps.hr.uae_gratuity import (
    WAGE_BASIS_BASIC,
    WAGE_BASIS_FULL_SALARY,
    calculate_monthly_gratuity_provision,
    calculate_uae_gratuity,
    employee_gratuity_salary_basis,
)


class UaeGratuitySalaryBasisTest(TestCase):
    def _employee(self, *, basic, allowances=None, template_basic=None, join=date(2023, 1, 1)):
        template = None
        if allowances is not None:
            template = PayrollTemplate.objects.create(
                name=f'Template {basic}-{allowances}',
                basic_salary=template_basic if template_basic is not None else D('0.00'),
                allowance_lines=[{'code': 'HOUSING', 'description': 'Housing', 'amount': str(allowances)}],
            )
        return Employee.objects.create(
            first_name='Grat',
            last_name='Test',
            email=f'grat-{basic}-{allowances}@example.com',
            basic_salary=basic,
            date_of_joining=join,
            location='uae',
            salary_template=template,
        )

    def test_total_at_or_below_2500_uses_full_salary(self):
        emp = self._employee(basic=D('1800.00'), allowances=D('700.00'))
        basis = employee_gratuity_salary_basis(emp)
        self.assertEqual(basis['total_salary'], D('2500.00'))
        self.assertEqual(basis['gratuity_salary'], D('2500.00'))
        self.assertEqual(basis['gratuity_salary_basis'], WAGE_BASIS_FULL_SALARY)

        result = calculate_uae_gratuity(emp, as_of_date=date(2026, 1, 1), termination_type='terminated')
        self.assertEqual(result['daily_rate'], D('83.33'))
        self.assertEqual(result['gratuity_salary'], D('2500.00'))

    def test_total_above_2500_uses_basic_salary(self):
        emp = self._employee(basic=D('2000.00'), allowances=D('800.00'))
        basis = employee_gratuity_salary_basis(emp)
        self.assertEqual(basis['total_salary'], D('2800.00'))
        self.assertEqual(basis['gratuity_salary'], D('2000.00'))
        self.assertEqual(basis['gratuity_salary_basis'], WAGE_BASIS_BASIC)

        result = calculate_uae_gratuity(emp, as_of_date=date(2026, 1, 1), termination_type='terminated')
        self.assertEqual(result['daily_rate'], D('66.67'))
        self.assertEqual(result['gratuity_salary'], D('2000.00'))

    def test_no_template_uses_basic_as_total_salary(self):
        emp = self._employee(basic=D('2500.00'))
        basis = employee_gratuity_salary_basis(emp)
        self.assertEqual(basis['allowances'], D('0.00'))
        self.assertEqual(basis['total_salary'], D('2500.00'))
        self.assertEqual(basis['gratuity_salary'], D('2500.00'))
        self.assertEqual(basis['gratuity_salary_basis'], WAGE_BASIS_FULL_SALARY)

    def test_monthly_provision_follows_same_wage(self):
        low = self._employee(basic=D('1800.00'), allowances=D('700.00'))
        high = self._employee(basic=D('2000.00'), allowances=D('800.00'))
        as_of = date(2026, 1, 1)
        self.assertEqual(
            calculate_monthly_gratuity_provision(low, as_of),
            D('145.83'),
        )
        self.assertEqual(
            calculate_monthly_gratuity_provision(high, as_of),
            D('116.67'),
        )
