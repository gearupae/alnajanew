"""
Salesman commission amounts — DISPLAY ONLY.

Collects invoice paid amounts and customer advances for each sales employee
from the same records shown on the customer Invoices and Customer Advances
sections. Assignment comes from the lead/customer Assigned salesman.

Does not post journals, payroll, or commission payouts.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Q, Sum

MONEY = Decimal('0.01')
ZERO = Decimal('0.00')

# Commission uses collected invoice payments only. Draft, cancelled, rejected,
# and unpaid invoices (including approved with paid amount 0) are excluded.
INVOICE_EXCLUDED_STATUSES = ('draft', 'cancelled', 'rejected')


def _q(value) -> Decimal:
    return (value or ZERO).quantize(MONEY, rounding=ROUND_HALF_UP)


def month_bounds(month_first: date | None) -> tuple[date | None, date | None]:
    if not month_first:
        return None, None
    last = monthrange(month_first.year, month_first.month)[1]
    return month_first, date(month_first.year, month_first.month, last)


def commission_salesmen(*, include_employee_id=None):
    """Salesmen only: Sales department / salesman designation."""
    from apps.crm.utils import _sales_employee_base_filter
    from apps.hr.models import Employee

    qs = _sales_employee_base_filter()
    if include_employee_id:
        qs = Employee.objects.filter(
            Q(pk__in=_sales_employee_base_filter().values('pk')) | Q(pk=include_employee_id)
        )
    return qs.select_related('department', 'designation').order_by(
        'first_name', 'last_name', 'employee_code'
    )


def _assigned_customer_ids(employee) -> list[int]:
    from apps.crm.models import Customer

    return list(
        Customer.objects.filter(assigned_salesperson=employee).values_list('id', flat=True)
    )


def invoices_for_salesman(employee, *, start=None, end=None):
    from apps.sales.models import Invoice

    customer_ids = _assigned_customer_ids(employee)
    qs = (
        Invoice.objects.filter(
            customer_id__in=customer_ids,
            is_active=True,
            paid_amount__gt=ZERO,
        )
        .exclude(status__in=INVOICE_EXCLUDED_STATUSES)
        .select_related('customer', 'estimate')
        .order_by('-invoice_date', '-pk')
    )
    if start:
        qs = qs.filter(invoice_date__gte=start)
    if end:
        qs = qs.filter(invoice_date__lte=end)
    return qs


def advances_for_salesman(employee, *, start=None, end=None):
    from apps.advances.models import CustomerAdvance

    customer_ids = _assigned_customer_ids(employee)
    qs = (
        CustomerAdvance.objects.filter(
            customer_id__in=customer_ids,
            is_active=True,
            status='posted',
        )
        .select_related('customer', 'project')
        .order_by('-date', '-pk')
    )
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    return qs


def build_salesman_commission(employee, *, month_first=None) -> dict:
    """Invoice paid + posted advances for one salesman's assigned customers."""
    start, end = month_bounds(month_first)
    invoices = list(invoices_for_salesman(employee, start=start, end=end))
    advances = list(advances_for_salesman(employee, start=start, end=end))

    invoice_total = _q(sum((inv.total_amount or ZERO) for inv in invoices))
    invoice_paid = _q(sum((inv.paid_amount or ZERO) for inv in invoices))
    invoice_balance = _q(sum((inv.balance or ZERO) for inv in invoices))
    advance_amount = _q(sum((adv.amount or ZERO) for adv in advances))
    advance_vat = _q(sum((adv.vat_amount or ZERO) for adv in advances))
    advance_total = _q(sum((adv.total_amount or ZERO) for adv in advances))
    advance_applied = _q(sum((adv.applied_amount or ZERO) for adv in advances))
    combined = _q(invoice_paid + advance_total)

    return {
        'employee': employee,
        'invoices': invoices,
        'advances': advances,
        'invoice_count': len(invoices),
        'advance_count': len(advances),
        'invoice_total': invoice_total,
        'invoice_paid': invoice_paid,
        'invoice_balance': invoice_balance,
        'advance_amount': advance_amount,
        'advance_vat': advance_vat,
        'advance_total': advance_total,
        'advance_applied': advance_applied,
        'combined_total': combined,
    }


def build_all_salesmen_commission(employees, *, month_first=None) -> tuple[list[dict], dict]:
    rows = [build_salesman_commission(emp, month_first=month_first) for emp in employees]
    totals = {
        'invoice_total': _q(sum((row['invoice_total'] for row in rows), ZERO)),
        'invoice_paid': _q(sum((row['invoice_paid'] for row in rows), ZERO)),
        'advance_total': _q(sum((row['advance_total'] for row in rows), ZERO)),
        'combined_total': _q(sum((row['combined_total'] for row in rows), ZERO)),
        'invoice_count': sum(row['invoice_count'] for row in rows),
        'advance_count': sum(row['advance_count'] for row in rows),
    }
    return rows, totals


def salesman_paid_and_advance_totals(employee, *, month_first=None) -> dict:
    """Lightweight totals used by tests and the summary table."""
    start, end = month_bounds(month_first)
    invoices = invoices_for_salesman(employee, start=start, end=end)
    advances = advances_for_salesman(employee, start=start, end=end)
    invoice_paid = _q(invoices.aggregate(s=Sum('paid_amount'))['s'])
    advance_total = _q(advances.aggregate(s=Sum('total_amount'))['s'])
    return {
        'invoice_paid': invoice_paid,
        'advance_total': advance_total,
        'combined_total': _q(invoice_paid + advance_total),
    }
