"""
Finance → Commission. Display-only salesman invoice paid and advance amounts.
"""
from __future__ import annotations

from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from apps.core.utils import PermissionChecker
from apps.crm.utils import salesperson_display_name
from apps.finance.commission_calc import (
    build_all_salesmen_commission,
    build_salesman_commission,
    commission_salesmen,
)
from apps.hr.models import Employee


def _can_view_commission(user) -> bool:
    if user.is_superuser:
        return True
    return PermissionChecker.has_permission(user, 'finance', 'view')


def _parse_month(value: str | None) -> date | None:
    raw = (value or '').strip()
    if not raw or raw.lower() == 'all':
        return None
    try:
        parts = raw.split('-')
        return date(int(parts[0]), int(parts[1]), 1)
    except (ValueError, IndexError):
        return None


def _commission_selection(request):
    month_first = _parse_month(request.GET.get('month'))
    employee_id = (request.GET.get('employee') or '').strip()
    show_all = employee_id.lower() == 'all'

    lookup_id = None if show_all or not employee_id else employee_id
    selected = None
    sales_staff = list(commission_salesmen())
    sales_ids = {emp.pk for emp in sales_staff}
    if lookup_id:
        selected = get_object_or_404(Employee, pk=lookup_id)
        if selected.pk not in sales_ids:
            selected = None
    if not show_all and selected is None and sales_staff:
        selected = sales_staff[0]
        show_all = False

    report = None
    report_rows = []
    totals = None
    if show_all:
        report_rows, totals = build_all_salesmen_commission(
            sales_staff, month_first=month_first
        )
    elif selected is not None:
        report = build_salesman_commission(selected, month_first=month_first)

    return {
        'month_first': month_first,
        'show_all': show_all,
        'selected': selected,
        'sales_staff': sales_staff,
        'report': report,
        'report_rows': report_rows,
        'totals': totals,
    }


@login_required
def commission_report(request):
    """Select a sales employee and show assigned invoice paid + advance amounts."""
    if not _can_view_commission(request.user):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    selection = _commission_selection(request)
    month_first = selection['month_first']
    selected = selection['selected']
    staff_options = [
        {'employee': emp, 'label': salesperson_display_name(emp)}
        for emp in selection['sales_staff']
    ]

    return render(
        request,
        'finance/commission_report.html',
        {
            'title': 'Commission',
            'month': month_first,
            'month_input': month_first.strftime('%Y-%m') if month_first else '',
            'sales_staff': staff_options,
            'selected_employee': selected,
            'selected_label': salesperson_display_name(selected) if selected else '',
            'show_all': selection['show_all'],
            'report': selection['report'],
            'report_rows': selection['report_rows'],
            'totals': selection['totals'],
        },
    )


@login_required
def commission_export(request):
    """Excel export of the current Commission filter."""
    if not _can_view_commission(request.user):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    from apps.finance.commission_export import export_all_salesmen_xlsx, export_salesman_xlsx

    selection = _commission_selection(request)
    month_first = selection['month_first']
    period = month_first.strftime('%Y-%m') if month_first else 'all-dates'

    if selection['show_all']:
        payload = export_all_salesmen_xlsx(
            selection['report_rows'],
            selection['totals'],
            month_first=month_first,
        )
        filename = f'commission_all_salesmen_{period}.xlsx'
    elif selection['report'] is not None:
        selected = selection['selected']
        payload = export_salesman_xlsx(
            selection['report'],
            month_first=month_first,
            salesman_label=salesperson_display_name(selected),
        )
        code = (selected.employee_code or f'emp-{selected.pk}').replace('/', '-')
        filename = f'commission_{code}_{period}.xlsx'
    else:
        messages.error(request, 'Select a salesman to export.')
        return redirect('finance:commission_report')

    response = HttpResponse(
        payload,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
