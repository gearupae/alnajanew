"""Monthly employee commission lines added to draft payroll."""
from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Sum

from apps.hr.models_extended import PayrollAllowanceLine
from apps.hr.payroll_deductions import get_or_create_draft_payroll


def total_commission_amount(payroll) -> Decimal:
    t = (
        PayrollAllowanceLine.objects.filter(
            payroll=payroll,
            code=PayrollAllowanceLine.CODE_COMMISSION,
        ).aggregate(s=Sum('amount'))['s']
        or Decimal('0')
    )
    return t.quantize(Decimal('0.01'))


def add_commission_for_employee_month(*, employee, month_first, amount: Decimal, description: str = ''):
    from apps.hr.salary_payroll_utils import (
        ensure_payroll_allowances_from_employee_template,
        refresh_payroll_gross_and_allowances,
    )

    payroll = get_or_create_draft_payroll(employee, month_first)
    if payroll.status != 'draft':
        raise ValidationError(
            f'Payroll for {employee.full_name} ({month_first.strftime("%B %Y")}) is already {payroll.status}.'
        )
    amt = (amount or Decimal('0')).quantize(Decimal('0.01'))
    if amt <= 0:
        raise ValidationError('Commission amount must be greater than zero.')

    ensure_payroll_allowances_from_employee_template(payroll, employee)
    PayrollAllowanceLine.objects.create(
        payroll=payroll,
        code=PayrollAllowanceLine.CODE_COMMISSION,
        description=(description or '').strip()[:200] or f'Commission {month_first.strftime("%B %Y")}',
        amount=amt,
        is_taxable=False,
        source=PayrollAllowanceLine.SOURCE_MANUAL,
    )
    refresh_payroll_gross_and_allowances(payroll)
    return payroll


def delete_commission_line(line) -> None:
    from apps.hr.salary_payroll_utils import refresh_payroll_gross_and_allowances

    payroll = line.payroll
    if payroll.status != 'draft':
        raise ValidationError('Cannot remove commission from a processed or paid payroll.')
    if line.code != PayrollAllowanceLine.CODE_COMMISSION:
        raise ValidationError('This payroll line is not a commission.')
    line.delete()
    refresh_payroll_gross_and_allowances(payroll)
