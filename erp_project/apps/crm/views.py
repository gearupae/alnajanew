"""
CRM Views - Customer/Lead Management
"""
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.views.generic import ListView, CreateView, UpdateView, DeleteView, DetailView
from django.urls import reverse_lazy
from datetime import date

from django.http import HttpResponse, JsonResponse, HttpResponseNotAllowed
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from django.db.models import Q, Count
import json

from .models import Customer, CustomerPublicUpload, CrmLeadKanbanStage, CrmOpportunityUpdate
from .forms import CustomerForm
from apps.core.visibility import crm_show_my_leads_label, filter_customers_for_user
from .utils import (
    annotate_latest_estimate_value,
    CRM_KANBAN_UNASSIGNED_THEME,
    CRM_KANBAN_WON_THEME,
    CRM_KANBAN_CUSTOMERS_THEME,
    CRM_KANBAN_STAGE_THEMES,
    kanban_theme_style,
    customer_lookup_payload,
    find_customer_for_lookup,
    find_customer_contact_duplicate,
    get_crm_project_queryset,
    get_sales_employee_queryset,
    project_choice_label,
    get_sales_employee_for_user,
    salesperson_display_name,
    user_can_access_customer,
)
from .activity import get_customer_activity_feed
from .customer_soa import build_customer_soa
from apps.core.mixins import PermissionRequiredMixin, CreatePermissionMixin, UpdatePermissionMixin, DeletePermissionMixin
from apps.core.utils import PermissionChecker
from apps.settings_app.models import AuditLog
from apps.core.middleware import get_current_request


def log_action(user, action, model, record_id, changes=None):
    """Log an action to the audit log."""
    request = get_current_request()
    ip_address = None
    if request:
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip_address = x_forwarded_for.split(',')[0]
        else:
            ip_address = request.META.get('REMOTE_ADDR')
    
    AuditLog.objects.create(
        user=user,
        action=action,
        model=model,
        record_id=str(record_id),
        changes=changes or {},
        ip_address=ip_address
    )


def parse_customer_date_range(params):
    """Return (date_from, date_to) from a single date_range field or legacy params."""
    date_from = (params.get('date_from') or '').strip()
    date_to = (params.get('date_to') or '').strip()
    date_range = (params.get('date_range') or '').strip()

    if date_range:
        if ' to ' in date_range:
            start, _, end = date_range.partition(' to ')
            date_from = start.strip()
            date_to = end.strip()
        else:
            date_from = date_range
            date_to = ''

    return date_from, date_to


def customer_date_range_display(params):
    """Display value for the combined date range filter input."""
    date_range = (params.get('date_range') or '').strip()
    if date_range:
        return date_range
    date_from, date_to = parse_customer_date_range(params)
    if date_from and date_to:
        return f'{date_from} to {date_to}'
    return date_from


def apply_customer_list_filters(queryset, params, *, apply_type=True):
    """Apply list/board GET filters to a customer queryset."""
    search = (params.get('search') or '').strip()
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search)
            | Q(company__icontains=search)
            | Q(email__icontains=search)
            | Q(phone__icontains=search)
            | Q(customer_number__icontains=search)
            | Q(trn__icontains=search)
            | Q(website__icontains=search)
            | Q(job_type__icontains=search)
        )

    customer_pk = (params.get('customer') or '').strip()
    if customer_pk.isdigit():
        queryset = queryset.filter(pk=int(customer_pk))

    customer_type = params.get('type')
    if apply_type and customer_type:
        queryset = queryset.filter(customer_type=customer_type)

    status = params.get('status')
    if status:
        queryset = queryset.filter(status=status)

    salesman = (params.get('salesman') or '').strip()
    if salesman:
        try:
            queryset = queryset.filter(assigned_salesperson_id=int(salesman))
        except (TypeError, ValueError):
            pass

    date_from, date_to = parse_customer_date_range(params)
    if date_from:
        queryset = queryset.filter(created_at__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(created_at__date__lte=date_to)

    compliance = (params.get('compliance') or '').strip()
    if compliance == 'missing_vat':
        # Same rule as customer_activation_blocking_labels, so the list matches the card count.
        queryset = queryset.filter(
            customer_type='customer', business_segment__iexact='b2b',
        ).filter(
            Q(trn='') | Q(trn__isnull=True) | Q(trn_document='') | Q(trn_document__isnull=True)
            | Q(trade_license_number='') | Q(trade_license_number__isnull=True)
            | Q(trade_license_document='') | Q(trade_license_document__isnull=True)
        )

    return queryset


CUSTOMER_LIST_SORT_FIELDS = {
    'number': 'customer_number',
    'company': 'company',
    'name': 'name',
    'email': 'email',
    'phone': 'phone',
    'type': 'customer_type',
    'status': 'status',
    'salesman': 'assigned_salesperson__first_name',
}


def _customer_list_default_sort_key():
    return 'number'


def _parse_customer_list_sort(request_get):
    default = _customer_list_default_sort_key()
    sort_key = (request_get.get('sort') or default).strip()
    if sort_key not in CUSTOMER_LIST_SORT_FIELDS:
        sort_key = default
    order = (request_get.get('order') or 'desc').lower()
    if order not in ('asc', 'desc'):
        order = 'desc'
    return sort_key, order


def _customer_list_sort_querystring(request_get, field):
    """Next sort state for list links (toggles asc/desc on same column, drops page)."""
    params = request_get.copy()
    params.pop('page', None)
    params.pop('partial', None)
    default_sort = _customer_list_default_sort_key()
    if field not in CUSTOMER_LIST_SORT_FIELDS:
        field = default_sort
    current = params.get('sort') or default_sort
    if current not in CUSTOMER_LIST_SORT_FIELDS:
        current = default_sort
    order = (params.get('order') or 'desc').lower()
    if order not in ('asc', 'desc'):
        order = 'desc'
    if current == field:
        params['sort'] = field
        params['order'] = 'asc' if order == 'desc' else 'desc'
    else:
        params['sort'] = field
        params['order'] = 'asc'
    return params.urlencode()


def _customer_list_ordering(request_get):
    sort_key, order = _parse_customer_list_sort(request_get)
    field = CUSTOMER_LIST_SORT_FIELDS[sort_key]
    prefix = '' if order == 'asc' else '-'
    ordering = [f'{prefix}{field}']
    if sort_key == 'salesman':
        ordering.append(f'{prefix}assigned_salesperson__last_name')
    ordering.append(f'{prefix}pk')
    return ordering


class CustomerListView(PermissionRequiredMixin, ListView):
    """List all customers with inline create form."""
    model = Customer
    template_name = 'crm/customer_list.html'
    context_object_name = 'customers'
    module_name = 'crm'
    permission_type = 'view'
    paginate_by = 25

    def _filtered_customers_queryset(self):
        return apply_customer_list_filters(
            filter_customers_for_user(
                Customer.objects.select_related('assigned_salesperson', 'lead_kanban_stage'),
                self.request.user,
            ),
            self.request.GET,
        ).order_by(*_customer_list_ordering(self.request.GET))

    def get_paginate_by(self, queryset):
        if self.request.GET.get('show_all') == '1':
            return None
        return self.paginate_by

    def _selected_filter_customer(self):
        raw = (self.request.GET.get('customer') or '').strip()
        if not raw.isdigit():
            return None
        return filter_customers_for_user(
            Customer.objects.filter(pk=int(raw)), self.request.user,
        ).first()

    def _customer_list_filter_summary(self):
        parts = []
        search = (self.request.GET.get('search') or '').strip()
        if search:
            parts.append(f'Search: {search}')
        customer_type = (self.request.GET.get('type') or '').strip()
        if customer_type:
            parts.append(f'Type: {customer_type}')
        status = (self.request.GET.get('status') or '').strip()
        if status:
            parts.append(f'Status: {status}')
        compliance = (self.request.GET.get('compliance') or '').strip()
        if compliance == 'missing_vat':
            parts.append('Missing VAT / docs')
        customer = self._selected_filter_customer()
        if customer:
            parts.append(f'Customer: {customer.picker_option_label}')
        salesman = (self.request.GET.get('salesman') or '').strip()
        if salesman:
            for employee in get_sales_employee_queryset():
                if str(employee.pk) == salesman:
                    parts.append(f'Salesman: {salesperson_display_name(employee)}')
                    break
        period = customer_date_range_display(self.request.GET)
        if period:
            parts.append(f'Period: {period}')
        return '; '.join(parts)

    def _customer_list_export_response(self, export_fmt):
        from .customer_list_export import (
            customer_export_row,
            export_customer_list_pdf,
            export_customer_list_xlsx,
        )

        customers = list(self._filtered_customers_queryset())
        rows = [customer_export_row(c) for c in customers]
        generated_by = self.request.user.get_full_name() or self.request.user.username
        title = 'My Leads & Customers' if crm_show_my_leads_label(self.request.user) else 'Customers'
        filters_text = self._customer_list_filter_summary()
        stamp = date.today().strftime('%Y%m%d')

        if export_fmt == 'pdf':
            payload = export_customer_list_pdf(
                rows,
                title=title,
                filters_text=filters_text,
                generated_by=generated_by,
            )
            response = HttpResponse(payload, content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="customers_{stamp}.pdf"'
            return response

        payload = export_customer_list_xlsx(
            rows,
            title=title,
            filters_text=filters_text,
            generated_by=generated_by,
        )
        response = HttpResponse(
            payload,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="customers_{stamp}.xlsx"'
        return response

    def get(self, request, *args, **kwargs):
        export_fmt = (request.GET.get('export') or '').strip().lower()
        if export_fmt in ('pdf', 'xlsx', 'excel'):
            if export_fmt == 'excel':
                export_fmt = 'xlsx'
            return self._customer_list_export_response(export_fmt)
        if request.GET.get('partial') == 'rows':
            self.object_list = self.get_queryset()
            context = self.get_context_data()
            page_obj = context['page_obj']
            html = render_to_string('crm/_customer_list_rows.html', context, request=request)
            return JsonResponse({
                'html': html,
                'has_next': page_obj.has_next(),
                'next_page': page_obj.next_page_number() if page_obj.has_next() else None,
                'page': page_obj.number,
                'num_pages': page_obj.paginator.num_pages,
                'loaded_count': len(context['customers']),
                'total_count': page_obj.paginator.count,
            })
        return super().get(request, *args, **kwargs)
    
    def get_queryset(self):
        return self._filtered_customers_queryset()
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        list_params = self.request.GET.copy()
        for key in ('partial', 'page', 'export'):
            list_params.pop(key, None)
        export_params = list_params.copy()
        show_all_params = list_params.copy()
        show_all_params.pop('show_all', None)
        context['customer_show_all'] = self.request.GET.get('show_all') == '1'
        context['customer_export_query'] = export_params.urlencode()
        context['customer_paged_query'] = show_all_params.urlencode()
        show_all_toggle = list_params.copy()
        if context['customer_show_all']:
            show_all_toggle.pop('show_all', None)
        else:
            show_all_toggle['show_all'] = '1'
        context['customer_show_all_query'] = show_all_toggle.urlencode()
        sales_rep_only = crm_show_my_leads_label(user)
        context['crm_sales_rep_only'] = sales_rep_only
        context['title'] = 'My Leads & Customers' if sales_rep_only else 'Customers'
        context['form'] = CustomerForm(
            projects_queryset=get_crm_project_queryset(self.request.user),
            user=user,
            compact=True,
        )
        context['salesman_choices'] = get_sales_employee_queryset()
        context['salesman_choice_options'] = [
            {'id': e.pk, 'label': salesperson_display_name(e)}
            for e in context['salesman_choices']
        ]
        default_emp = get_sales_employee_for_user(user)
        context['default_assigned_salesperson_id'] = default_emp.pk if default_emp else None
        context['show_assign_salesman'] = True
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'crm', 'create'
        )
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'crm', 'edit'
        )
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'crm', 'delete'
        )
        
        # Summary stats (scoped for sales reps)
        customers = filter_customers_for_user(Customer.objects.all(), user)
        context['total_customers'] = customers.count()
        from .customer_compliance import customer_activation_blocking_labels

        context['active_customers'] = customers.filter(
            status='active', is_active=True,
        ).count()
        context['total_leads'] = customers.filter(customer_type='lead').count()
        context['prospects'] = customers.filter(status='prospect').count()
        context['customers_missing_activation'] = sum(
            1
            for c in customers.filter(customer_type='customer').iterator()
            if customer_activation_blocking_labels(c)
        )
        context['filter_customer'] = self._selected_filter_customer()
        compliance_params = self.request.GET.copy()
        for key in ('partial', 'page', 'export'):
            compliance_params.pop(key, None)
        context['missing_docs_active'] = compliance_params.get('compliance') == 'missing_vat'
        if context['missing_docs_active']:
            compliance_params.pop('compliance', None)
        else:
            # Start from a clean filter so the list matches the number on the card.
            show_all = compliance_params.get('show_all') == '1'
            compliance_params.clear()
            compliance_params['compliance'] = 'missing_vat'
            if show_all:
                compliance_params['show_all'] = '1'
        context['missing_docs_query'] = compliance_params.urlencode()
        context['project_choices'] = get_crm_project_queryset(self.request.user)
        context['crm_customer_type_choices'] = Customer.CUSTOMER_TYPE_CHOICES
        context['crm_status_choices'] = Customer.STATUS_CHOICES
        context['crm_filter_date_range'] = customer_date_range_display(self.request.GET)
        sort_key, order_dir = _parse_customer_list_sort(self.request.GET)
        context['sort_field'] = sort_key
        context['sort_order'] = order_dir
        context['sort_links'] = {
            key: _customer_list_sort_querystring(self.request.GET, key)
            for key in CUSTOMER_LIST_SORT_FIELDS
        }
        return_params = self.request.GET.copy()
        return_params.pop('partial', None)
        return_params.pop('page', None)
        query = return_params.urlencode()
        context['customer_list_return_url'] = self.request.path + (f'?{query}' if query else '')

        # Kanban board (leads pipeline + fixed customers column)
        board_stages = list(
            CrmLeadKanbanStage.objects.filter(
                is_active=True,
                converts_to_customer=False,
            ).order_by('sort_order', 'id')
        )
        context['crm_kanban_stages'] = board_stages
        context['crm_kanban_won_stage'] = (
            CrmLeadKanbanStage.objects.filter(
                is_active=True,
                converts_to_customer=True,
            ).first()
        )
        board_leads = annotate_latest_estimate_value(
            apply_customer_list_filters(
                filter_customers_for_user(
                    Customer.objects.filter(customer_type='lead', is_active=True)
                    .select_related('lead_kanban_stage', 'assigned_salesperson'),
                    user,
                ),
                self.request.GET,
                apply_type=False,
            )
        ).order_by('customer_number')
        leads_by_stage = {s.id: [] for s in board_stages}
        unassigned = []
        for lead in board_leads:
            sid = lead.lead_kanban_stage_id
            if sid and sid in leads_by_stage:
                leads_by_stage[sid].append(lead)
            else:
                unassigned.append(lead)
        context['kanban_lead_columns'] = [
            {
                'stage': s,
                'leads': leads_by_stage[s.id],
                'theme_style': kanban_theme_style(
                    CRM_KANBAN_STAGE_THEMES[i % len(CRM_KANBAN_STAGE_THEMES)]
                ),
            }
            for i, s in enumerate(board_stages)
        ]
        context['kanban_leads_unassigned'] = unassigned
        context['kanban_unassigned_style'] = kanban_theme_style(CRM_KANBAN_UNASSIGNED_THEME)
        context['kanban_won_style'] = kanban_theme_style(CRM_KANBAN_WON_THEME)
        context['kanban_customers_style'] = kanban_theme_style(CRM_KANBAN_CUSTOMERS_THEME)
        context['crm_show_customers_column'] = True
        context['kanban_customers'] = list(
            annotate_latest_estimate_value(
                apply_customer_list_filters(
                    filter_customers_for_user(
                        Customer.objects.filter(customer_type='customer', is_active=True)
                        .select_related('assigned_salesperson'),
                        user,
                    ),
                    self.request.GET,
                    apply_type=False,
                )
            ).order_by('name', 'customer_number')[:400]
        )
        context['can_configure_kanban'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'settings', 'edit')
        )

        return context

    def post(self, request, *args, **kwargs):
        """Handle inline form submission."""
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'crm', 'create')):
            messages.error(request, 'You do not have permission to create customers.')
            return redirect('crm:customer_list')

        form = CustomerForm(
            request.POST,
            request.FILES,
            projects_queryset=get_crm_project_queryset(request.user),
            user=request.user,
            compact=True,
        )
        if form.is_valid():
            customer = form.save()
            log_action(request.user, 'create', 'Customer', customer.id, {
                'name': customer.name,
                'customer_number': customer.customer_number
            })
            messages.success(request, f'Customer {customer.name} created successfully.')
            skipped = getattr(form, '_activation_skipped_reason', None)
            if skipped:
                messages.warning(request, skipped)
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')

        return redirect('crm:customer_list')


@login_required
@login_required
def customer_picker_search(request):
    """JSON search for customer Select2 pickers (estimates, invoices, etc.)."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'view')
        or PermissionChecker.has_permission(request.user, 'sales', 'view')
        or PermissionChecker.has_permission(request.user, 'sales', 'create')
        or PermissionChecker.has_permission(request.user, 'finance', 'view')
        or PermissionChecker.has_permission(request.user, 'finance', 'create')
        or PermissionChecker.has_permission(request.user, 'projects', 'view')
        or PermissionChecker.has_permission(request.user, 'projects', 'create')
    ):
        return JsonResponse({'results': []}, status=403)

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    selected_raw = (request.GET.get('selected') or '').strip()
    selected_ids = [int(x) for x in selected_raw.split(',') if x.isdigit()]

    # scope=all: every customer the user can see (list filters).
    # scope=documents: project / invoice pickers; customers missing documents are
    # listed but disabled, with the reason, instead of silently disappearing.
    scope = (request.GET.get('scope') or '').strip()

    base_qs = Customer.objects.all()
    if scope not in ('all', 'documents'):
        base_qs = base_qs.filter(is_active=True).exclude(status='inactive')
    qs = filter_customers_for_user(base_qs, request.user).select_related('assigned_salesperson').order_by('-customer_number')

    if q:
        qs = qs.filter(
            Q(customer_number__icontains=q)
            | Q(name__icontains=q)
            | Q(company__icontains=q)
            | Q(email__icontains=q)
            | Q(phone__icontains=q)
        )

    results = []
    seen = set()
    if selected_ids:
        for customer in Customer.objects.filter(pk__in=selected_ids).select_related('assigned_salesperson'):
            results.append({
                'id': customer.pk,
                'text': customer.picker_option_label,
                'salesman': customer.assigned_salesman_label,
            })
            seen.add(customer.pk)

    from .customer_compliance import (
        customer_is_selectable_for_projects,
        project_conversion_compliance_missing_labels,
    )

    for customer in qs[:50]:
        if customer.pk in seen:
            continue
        if scope == 'all':
            results.append({
                'id': customer.pk,
                'text': customer.picker_option_label,
                'salesman': customer.assigned_salesman_label,
            })
            seen.add(customer.pk)
            continue
        if scope == 'documents':
            missing = project_conversion_compliance_missing_labels(customer)
            if missing:
                results.append({
                    'id': customer.pk,
                    'text': f'{customer.picker_option_label} (missing: {", ".join(missing)})',
                    'disabled': True,
                    'salesman': customer.assigned_salesman_label,
                })
                seen.add(customer.pk)
                continue
            if not customer_is_selectable_for_projects(customer):
                results.append({
                    'id': customer.pk,
                    'text': f'{customer.picker_option_label} (inactive)',
                    'disabled': True,
                    'salesman': customer.assigned_salesman_label,
                })
                seen.add(customer.pk)
                continue
        if not customer_is_selectable_for_projects(customer):
            continue
        results.append({
            'id': customer.pk,
            'text': customer.picker_option_label,
            'salesman': customer.assigned_salesman_label,
        })
        seen.add(customer.pk)

    return JsonResponse({'results': results})


@login_required
def sales_employee_picker_search(request):
    """JSON search for CRM assigned salesman Select2 pickers."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'view')
        or PermissionChecker.has_permission(request.user, 'crm', 'create')
        or PermissionChecker.has_permission(request.user, 'crm', 'edit')
    ):
        return JsonResponse({'results': []}, status=403)

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    selected_raw = (request.GET.get('selected') or '').strip()
    selected_ids = [int(x) for x in selected_raw.split(',') if x.isdigit()]

    qs = get_sales_employee_queryset().order_by('first_name', 'last_name', 'employee_code')
    if q:
        qs = qs.filter(
            Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(employee_code__icontains=q)
        )

    results = []
    seen = set()
    if selected_ids:
        from apps.hr.models import Employee

        for employee in Employee.objects.filter(pk__in=selected_ids):
            results.append({'id': employee.pk, 'text': salesperson_display_name(employee)})
            seen.add(employee.pk)

    for employee in qs[:50]:
        if employee.pk in seen:
            continue
        results.append({'id': employee.pk, 'text': salesperson_display_name(employee)})
        seen.add(employee.pk)

    return JsonResponse({'results': results})


def customer_lookup(request):
    """JSON: find an existing customer/lead to prefill CRM forms."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'view')
        or PermissionChecker.has_permission(request.user, 'crm', 'create')
    ):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)

    exclude_pk = request.GET.get('exclude_pk')
    if exclude_pk:
        try:
            exclude_pk = int(exclude_pk)
        except (TypeError, ValueError):
            exclude_pk = None

    customer = find_customer_for_lookup(
        user=request.user,
        phone=request.GET.get('phone', ''),
        email=request.GET.get('email', ''),
        trn=request.GET.get('trn', ''),
        customer_number=request.GET.get('customer_number', ''),
        exclude_pk=exclude_pk,
    )
    if not customer:
        return JsonResponse({'ok': True, 'found': False})

    return JsonResponse({
        'ok': True,
        'found': True,
        'customer': customer_lookup_payload(customer, request),
    })


@login_required
def crm_project_options(request):
    """JSON list of projects for CRM customer form dropdowns."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'view')
    ):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    projects = [
        {'id': p.pk, 'label': project_choice_label(p), 'name': p.name}
        for p in get_crm_project_queryset(request.user)
    ]
    return JsonResponse({'projects': projects})


def _kanban_convert_lead_to_customer(request, cust):
    """Convert a lead to customer, or merge away if contact already exists."""
    duplicate, matched_field = find_customer_contact_duplicate(
        email=cust.email or '',
        phone=cust.phone or '',
        exclude_pk=cust.pk,
    )
    if duplicate:
        label = duplicate.company or duplicate.name or duplicate.customer_number
        cust.is_active = False
        cust.lead_kanban_stage = None
        cust.save(update_fields=['is_active', 'lead_kanban_stage', 'updated_at'])
        log_action(
            request.user,
            'update',
            'Customer',
            cust.id,
            {
                'action': 'kanban_merge_duplicate',
                'merged_into': duplicate.pk,
                'matched_field': matched_field,
            },
        )
        return JsonResponse({
            'ok': True,
            'converted': False,
            'merged': True,
            'existing_customer_id': duplicate.pk,
            'existing_customer_number': duplicate.customer_number,
            'message': (
                f'Customer already exists ({duplicate.customer_number} — {label}). '
                'The duplicate lead was removed.'
            ),
        })

    cust.customer_type = 'customer'
    cust.lead_kanban_stage = None
    cust.save()
    log_action(
        request.user,
        'update',
        'Customer',
        cust.id,
        {'action': 'kanban_won', 'converted_to_customer': True},
    )
    return JsonResponse({'ok': True, 'converted': True})


@login_required
@require_POST
def crm_kanban_move(request):
    """JSON: move lead between pipeline stages, unassigned, or Won (converts to customer)."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'edit')
    ):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    try:
        body = json.loads(request.body.decode() or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON.'}, status=400)

    pk = body.get('customer_id')
    stage_raw = body.get('stage_id')

    if not pk:
        return JsonResponse({'error': 'customer_id required.'}, status=400)

    try:
        pk = int(pk)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid customer_id.'}, status=400)

    # Won / convert (string/bool only — never treat numeric stage pk 1 as won)
    if isinstance(stage_raw, bool) and stage_raw is True:
        is_won = True
    elif isinstance(stage_raw, str):
        is_won = stage_raw.strip().lower() in ('won', '__won__', 'customers', '__customers__')
    else:
        is_won = False
    if is_won:
        cust = Customer.objects.filter(
            pk=pk,
            customer_type='lead',
            is_active=True,
        ).first()
        if not cust or not user_can_access_customer(request.user, cust):
            return JsonResponse({'error': 'Lead not found.'}, status=404)
        return _kanban_convert_lead_to_customer(request, cust)

    cust = Customer.objects.filter(pk=pk, is_active=True).first()
    if not cust or cust.customer_type != 'lead' or not user_can_access_customer(request.user, cust):
        return JsonResponse(
            {'error': 'Only active leads can be moved on the pipeline.'},
            status=400,
        )

    if stage_raw in (None, '', 0, '0', 'null', 'unassigned'):
        Customer.objects.filter(pk=pk).update(lead_kanban_stage=None)
        log_action(
            request.user,
            'update',
            'Customer',
            pk,
            {'lead_kanban_stage': 'unassigned'},
        )
        return JsonResponse({'ok': True})

    try:
        stage_id = int(stage_raw)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid stage_id.'}, status=400)

    stage = CrmLeadKanbanStage.objects.filter(
        pk=stage_id,
        is_active=True,
        converts_to_customer=False,
    ).first()
    if not stage:
        return JsonResponse({'error': 'Invalid pipeline stage.'}, status=400)

    old_stage_id = cust.lead_kanban_stage_id
    cust.lead_kanban_stage = stage
    if stage.tracks_opportunity and not cust.opportunity_status:
        cust.opportunity_status = 'pending'
    cust.save()
    from .site_visit_notifications import maybe_notify_site_visit_stage_change

    maybe_notify_site_visit_stage_change(cust, old_stage_id, actor=request.user)
    log_action(
        request.user,
        'update',
        'Customer',
        pk,
        {
            'lead_kanban_stage': stage.slug,
            **({'opportunity_status': 'pending'} if stage.tracks_opportunity else {}),
        },
    )
    return JsonResponse({'ok': True})


@never_cache
@require_http_methods(['GET', 'POST'])
def public_customer_upload(request):
    """
    Public (no login): select a lead or customer and attach files or photos.
    Files appear on that record's CRM detail page for staff.
    """
    base = Customer.objects.filter(is_active=True).order_by('customer_number')
    crm_leads = list(base.filter(customer_type='lead'))
    crm_customers = list(base.filter(customer_type='customer'))

    if request.method == 'POST':
        raw_id = request.POST.get('customer')
        note = (request.POST.get('note') or '').strip()[:500]
        if not raw_id or not str(raw_id).isdigit():
            messages.error(request, 'Please select a lead or customer.')
            return render(
                request,
                'crm/public_upload_form.html',
                {
                    'crm_leads': crm_leads,
                    'crm_customers': crm_customers,
                    'posted_note': note,
                },
                status=400,
            )
        cust = Customer.objects.filter(pk=int(raw_id), is_active=True).first()
        if not cust:
            messages.error(request, 'Invalid record.')
            return render(
                request,
                'crm/public_upload_form.html',
                {
                    'crm_leads': crm_leads,
                    'crm_customers': crm_customers,
                    'posted_note': note,
                },
                status=400,
            )
        files = request.FILES.getlist('files')
        if not files:
            messages.error(request, 'Please add at least one file or photo.')
            return render(
                request,
                'crm/public_upload_form.html',
                {
                    'crm_leads': crm_leads,
                    'crm_customers': crm_customers,
                    'selected_customer_id': cust.pk,
                    'posted_note': note,
                },
                status=400,
            )
        created = 0
        for f in files:
            if not f.name:
                continue
            CustomerPublicUpload.objects.create(
                customer=cust,
                file=f,
                original_filename=(getattr(f, 'name', '') or '')[:255],
                note=note,
            )
            created += 1
        if created == 0:
            messages.error(request, 'No files were saved. Try again.')
            return render(
                request,
                'crm/public_upload_form.html',
                {
                    'crm_leads': crm_leads,
                    'crm_customers': crm_customers,
                    'selected_customer_id': cust.pk,
                    'posted_note': note,
                },
                status=400,
            )
        type_label = 'Lead' if cust.customer_type == 'lead' else 'Customer'
        messages.success(
            request,
            f'Thank you. {created} file(s) were uploaded to {type_label} {cust.public_upload_option_label}.',
        )
        return redirect('crm:public_upload')

    return render(
        request,
        'crm/public_upload_form.html',
        {'crm_leads': crm_leads, 'crm_customers': crm_customers},
    )


@login_required
def customer_inline_update(request, pk):
    """POST: update customer_type and/or status from list. One field per form."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    customer = get_object_or_404(Customer, pk=pk)
    if not user_can_access_customer(request.user, customer):
        messages.error(request, 'You do not have access to this lead.')
        return redirect('crm:customer_list')

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'crm', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('crm:customer_list')

    next_url = request.POST.get('next', '').strip()
    updated = False

    if 'customer_type' in request.POST:
        val = request.POST['customer_type']
        if val in dict(Customer.CUSTOMER_TYPE_CHOICES) and customer.customer_type != val:
            customer.customer_type = val
            customer.save(update_fields=['customer_type'])
            log_action(request.user, 'update', 'Customer', customer.id, {'customer_type': val})
            updated = True

    if 'status' in request.POST:
        val = request.POST['status']
        if val in dict(Customer.STATUS_CHOICES) and customer.status != val:
            if val in ('active', 'prospect'):
                from .customer_compliance import customer_activation_blocking_labels

                missing = customer_activation_blocking_labels(customer)
                if missing:
                    messages.error(
                        request,
                        'Cannot set status to '
                        f'{dict(Customer.STATUS_CHOICES).get(val, val)}: missing '
                        + ', '.join(missing)
                        + '.',
                    )
                    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
                        return redirect(next_url)
                    return redirect('crm:customer_list')
            from .customer_compliance import apply_status_activation_sync

            apply_status_activation_sync(customer, status=val)
            customer.save(update_fields=['status', 'is_active', 'updated_at'])
            log_action(
                request.user,
                'update',
                'Customer',
                customer.id,
                {'status': val, 'is_active': customer.is_active},
            )
            updated = True

    if updated:
        messages.success(request, f'Customer {customer.name} updated.')

    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    return redirect('crm:customer_detail', pk=pk)


def resolve_customer_task_project(customer):
    """Optional project when creating tasks from CRM customer detail."""
    if customer.primary_project_id and customer.primary_project.is_active:
        return customer.primary_project
    return customer.projects.filter(is_active=True).order_by('-created_at', '-pk').first()


class CustomerDetailView(PermissionRequiredMixin, DetailView):
    """View customer details."""
    model = Customer
    template_name = 'crm/customer_detail.html'
    context_object_name = 'customer'
    module_name = 'crm'
    permission_type = 'view'

    def get_queryset(self):
        return filter_customers_for_user(
            Customer.objects.select_related(
                'primary_project', 'lead_kanban_stage', 'assigned_salesperson',
            ).prefetch_related('projects', 'public_uploads'),
            self.request.user,
        )

    def post(self, request, *args, **kwargs):
        action = request.POST.get('action')
        self.object = self.get_object()

        if action == 'create_task':
            return self._post_create_task(request)
        if action in ('opportunity_update', 'opportunity_open', 'opportunity_close'):
            return self._post_opportunity_action(request, action)

        return HttpResponseNotAllowed(['GET'])

    def _post_create_task(self, request):
        if not (
            request.user.is_superuser
            or PermissionChecker.has_permission(request.user, 'projects', 'create')
        ):
            messages.error(request, 'Permission denied.')
            return redirect('crm:customer_detail', pk=self.object.pk)

        from apps.projects.forms import CustomerTaskCreateForm
        from apps.projects.models import Task
        from apps.core.notification_utils import notify_if_new_assignee

        form = CustomerTaskCreateForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Please correct the task form errors below.')
            context = self.get_context_data(customer_task_form=form)
            return self.render_to_response(context)

        project = resolve_customer_task_project(self.object)

        members = list(form.cleaned_data['members'])
        if not members:
            form.add_error('members', 'Select at least one member.')
            context = self.get_context_data(customer_task_form=form)
            return self.render_to_response(context)

        created_count = 0
        task_link = reverse('projects:task_list') + f'?customer={self.object.pk}'
        context_label = project.project_code if project else self.object.customer_number
        for member in members:
            task = Task.objects.create(
                project=project,
                customer=self.object,
                name=form.cleaned_data['name'],
                description=form.cleaned_data['description'],
                start_date=form.cleaned_data['start_date'],
                due_date=form.cleaned_data['due_date'],
                assigned_to=member,
                created_by=request.user,
            )
            created_count += 1
            notify_if_new_assignee(
                member,
                request.user,
                f'Task assigned: {task.name}',
                f'{context_label} — {task.name}',
                task_link,
            )

        if created_count == 1:
            messages.success(request, f'Task "{form.cleaned_data["name"]}" created.')
        else:
            messages.success(
                request,
                f'{created_count} tasks created for "{form.cleaned_data["name"]}".',
            )
        return redirect('crm:customer_detail', pk=self.object.pk)

    def _post_opportunity_action(self, request, action):
        if not (
            request.user.is_superuser
            or PermissionChecker.has_permission(request.user, 'crm', 'edit')
        ):
            messages.error(request, 'Permission denied.')
            return redirect('crm:customer_detail', pk=self.object.pk)

        customer = self.object
        if customer.customer_type != 'lead':
            messages.error(request, 'Opportunity updates apply to leads only.')
            return redirect('crm:customer_detail', pk=customer.pk)

        if not customer.tracks_opportunity and not customer.opportunity_status:
            messages.error(request, 'Move this lead to a pipeline stage that tracks opportunities first.')
            return redirect('crm:customer_detail', pk=customer.pk)

        note = (request.POST.get('opportunity_note') or '').strip()
        old_status = customer.opportunity_status or ''
        if action == 'opportunity_open':
            new_status = 'open'
        elif action == 'opportunity_close':
            new_status = 'closed'
        else:
            new_status = old_status or 'pending'

        if action == 'opportunity_update' and not note:
            messages.error(request, 'Enter an update note.')
            return redirect('crm:customer_detail', pk=customer.pk)

        if new_status != old_status:
            customer.opportunity_status = new_status
            customer.save(update_fields=['opportunity_status', 'updated_at', 'updated_by'])

        CrmOpportunityUpdate.objects.create(
            customer=customer,
            note=note,
            status=new_status if new_status != old_status or action != 'opportunity_update' else '',
            created_by=request.user,
        )

        log_action(
            request.user,
            'update',
            'Customer',
            customer.pk,
            {
                'opportunity_status': new_status if new_status != old_status else old_status,
                'opportunity_update': note[:200],
            },
        )

        if action == 'opportunity_open':
            messages.success(request, 'Opportunity marked Open.')
        elif action == 'opportunity_close':
            messages.success(request, 'Opportunity closed.')
        else:
            messages.success(request, 'Opportunity update saved.')
        return redirect('crm:customer_detail', pk=customer.pk)
    
    def get_context_data(self, **kwargs):
        from .customer_compliance import project_conversion_compliance_missing_labels

        context = super().get_context_data(**kwargs)
        context['title'] = f'Customer: {self.object.name}'
        context['project_conversion_missing'] = project_conversion_compliance_missing_labels(
            self.object
        )
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'crm', 'edit'
        )
        context['can_create_tasks'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'projects', 'create'
        )
        from apps.projects.forms import CustomerTaskCreateForm
        context['customer_task_form'] = kwargs.get('customer_task_form', CustomerTaskCreateForm())
        # Inject customer advances for the advances tab
        try:
            from apps.advances.models import CustomerAdvance
            from apps.advances.forms import CustomerAdvanceForm
            from datetime import date
            context['customer_advances'] = CustomerAdvance.objects.filter(
                customer=self.object, is_active=True
            ).select_related('bank_account', 'project').order_by('-date')
            advance_form = CustomerAdvanceForm(
                initial={'date': date.today()},
                customer=self.object,
                user=self.request.user,
            )
            advance_form.customer = self.object
            context['advance_form'] = advance_form
        except Exception:
            context['customer_advances'] = []
            context['advance_form'] = None
        context['public_uploads'] = (
            self.object.public_uploads.filter(is_active=True).order_by('-created_at')
        )
        context['customer_activity'] = get_customer_activity_feed(self.object)
        context['opportunity_updates'] = (
            self.object.opportunity_updates.filter(is_active=True).select_related('created_by')[:20]
        )
        context['show_opportunity_panel'] = (
            self.object.customer_type == 'lead'
            and (self.object.tracks_opportunity or self.object.opportunity_status)
        )
        from apps.core.visibility import filter_estimates_for_user, filter_projects_for_user
        from apps.sales.models import Estimate, Invoice

        customer_estimates = filter_estimates_for_user(
            Estimate.objects.filter(customer=self.object, is_active=True).order_by(
                '-date', '-pk'
            ),
            self.request.user,
        )
        context['estimate_count'] = customer_estimates.count()
        context['customer_estimates'] = customer_estimates
        context['can_create_estimate'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'create'
        )
        context['can_edit_estimate'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'edit'
        )
        context['invoice_count'] = Invoice.objects.filter(
            customer=self.object, is_active=True
        ).count()
        context['customer_invoices'] = Invoice.objects.filter(
            customer=self.object, is_active=True
        ).select_related('estimate').order_by('-invoice_date', '-pk')
        context['can_create_invoice'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'create'
        )
        context['can_edit_invoice'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'edit'
        )
        context['can_delete_invoice'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'delete'
        )
        context['project_count'] = filter_projects_for_user(
            self.object.projects.filter(is_active=True),
            self.request.user,
        ).count()
        from apps.documents.document_utils import entity_documents_context

        customer_name = (self.object.company or self.object.name or '').strip()
        context.update(
            entity_documents_context(
                self.request.user,
                entity_type='customer',
                entity_id=self.object.pk,
                entity_name=customer_name,
            )
        )
        from apps.contracts.customer_contracts import customer_contracts_context

        context.update(customer_contracts_context(self.request.user, self.object))
        context.update(build_customer_soa(self.object, self.request.user))
        return context


@login_required
def customer_soa_export(request, pk):
    from django.http import HttpResponse

    from .customer_soa_export import export_customer_soa_xlsx

    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'view')
    ):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    customer = get_object_or_404(
        filter_customers_for_user(Customer.objects.all(), request.user),
        pk=pk,
    )
    soa_data = build_customer_soa(customer, request.user)
    generated_by = request.user.get_full_name() or request.user.username
    payload = export_customer_soa_xlsx(customer, soa_data, generated_by=generated_by)
    safe_ref = (customer.customer_number or f'customer_{pk}').replace('/', '-')
    response = HttpResponse(
        payload,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="SOA_{safe_ref}.xlsx"'
    return response


def customer_soa_print(request, pk):
    """Customer statement of account — printable HTML / branded PDF."""
    from django.template.loader import get_template
    from django.utils import timezone

    from apps.core.pdf_branding import (
        compact_pdf_header_context,
        merge_pdf_branding_with_compact_header,
        pdf_meta_row,
        write_weasyprint_pdf,
    )

    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'crm', 'view')
    ):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    customer = get_object_or_404(
        filter_customers_for_user(Customer.objects.all(), request.user),
        pk=pk,
    )

    output_format = request.GET.get('format', 'html')
    for_weasyprint = output_format == 'pdf'
    generated_at = timezone.localtime()
    soa = build_customer_soa(customer, request.user)
    summary = soa['soa_summary']

    meta_rows = [
        pdf_meta_row('Statement date', generated_at.strftime('%d/%m/%Y')),
        pdf_meta_row('Outstanding balance', f"AED {summary['outstanding']:,.2f}"),
        pdf_meta_row('Open invoices', str(summary['open_invoice_count'])),
        pdf_meta_row('Projects', str(summary['project_count'])),
        pdf_meta_row('Estimates', str(summary['estimate_count'])),
    ]
    if customer.trn:
        meta_rows.append(pdf_meta_row('Customer TRN', customer.trn))

    header = compact_pdf_header_context(
        heading='STATEMENT OF ACCOUNT',
        number=customer.customer_number,
        party=customer,
        to_label='Customer',
        details_heading='Statement details',
        meta_rows=meta_rows,
    )

    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'customer': customer,
            'generated_at': generated_at,
            **soa,
        },
        header,
        for_weasyprint=for_weasyprint,
    )

    template_name = 'crm/customer_soa_print.html'

    if output_format == 'pdf':
        try:
            import weasyprint  # noqa: F401

            template = get_template(template_name)
            html_string = template.render(context, request=request)
            pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
            response = HttpResponse(pdf, content_type='application/pdf')
            safe_ref = (customer.customer_number or f'customer_{pk}').replace('/', '-')
            response['Content-Disposition'] = f'inline; filename="Customer_SOA_{safe_ref}.pdf"'
            return response
        except ImportError:
            messages.info(request, 'PDF generation requires WeasyPrint. Showing printable HTML version.')
        except Exception as exc:
            messages.error(request, f'Could not generate PDF: {exc}')
            return redirect('crm:customer_detail', pk=pk)

    return render(request, template_name, context)


class CustomerUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit customer details."""
    model = Customer
    form_class = CustomerForm
    template_name = 'crm/customer_form.html'
    module_name = 'crm'

    def get_success_url(self):
        return reverse('crm:customer_detail', kwargs={'pk': self.object.pk})

    def get_queryset(self):
        return filter_customers_for_user(
            Customer.objects.select_related('assigned_salesperson', 'primary_project'),
            self.request.user,
        )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['projects_queryset'] = get_crm_project_queryset(self.request.user)
        kwargs['user'] = self.request.user
        kwargs['compact'] = True
        return kwargs
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Customer: {self.object.name}'
        context['project_choices'] = get_crm_project_queryset(self.request.user)
        context['crm_kanban_stages'] = CrmLeadKanbanStage.objects.filter(
            is_active=True,
            converts_to_customer=False,
        ).order_by('sort_order', 'id')
        context['salesman_choice_options'] = [
            {'id': e.pk, 'label': salesperson_display_name(e)}
            for e in get_sales_employee_queryset(
                include_employee_id=self.object.assigned_salesperson_id,
            )
        ]
        return context
    
    def form_valid(self, form):
        # Track changes
        old_obj = Customer.objects.get(pk=self.object.pk)
        old_stage_id = old_obj.lead_kanban_stage_id
        changes = {}
        for field in form.changed_data:
            changes[field] = {
                'old': str(getattr(old_obj, field)),
                'new': str(form.cleaned_data[field])
            }
        
        response = super().form_valid(form)
        
        log_action(self.request.user, 'update', 'Customer', self.object.id, changes)
        if 'lead_kanban_stage' in form.changed_data:
            from .site_visit_notifications import maybe_notify_site_visit_stage_change

            maybe_notify_site_visit_stage_change(
                self.object,
                old_stage_id,
                actor=self.request.user,
            )
        messages.success(self.request, f'Customer {self.object.name} updated successfully.')
        skipped = getattr(form, '_activation_skipped_reason', None)
        if skipped:
            messages.warning(self.request, skipped)
        return response


class CustomerDeleteView(DeletePermissionMixin, DeleteView):
    """Delete customer (soft delete by setting is_active=False)."""
    model = Customer
    success_url = reverse_lazy('crm:customer_list')
    module_name = 'crm'

    def get_queryset(self):
        return filter_customers_for_user(Customer.objects.all(), self.request.user)
    
    def delete(self, request, *args, **kwargs):
        self.object = self.get_object()
        # Soft delete
        self.object.is_active = False
        self.object.save()
        
        log_action(request.user, 'delete', 'Customer', self.object.id, {
            'name': self.object.name,
            'action': 'soft_delete'
        })
        messages.success(request, f'Customer {self.object.name} has been deactivated.')
        return redirect(self.success_url)


@login_required
def convert_to_customer(request, pk):
    """Convert a lead to a customer."""
    customer = get_object_or_404(Customer, pk=pk)
    if not user_can_access_customer(request.user, customer):
        messages.error(request, 'You do not have access to this lead.')
        return redirect('crm:customer_list')
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'crm', 'edit')):
        messages.error(request, 'You do not have permission to convert leads.')
        return redirect('crm:customer_list')
    
    if customer.customer_type == 'lead':
        customer.customer_type = 'customer'
        customer.lead_kanban_stage = None
        customer.save()
        log_action(request.user, 'update', 'Customer', customer.id, {
            'action': 'converted_to_customer',
            'old_type': 'lead',
            'new_type': 'customer'
        })
        messages.success(
            request,
            f'{customer.name} has been converted to a customer. Set B2B/B2C and any B2B documents on the next screen.',
        )
        return redirect('crm:customer_edit', pk=customer.pk)
    else:
        messages.info(request, f'{customer.name} is already a customer.')
    
    return redirect('crm:customer_list')

