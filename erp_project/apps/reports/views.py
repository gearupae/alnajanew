from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.core.utils import PermissionChecker

from apps.projects.models import Project

from .lead_report import build_lead_report
from .project_report_customer import build_project_report_customer, project_choices_for_report as customer_project_choices
from .project_report_period import build_project_report_period
from .project_report_internal import build_project_report_internal, project_choices_for_report
from .sales_report import build_sales_report


def _reports_permission(request):
    return request.user.is_superuser or PermissionChecker.has_permission(
        request.user, 'reports', 'view'
    )


def _default_period():
    today = timezone.localdate()
    start = today.replace(day=1)
    return start, today


def _parse_period(request):
    start, end = _default_period()
    start_raw = (request.GET.get('start_date') or '').strip()
    end_raw = (request.GET.get('end_date') or '').strip()
    try:
        if start_raw:
            start = date.fromisoformat(start_raw)
        if end_raw:
            end = date.fromisoformat(end_raw)
    except ValueError:
        pass
    if start > end:
        start, end = end, start
    return start, end


@login_required
def reports_index(request):
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    return render(request, 'reports/index.html', {'report_count': 8})


@login_required
def lead_report(request):
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    start_date, end_date = _parse_period(request)
    stage = (request.GET.get('stage') or '').strip()
    salesperson = (request.GET.get('salesperson') or '').strip()
    lead_status = (request.GET.get('status') or '').strip()

    context = build_lead_report(
        start_date=start_date,
        end_date=end_date,
        stage=stage,
        salesperson=salesperson,
        lead_status=lead_status,
        user=request.user,
    )
    context['title'] = 'Lead Report'
    return render(request, 'reports/lead_report.html', context)


@login_required
def sales_report(request):
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    start_date, end_date = _parse_period(request)
    salesperson = (request.GET.get('salesperson') or '').strip()
    context = build_sales_report(
        start_date=start_date,
        end_date=end_date,
        salesperson=salesperson,
    )
    context['title'] = 'Sales Report'
    return render(request, 'reports/sales_report.html', context)


@login_required
def cheque_register(request):
    """Tracking register of every cheque — finance payments plus customer and
    vendor advances received/paid by cheque."""
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    from decimal import Decimal
    from django.urls import reverse
    from apps.finance.models import Payment
    from apps.advances.models import CustomerAdvance, VendorAdvance
    from apps.purchase.models import ExpenseClaim

    ptype = (request.GET.get('type') or '').strip()
    search = (request.GET.get('search') or '').strip().lower()

    rows = []

    def _matches(number, bank, party):
        if not search:
            return True
        return any(
            search in (v or '').lower() for v in (number, bank, party)
        )

    # 1) Finance payments made/received by cheque
    for p in (Payment.objects.filter(is_active=True, payment_method='cheque')
              .select_related('bank_account')):
        party = p.party_display_name
        if not _matches(p.cheque_number, p.cheque_bank, party):
            continue
        rows.append({
            'source': 'Payment',
            'cheque_number': p.cheque_number,
            'cheque_bank': p.cheque_bank,
            'cheque_date': p.cheque_date,
            'type': p.payment_type,  # received / made
            'party': party,
            'ref': p.payment_number,
            'url': reverse('finance:payment_detail', args=[p.pk]),
            'status': p.get_status_display(),
            'amount': p.amount or Decimal('0'),
        })

    # 2) Customer advances received by cheque
    for a in (CustomerAdvance.objects.filter(is_active=True, payment_method='cheque')
              .select_related('customer')):
        party = (a.customer.display_name or a.customer.name
                 or a.customer.customer_number)
        if not _matches(a.cheque_number, a.cheque_bank, party):
            continue
        rows.append({
            'source': 'Customer Advance',
            'cheque_number': a.cheque_number,
            'cheque_bank': a.cheque_bank,
            'cheque_date': a.cheque_date,
            'type': 'received',
            'party': party,
            'ref': a.advance_number,
            'url': reverse('advances:customer_advance_detail', args=[a.pk]),
            'status': a.get_status_display(),
            'amount': a.total_amount or Decimal('0'),
        })

    # 3) Vendor advances paid by cheque
    for a in (VendorAdvance.objects.filter(is_active=True, payment_method='cheque')
              .select_related('vendor')):
        party = a.vendor.name or a.vendor.vendor_number
        if not _matches(a.cheque_number, a.cheque_bank, party):
            continue
        rows.append({
            'source': 'Vendor Advance',
            'cheque_number': a.cheque_number,
            'cheque_bank': a.cheque_bank,
            'cheque_date': a.cheque_date,
            'type': 'made',
            'party': party,
            'ref': a.advance_number,
            'url': reverse('advances:vendor_advance_detail', args=[a.pk]),
            'status': a.get_status_display(),
            'amount': a.amount or Decimal('0'),
        })

    # 4) Expense claims paid by cheque
    for c in (ExpenseClaim.objects.filter(is_active=True, status='paid')
              .exclude(cheque_number='')
              .select_related('employee', 'paid_from_bank')):
        party = c.employee.get_full_name() or c.employee.get_username()
        if not _matches(c.cheque_number, c.cheque_bank, party):
            continue
        rows.append({
            'source': 'Expense Claim',
            'cheque_number': c.cheque_number,
            'cheque_bank': c.cheque_bank,
            'cheque_date': c.cheque_date,
            'type': 'made',
            'party': party,
            'ref': c.claim_number,
            'url': reverse('purchase:expenseclaim_detail', args=[c.pk]),
            'status': c.get_status_display(),
            'amount': c.total_amount or Decimal('0'),
        })

    if ptype in ('received', 'made'):
        rows = [r for r in rows if r['type'] == ptype]

    # Newest cheque first; rows without a cheque date sort last.
    from datetime import date as _date
    rows.sort(key=lambda r: r['cheque_date'] or _date.min, reverse=True)

    total_received = sum((r['amount'] for r in rows if r['type'] == 'received'), Decimal('0'))
    total_made = sum((r['amount'] for r in rows if r['type'] == 'made'), Decimal('0'))

    context = {
        'title': 'Cheque Register',
        'rows': rows,
        'total_received': total_received,
        'total_made': total_made,
        'type_filter': ptype,
        'search': request.GET.get('search', ''),
    }
    return render(request, 'reports/cheque_register.html', context)


@login_required
def project_report_internal(request):
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    project = None
    project_pk = (request.GET.get('project') or '').strip()
    if project_pk:
        try:
            project = Project.objects.filter(is_active=True).select_related(
                'customer', 'manager'
            ).get(pk=int(project_pk))
        except (TypeError, ValueError, Project.DoesNotExist):
            messages.error(request, 'Project not found.')
            project = None

    context = {
        'title': 'Project Profit and Loss Report',
        'project_choices': project_choices_for_report(),
        'selected_project_id': project.pk if project else '',
        'report': None,
    }
    if project:
        context['report'] = build_project_report_internal(project=project, user=request.user)
    return render(request, 'reports/project_report_internal.html', context)


@login_required
def project_report_customer(request):
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    project = None
    project_pk = (request.GET.get('project') or '').strip()
    if project_pk:
        try:
            project = (
                Project.objects.filter(is_active=True)
                .select_related('customer', 'manager', 'manager__employee_profile')
                .prefetch_related(
                    'members__employee_profile',
                    'members__employee_profile__designation',
                    'members__employee_profile__department',
                    'technicians__employee_profile',
                    'technicians__employee_profile__designation',
                    'technicians__employee_profile__department',
                )
                .get(pk=int(project_pk))
            )
        except (TypeError, ValueError, Project.DoesNotExist):
            messages.error(request, 'Project not found.')
            project = None

    context = {
        'title': 'Customer Progress Report',
        'project_choices': customer_project_choices(),
        'selected_project_id': project.pk if project else '',
        'report': None,
    }
    if project:
        context['report'] = build_project_report_customer(project=project)
    return render(request, 'reports/project_report_customer.html', context)


@login_required
def project_report_period(request):
    if not _reports_permission(request):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    start_date, end_date = _parse_period(request)
    group_by = (request.GET.get('group_by') or '').strip()
    status = (request.GET.get('status') or '').strip()
    salesman = (request.GET.get('salesman') or '').strip()
    site_engineer = (request.GET.get('site_engineer') or '').strip()
    operation_manager = (request.GET.get('operation_manager') or '').strip()

    context = build_project_report_period(
        start_date=start_date,
        end_date=end_date,
        group_by=group_by,
        status=status,
        salesman=salesman,
        site_engineer=site_engineer,
        operation_manager=operation_manager,
    )
    context['title'] = 'Period Wise Report'
    return render(request, 'reports/project_report_period.html', context)
