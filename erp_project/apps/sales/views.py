"""
Sales Views - Estimates and Invoices
Invoices post to accounting module as single source of truth.
"""
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.views.generic import ListView, CreateView, UpdateView, DetailView
from django.urls import reverse, reverse_lazy
from django.db import transaction
from django.db.models import Q, Sum, Prefetch, Count
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from datetime import date
from decimal import Decimal, InvalidOperation
from collections import defaultdict
import json

from .models import Estimate, EstimateItem, EstimateProformaInvoice, EstimateRevisionSnapshot, Invoice, InvoiceItem
from .forms import (
    EstimateForm,
    EstimateItemFormSet,
    InvoiceForm,
    InvoiceItemCreateFormSet,
    InvoiceItemFormSet,
    PrefilledInvoiceItemCreateFormSet,
)
from .estimate_csv import get_default_estimate_csv_tax_code
from .vat_pricing import (
    default_prices_include_vat,
    estimate_vat_toggle_editable,
    sync_document_line_vat_flags,
)
from apps.crm.models import Customer
from apps.core.mixins import PermissionRequiredMixin, CreatePermissionMixin, UpdatePermissionMixin
from apps.core.notification_utils import notify_if_new_assignee
from apps.core.utils import PermissionChecker
from apps.settings_app.models import CompanySettings

from .estimate_pdf_render import render_estimate_quotation_pdf_bytes
from .estimate_change_detection import (
    capture_estimate_pricing_snapshot,
    estimate_form_has_amount_affecting_changes,
    estimate_form_has_changes,
    estimate_pricing_snapshots_differ,
)
from .estimate_edit_flow import REVISE_QUOTATION_STATUSES, apply_after_estimate_save, EstimateEditApplyResult
from .estimate_revision_snapshot import (
    discard_revision_snapshot_if_no_amount_change,
    maybe_snapshot_before_revision,
)


def _estimate_revise_session_key(pk: int) -> str:
    return f'estimate_revise_{pk}'


def _is_estimate_revision_session(request, pk: int) -> bool:
    return bool(request.session.get(_estimate_revise_session_key(pk)))


def _set_estimate_revision_session(request, pk: int) -> None:
    request.session[_estimate_revise_session_key(pk)] = True
    request.session.modified = True


def _clear_estimate_revision_session(request, pk: int) -> None:
    key = _estimate_revise_session_key(pk)
    if key in request.session:
        del request.session[key]
        request.session.modified = True


def _clear_stale_estimate_revision_flag(estimate) -> None:
    if getattr(estimate, 'awaiting_resubmit_revision', False):
        Estimate.objects.filter(pk=estimate.pk).update(
            awaiting_resubmit_revision=False,
            updated_at=timezone.now(),
        )
        estimate.awaiting_resubmit_revision = False


def _invoice_assigned_salesman_label(customer_id) -> str:
    if not customer_id:
        return ''
    customer = (
        Customer.objects.filter(pk=customer_id)
        .select_related('assigned_salesperson')
        .first()
    )
    if not customer:
        return ''
    return customer.assigned_salesman_label or ''


def _pdf_media_absolute_url(request, file_field, *, for_weasyprint=False):
    """
    URL for images in quotation PDF templates.
    Browser preview needs http(s) URLs; WeasyPrint can use local file:// paths.
    """
    if not file_field:
        return ''
    url = file_field.url
    if url.startswith(('http://', 'https://')):
        return url
    if not for_weasyprint:
        return request.build_absolute_uri(url)

    import os
    from pathlib import Path

    try:
        path = file_field.path
        if path and os.path.isfile(path):
            return Path(path).resolve().as_uri()
    except (ValueError, NotImplementedError):
        pass
    return request.build_absolute_uri(url)


def _estimate_save_success_message(
    estimate,
    *,
    has_changes: bool,
    amount_affecting_changes: bool,
    result: EstimateEditApplyResult | None,
    rev_before: int,
    revision_mode: bool = False,
) -> str:
    if not has_changes:
        return 'No changes were made.'
    msg = f'Estimate {estimate.display_estimate_number} updated successfully.'
    if revision_mode and has_changes and not amount_affecting_changes:
        return (
            f'{msg} No discount or line amount changes — quotation number unchanged '
            f'and not sent for approval. Change amounts to create the next revision.'
        )
    if result and result.resubmitted_for_approval:
        msg += ' Sent for approval.'
        if result.revision_bumped and estimate.revision_label:
            msg += f' Revision {estimate.revision_label}.'
    elif result and result.edit_pending:
        msg += ' Changes are queued for approval (see Settings → Approval configuration).'
        if (estimate.revision_count or 0) > rev_before and estimate.revision_label:
            msg += f' Resubmitted as revision {estimate.revision_label}.'
    return msg


def _apply_estimate_edit_approval_if_needed(request, estimate, result=None):
    """Queue non-approver estimate edits when Settings → Approval Configuration is active."""
    if result and result.resubmitted_for_approval:
        return result
    from apps.settings_app.document_edit_approval import apply_after_document_edit

    apply_after_document_edit(
        request,
        module='estimate',
        obj=estimate,
        amount_accessor=lambda est: est.total_amount,
    )
    estimate.refresh_from_db()
    if result is not None and estimate.edit_approval_status == 'pending':
        result.edit_pending = True
    return result

def _inventory_item_estimate_json(item):
    """Serialize inventory item bounds as effective AED amounts for estimate line validation."""
    qty = getattr(item, 'total_stock_calc', None)
    if qty is None:
        qty = Decimal('0.00')
    from apps.inventory.picker import picker_fields

    return {
        **picker_fields(item),
        'id': item.id,
        'item_code': item.item_code,
        'name': item.name,
        'brand': (item.brand or '').strip(),
        'item_type': item.item_type,
        'selling_price': item.selling_price,
        'minimum_selling_price_value': item.minimum_selling_price,
        'minimum_selling_price_type': item.minimum_selling_price_type,
        'maximum_selling_price_value': item.maximum_selling_price,
        'maximum_selling_price_type': item.maximum_selling_price_type,
        'quote_maximum_rate': item.get_quote_maximum_rate(item.selling_price),
        'quote_minimum_rate': item.get_quote_minimum_rate(item.selling_price),
        'tax_code_id': item.tax_code_id,
        'available_qty': str(qty),
    }


def _inventory_items_for_estimate_json(limit=2000):
    from apps.inventory.models import Item
    from apps.inventory.serial_stock import annotate_item_available_stock

    from apps.inventory.picker import sorted_for_picker

    qs = sorted_for_picker(annotate_item_available_stock(Item.usable()))[:limit]
    return [_inventory_item_estimate_json(item) for item in qs]


def _invoice_inventory_items_data(limit=2000):
    """Active inventory items for invoice line description search/autofill."""
    from apps.inventory.models import Item
    from apps.inventory.serial_stock import annotate_item_available_stock

    from apps.inventory.picker import picker_fields, sorted_for_picker

    return [
        {
            **picker_fields(item),
            'id': item.pk,
            'name': item.name,
            'item_code': item.item_code,
            'selling_price': str(item.selling_price or Decimal('0.00')),
            'tax_code_id': item.tax_code_id,
            'item_type': item.item_type,
            'item_type_label': 'Service' if item.item_type == 'service' else 'Product',
            'brand': item.brand or '',
            'available_qty': str(getattr(item, 'total_stock_calc', None) or Decimal('0.00')),
        }
        for item in sorted_for_picker(annotate_item_available_stock(Item.usable()))[:limit]
    ]


def _estimate_form_inventory_groups_context():
    """
    Item groups with active items for estimate line-item bulk add + group name datalist.
    """
    from apps.inventory.models import ItemGroup, ItemGroupMembership

    groups = []
    for g in ItemGroup.objects.select_related('base_group', 'expense_type').order_by('name'):
        memberships = (
            ItemGroupMembership.objects.filter(
                group=g,
                item__is_active=True,
                item__status='active',
            )
            .select_related('item', 'item__product')
            .order_by('sort_order', 'item__item_code', 'pk')
        )
        if not memberships.exists():
            continue
        groups.append({
            'name': g.name,
            'base_group': g.base_group.name if g.base_group_id else '',
            'base_group_sort_order': g.base_group_sort_order,
            'expense_type_id': g.expense_type_id,
            'expense_type_name': g.expense_type.name if g.expense_type_id else '',
            'expense_type_order': g.expense_type.sort_order if g.expense_type_id else 0,
            'items': [
                {
                    **_inventory_item_estimate_json(m.item),
                    'default_quantity': float(m.default_quantity or 1),
                }
                for m in memberships
            ],
        })

    return {
        'inventory_groups_json': json.dumps(groups, cls=DjangoJSONEncoder),
        'inventory_group_names': [entry['name'] for entry in groups],
    }


def _estimate_text_templates_context():
    """Active terms templates for the estimate form dropdown."""
    from apps.settings_app.models import EstimateTextTemplate

    terms = list(
        EstimateTextTemplate.objects.filter(
            template_type=EstimateTextTemplate.TERMS,
            is_active=True,
        )
        .order_by('sort_order', 'name')
        .values('id', 'name', 'body', 'is_default')
    )
    return {
        'estimate_terms_templates_json': json.dumps(terms, cls=DjangoJSONEncoder),
    }


def _estimate_default_signatures_context():
    """Company default signature previews for the estimate form."""
    from apps.settings_app.models import CompanySettings

    cs = CompanySettings.get_settings()
    return {
        'company_default_authorized_signature_url': (
            cs.estimate_default_authorized_signature.url
            if cs.estimate_default_authorized_signature else ''
        ),
        'company_default_customer_signature_url': (
            cs.estimate_default_customer_signature.url
            if cs.estimate_default_customer_signature else ''
        ),
    }


def apply_company_default_estimate_signatures(estimate, request_files=None):
    """Copy company default signature images when the estimate has none uploaded."""
    import os

    from django.core.files.base import ContentFile

    from apps.settings_app.models import CompanySettings

    cs = CompanySettings.get_settings()
    request_files = request_files or {}
    updates = []

    for est_field, cs_field, upload_key in (
        ('authorized_signature', 'estimate_default_authorized_signature', 'authorized_signature'),
    ):
        if getattr(estimate, est_field):
            continue
        if request_files.get(upload_key):
            continue
        source = getattr(cs, cs_field, None)
        if not source:
            continue
        with source.open('rb') as src:
            content = src.read()
        filename = os.path.basename(source.name)
        dest = getattr(estimate, est_field)
        dest.save(filename, ContentFile(content), save=False)
        updates.append(est_field)

    if updates:
        estimate.save(update_fields=updates)


@login_required
def estimate_items_sample_csv(request):
    """Download CSV template for estimate line items (inventory item_code + pricing fields)."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'create')):
        return HttpResponseForbidden('Permission denied.')
    from .estimate_csv import sample_csv_content

    response = HttpResponse(sample_csv_content(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="estimate_line_items_sample.csv"'
    return response


def user_can_convert_estimate_to_project(user, estimate):
    """Whether the user may convert this estimate to a project (button + POST)."""
    from .approval_rules import user_can_convert_estimate_follow_on

    return user_can_convert_estimate_follow_on(user, estimate)


ESTIMATE_LIST_SORT_FIELDS = {
    'estimate_number': 'estimate_number',
    'customer': 'customer__company',
    'date': 'date',
    'created': 'created_at',
    'valid': 'valid_until',
    'status': 'status',
    'amount': 'total_amount',
}


def _estimate_list_default_sort_key():
    return 'created'


def _estimate_list_sort_querystring(request_get, field):
    """Next sort state for list links (toggles asc/desc on same column, drops page)."""
    params = request_get.copy()
    params.pop('page', None)
    default_sort = _estimate_list_default_sort_key()
    if field not in ESTIMATE_LIST_SORT_FIELDS:
        field = default_sort
    current = params.get('sort') or default_sort
    if current not in ESTIMATE_LIST_SORT_FIELDS:
        current = default_sort
    order = (params.get('order') or 'desc').lower()
    if order not in ('asc', 'desc'):
        order = 'desc'
    if current == field:
        params['sort'] = field
        params['order'] = 'asc' if order == 'desc' else 'desc'
    else:
        params['sort'] = field
        params['order'] = 'desc'
    return params.urlencode()


def attach_customer_quotation_won_counts(estimates):
    """
    Set customer_qw_count on each estimate: other quotation-won rows for the same customer.
    """
    items = list(estimates)
    if not items:
        return items

    customer_ids = {e.customer_id for e in items if e.customer_id}
    totals = {}
    if customer_ids:
        totals = dict(
            Estimate.objects.filter(
                is_active=True,
                customer_id__in=customer_ids,
                status='quotation_won',
            )
            .values('customer_id')
            .annotate(c=Count('id'))
            .values_list('customer_id', 'c')
        )

    for estimate in items:
        customer_id = estimate.customer_id
        if not customer_id:
            estimate.customer_qw_count = 0
            continue
        count = totals.get(customer_id, 0)
        if estimate.status == 'quotation_won':
            count = max(0, count - 1)
        estimate.customer_qw_count = count

    return items


def attach_customer_quotation_lost_counts(estimates):
    """Set customer_ql_count: other quotation-lost rows for the same customer."""
    items = list(estimates)
    if not items:
        return items

    customer_ids = {e.customer_id for e in items if e.customer_id}
    totals = {}
    if customer_ids:
        totals = dict(
            Estimate.objects.filter(
                is_active=True,
                customer_id__in=customer_ids,
                status='quotation_lost',
            )
            .values('customer_id')
            .annotate(c=Count('id'))
            .values_list('customer_id', 'c')
        )

    for estimate in items:
        customer_id = estimate.customer_id
        if not customer_id:
            estimate.customer_ql_count = 0
            continue
        count = totals.get(customer_id, 0)
        if estimate.status == 'quotation_lost':
            count = max(0, count - 1)
        estimate.customer_ql_count = count

    return items


def attach_estimate_public_links(estimates, request):
    """Set public_link_url on each estimate for list copy-link actions."""
    for estimate in estimates:
        estimate.public_link_url = (
            estimate.build_public_view_url(request)
            if estimate.allows_public_view()
            else ''
        )
    return estimates


def _scope_estimate_form_fields(form, user):
    from apps.core.visibility import filter_customers_for_user

    form.fields['customer'].queryset = filter_customers_for_user(
        form.fields['customer'].queryset, user
    )
    return form


# ============ ESTIMATE VIEWS ============

class EstimateListView(PermissionRequiredMixin, ListView):
    """List all estimates."""
    model = Estimate
    template_name = 'sales/estimate_list.html'
    context_object_name = 'estimates'
    module_name = 'sales'
    permission_type = 'view'
    paginate_by = 25

    def get_paginate_by(self, queryset):
        from .approval_rules import user_is_estimate_approver_portal

        if user_is_estimate_approver_portal(self.request.user):
            return self.paginate_by
        # Match tasks (`view=kanban`); legacy `view=board` still works.
        v = (self.request.GET.get('view') or '').strip().lower()
        if v in ('kanban', 'board'):
            return None
        return self.paginate_by

    def _get_list_sort(self):
        default_sort = _estimate_list_default_sort_key()
        sort_key = self.request.GET.get('sort') or default_sort
        if sort_key not in ESTIMATE_LIST_SORT_FIELDS:
            sort_key = default_sort
        order = (self.request.GET.get('order') or 'desc').lower()
        if order not in ('asc', 'desc'):
            order = 'desc'
        return sort_key, order
    
    def get_queryset(self):
        from .approval_rules import user_is_estimate_approver_portal

        queryset = Estimate.objects.filter(is_active=True).select_related(
            'customer',
            'assigned_to',
            'created_by',
        ).prefetch_related(
            Prefetch(
                'proforma_invoices',
                queryset=EstimateProformaInvoice.objects.order_by('-created_at'),
            ),
            Prefetch(
                'invoices',
                queryset=Invoice.objects.exclude(status='cancelled').order_by('-created_at'),
            ),
        )

        from apps.core.visibility import filter_estimates_for_user

        queryset = filter_estimates_for_user(queryset, self.request.user)

        is_portal = user_is_estimate_approver_portal(self.request.user)
        if is_portal:
            tab = (self.request.GET.get('tab') or 'pending').strip().lower()
            if tab == 'approved':
                queryset = queryset.filter(status__in=['approved', 'quotation_won'])
            else:
                queryset = queryset.filter(status='sent')
        else:
            status = self.request.GET.get('status')
            if status:
                queryset = queryset.filter(status=status)

        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(estimate_number__icontains=search) |
                Q(customer__name__icontains=search)
            )

        v = (self.request.GET.get('view') or '').strip().lower()
        if is_portal or v in ('kanban', 'board'):
            return queryset.order_by('-created_at', '-pk')

        sort_key, order = self._get_list_sort()
        field = ESTIMATE_LIST_SORT_FIELDS[sort_key]
        prefix = '' if order == 'asc' else '-'
        ordering = [f'{prefix}{field}', f'{prefix}pk']
        if sort_key != 'created':
            ordering.insert(1, '-created_at')
        return queryset.order_by(*ordering)
    
    def get_context_data(self, **kwargs):
        from .approval_rules import user_is_estimate_approver_portal

        context = super().get_context_data(**kwargs)
        is_portal = user_is_estimate_approver_portal(self.request.user)
        approver_tab = (self.request.GET.get('tab') or 'pending').strip().lower()
        if approver_tab not in ('pending', 'approved'):
            approver_tab = 'pending'
        context['is_approver_portal'] = is_portal
        context['approver_tab'] = approver_tab
        context['approver_tab_readonly'] = is_portal and approver_tab == 'approved'

        sort_key, order_dir = self._get_list_sort()
        context['sort_field'] = sort_key
        context['sort_order'] = order_dir
        context['sort_links'] = {
            k: _estimate_list_sort_querystring(self.request.GET, k)
            for k in ESTIMATE_LIST_SORT_FIELDS
        }
        context['title'] = 'Estimates'
        context['customers'] = Customer.objects.filter(is_active=True)
        context['status_choices'] = Estimate.STATUS_CHOICES
        context['can_create'] = (
            not is_portal
            and (
                self.request.user.is_superuser
                or PermissionChecker.has_permission(self.request.user, 'sales', 'create')
            )
        )
        context['can_edit'] = (
            not is_portal
            and (
                self.request.user.is_superuser
                or PermissionChecker.has_permission(self.request.user, 'sales', 'edit')
            )
        )
        context['can_delete'] = (
            not is_portal
            and (
                self.request.user.is_superuser
                or PermissionChecker.has_permission(self.request.user, 'sales', 'delete')
            )
        )
        context['can_approve_status'] = is_portal and approver_tab == 'pending'
        context['today'] = date.today().isoformat()

        raw_view = (self.request.GET.get('view') or '').strip().lower()
        context['view_mode'] = 'list' if is_portal else ('kanban' if raw_view in ('kanban', 'board') else 'list')
        q = self.request.GET.copy()
        q.pop('view', None)
        list_q = q.copy()
        kanban_q = q.copy()
        kanban_q['view'] = 'kanban'
        context['estimate_list_url_list'] = '?' + list_q.urlencode()
        context['estimate_list_url_kanban'] = '?' + kanban_q.urlencode()

        from .approval_rules import user_can_convert_estimate_follow_on

        user = self.request.user
        for est in context.get('estimates', []):
            est.can_convert_follow_on = user_can_convert_estimate_follow_on(user, est)

        base_qs = Estimate.objects.filter(is_active=True)
        if is_portal:
            context['pending_count'] = base_qs.filter(status='sent').count()
            context['approved_tab_count'] = base_qs.filter(
                status__in=['approved', 'quotation_won'],
            ).count()
            context['total_estimates'] = (
                context['pending_count'] if approver_tab == 'pending' else context['approved_tab_count']
            )
            tab_qs = self.get_queryset()
            context['total_amount'] = tab_qs.aggregate(Sum('total_amount'))['total_amount__sum'] or 0
            context['approved_amount'] = context['total_amount'] if approver_tab == 'approved' else 0
        else:
            estimates = self.get_queryset()
            context['total_estimates'] = estimates.count()
            context['total_amount'] = estimates.aggregate(Sum('total_amount'))['total_amount__sum'] or 0
            context['approved_amount'] = estimates.filter(
                status__in=['approved', 'quotation_won'],
            ).aggregate(Sum('total_amount'))['total_amount__sum'] or 0
            context['pending_count'] = estimates.filter(status__in=['draft', 'sent']).count()
            context['approved_tab_count'] = 0

        q_tab = self.request.GET.copy()
        q_tab.pop('tab', None)
        pending_q = q_tab.copy()
        pending_q['tab'] = 'pending'
        approved_q = q_tab.copy()
        approved_q['tab'] = 'approved'
        context['approver_tab_url_pending'] = '?' + pending_q.urlencode()
        context['approver_tab_url_approved'] = '?' + approved_q.urlencode()

        estimates = self.get_queryset()
        if context['view_mode'] == 'kanban':
            estimates = list(estimates)
            attach_estimate_public_links(estimates, self.request)
            bucket_statuses = frozenset(
                {
                    'draft',
                    'sent',
                    'approved',
                    'rejected',
                    'under_negotiation',
                    'quotation_won',
                    'quotation_lost',
                }
            )
            by_status = defaultdict(list)
            for est in estimates:
                st = est.status if est.status in bucket_statuses else 'draft'
                by_status[st].append(est)
            context['estimates_board_draft'] = list(by_status['draft'])
            context['estimates_board_sent'] = list(by_status['sent'])
            context['estimates_board_approved'] = list(by_status['approved'])
            context['estimates_board_lost'] = list(by_status['rejected'])
            context['estimates_board_negotiation'] = list(by_status['under_negotiation'])
            context['estimates_board_quot_won'] = list(by_status['quotation_won'])
            context['estimates_board_quot_lost'] = list(by_status['quotation_lost'])
        else:
            context['estimates_board_draft'] = []
            context['estimates_board_sent'] = []
            context['estimates_board_approved'] = []
            context['estimates_board_lost'] = []
            context['estimates_board_negotiation'] = []
            context['estimates_board_quot_won'] = []
            context['estimates_board_quot_lost'] = []

        from .approval_rules import allowed_status_choices_for_estimate

        page_estimates = context.get('estimates') or []
        if context['view_mode'] != 'kanban':
            page_estimates = list(page_estimates)
            attach_customer_quotation_won_counts(page_estimates)
            attach_customer_quotation_lost_counts(page_estimates)
            attach_estimate_public_links(page_estimates, self.request)
        for est in page_estimates:
            est.allowed_status_choices = allowed_status_choices_for_estimate(
                est, self.request.user
            )

        return context


class EstimateCreateView(CreatePermissionMixin, CreateView):
    """Create a new estimate."""
    model = Estimate
    form_class = EstimateForm
    template_name = 'sales/estimate_form.html'
    success_url = reverse_lazy('sales:estimate_list')
    module_name = 'sales'

    def get_initial(self):
        from apps.settings_app.models import EstimateTextTemplate
        initial = super().get_initial()
        initial['date'] = date.today()
        initial['assigned_to'] = self.request.user.pk
        u = self.request.user
        initial['prepared_by'] = (u.get_full_name() or '').strip() or u.username
        terms = EstimateTextTemplate.get_default_body(EstimateTextTemplate.TERMS)
        if terms:
            initial['terms_and_conditions'] = terms
        initial['prices_include_vat'] = default_prices_include_vat()
        initial['show_brand_name_on_pdf'] = True
        customer_pk = self.request.GET.get('customer')
        if customer_pk and str(customer_pk).isdigit():
            initial['customer'] = int(customer_pk)
        return initial

    def get_form(self, form_class=None):
        return _scope_estimate_form_fields(super().get_form(form_class), self.request.user)
    
    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        from apps.inventory.models import Item
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Estimate'
        context['today'] = date.today().isoformat()
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = get_default_estimate_csv_tax_code()
        rows = _inventory_items_for_estimate_json()
        context['inventory_items_json'] = json.dumps(rows, cls=DjangoJSONEncoder)
        context['estimate_items_sample_csv_url'] = reverse('sales:estimate_items_sample_csv')
        context['inventory_items_export_csv_url'] = reverse('inventory:item_export_csv')
        context.update(_estimate_form_inventory_groups_context())
        context.update(_estimate_text_templates_context())
        context.update(_estimate_default_signatures_context())
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = EstimateItemFormSet(
                    self.request.POST, self.request.FILES, prefix='items'
                )
            else:
                context['items_formset'] = EstimateItemFormSet(prefix='items')
        else:
            context['items_formset'] = kwargs['items_formset']
        context['prices_include_vat_editable'] = True
        return context

    def post(self, request, *args, **kwargs):
        self.object = None
        csv_file = request.FILES.get('items_csv')
        if csv_file and getattr(csv_file, 'size', 0) > 0:
            from .estimate_csv import bulk_create_estimate_items, parse_estimate_items_csv

            form = self.get_form()
            if form.is_valid():
                try:
                    rows = parse_estimate_items_csv(csv_file)
                except ValueError as e:
                    messages.error(request, str(e))
                    items_formset = EstimateItemFormSet(request.POST, request.FILES, prefix='items')
                    return self.form_invalid(form, items_formset)
                self.object = form.save()
                _stamp_estimate_created_client_ip(self.object, request)
                apply_company_default_estimate_signatures(self.object, request.FILES)
                bulk_create_estimate_items(self.object, rows, replace_existing=False)
                sync_document_line_vat_flags(self.object)
                self.object.calculate_totals()
                messages.success(request, f'Estimate {self.object.estimate_number} created successfully.')
                est = self.object
                link = reverse('sales:estimate_detail', kwargs={'pk': est.pk})
                notify_if_new_assignee(
                    est.assigned_to,
                    request.user,
                    f'Estimate assigned: {est.estimate_number}',
                    f'{est.customer.name} — {est.estimate_number}' if est.customer else est.estimate_number,
                    link,
                )
                return redirect(self.success_url)
            items_formset = EstimateItemFormSet(request.POST, request.FILES, prefix='items')
            return self.form_invalid(form, items_formset)

        form = self.get_form()
        items_formset = EstimateItemFormSet(request.POST, request.FILES, prefix='items')

        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        self.object = form.save()
        _stamp_estimate_created_client_ip(self.object, self.request)
        apply_company_default_estimate_signatures(self.object, self.request.FILES)
        items_formset.instance = self.object
        items_formset.save()
        sync_document_line_vat_flags(self.object)
        self.object.calculate_totals()
        messages.success(self.request, f'Estimate {self.object.estimate_number} created successfully.')
        est = self.object
        link = reverse('sales:estimate_detail', kwargs={'pk': est.pk})
        notify_if_new_assignee(
            est.assigned_to,
            self.request.user,
            f'Estimate assigned: {est.estimate_number}',
            f'{est.customer.name} — {est.estimate_number}' if est.customer else est.estimate_number,
            link,
        )
        return redirect(self.success_url)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class EstimateUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit an estimate."""
    model = Estimate
    form_class = EstimateForm
    template_name = 'sales/estimate_form.html'
    module_name = 'sales'

    def dispatch(self, request, *args, **kwargs):
        from apps.core.visibility import filter_estimates_for_user

        # Anonymous users are redirected to login by the permission mixin in
        # super().dispatch(); short-circuit here so the visibility filter is
        # never run with an AnonymousUser (which would raise a TypeError).
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)

        est = get_object_or_404(
            filter_estimates_for_user(
                Estimate.objects.filter(pk=kwargs['pk'], is_active=True),
                request.user,
            )
        )
        if not est.allows_edit_by(request.user):
            messages.error(
                request,
                'You cannot edit this estimate. Estimates marked as Quot Won can only be changed by an administrator.',
            )
            return redirect('sales:estimate_detail', pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_form(self, form_class=None):
        return _scope_estimate_form_fields(super().get_form(form_class), self.request.user)

    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        from apps.inventory.models import Item
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Estimate: {self.object.estimate_number}'
        context['today'] = date.today().isoformat()
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = get_default_estimate_csv_tax_code()
        rows = _inventory_items_for_estimate_json()
        context['inventory_items_json'] = json.dumps(rows, cls=DjangoJSONEncoder)
        context['estimate_items_sample_csv_url'] = reverse('sales:estimate_items_sample_csv')
        context['inventory_items_export_csv_url'] = reverse('inventory:item_export_csv')
        context.update(_estimate_form_inventory_groups_context())
        context.update(_estimate_text_templates_context())
        context.update(_estimate_default_signatures_context())
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = EstimateItemFormSet(
                    self.request.POST, self.request.FILES, instance=self.object, prefix='items'
                )
            else:
                context['items_formset'] = EstimateItemFormSet(instance=self.object, prefix='items')
        else:
            context['items_formset'] = kwargs['items_formset']
        from .estimate_edit_flow import REVISE_QUOTATION_STATUSES

        context['revision_hint'] = (
            _is_estimate_revision_session(self.request, self.object.pk)
            and self.object.status in REVISE_QUOTATION_STATUSES
        )
        if context['revision_hint']:
            context['next_revision_label'] = f'R{(self.object.revision_count or 0) + 1}'
        context['prices_include_vat_editable'] = estimate_vat_toggle_editable(
            self.object,
            revision_hint=context['revision_hint'],
        )
        context['can_copy_public_link'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'sales', 'view')
        ) and self.object.is_active
        context['estimate_public_link'] = (
            self.object.build_public_view_url(self.request)
            if self.object.allows_public_view()
            else ''
        )
        context['estimate_public_link_pending'] = (
            context['can_copy_public_link'] and self.object.status == 'draft'
        )
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        csv_file = request.FILES.get('items_csv')
        if csv_file and getattr(csv_file, 'size', 0) > 0:
            from .estimate_csv import bulk_create_estimate_items, parse_estimate_items_csv

            form = self.get_form()
            if form.is_valid():
                try:
                    rows = parse_estimate_items_csv(csv_file)
                except ValueError as e:
                    messages.error(request, str(e))
                    items_formset = EstimateItemFormSet(
                        request.POST, request.FILES, instance=self.object, prefix='items'
                    )
                    return self.form_invalid(form, items_formset)
                old_assignee_id = self.object.assigned_to_id
                pre_status = self.object.status
                pre_awaiting_resubmit_revision = _is_estimate_revision_session(request, self.object.pk)
                rev_before = self.object.revision_count or 0
                maybe_snapshot_before_revision(
                    request,
                    self.object,
                    pre_status=pre_status,
                    has_changes=True,
                    pre_awaiting_resubmit_revision=pre_awaiting_resubmit_revision,
                )
                self.object = form.save()
                bulk_create_estimate_items(self.object, rows, replace_existing=True)
                self.object.calculate_totals()
                self.object.refresh_from_db()
                result = apply_after_estimate_save(
                    request,
                    self.object,
                    pre_status=pre_status,
                    pre_awaiting_resubmit_revision=pre_awaiting_resubmit_revision,
                    has_changes=True,
                    amount_affecting_changes=True,
                )
                self.object.refresh_from_db()
                _apply_estimate_edit_approval_if_needed(request, self.object, result)
                self.object.refresh_from_db()
                _clear_estimate_revision_session(request, self.object.pk)
                _clear_stale_estimate_revision_flag(self.object)
                detail_url = redirect('sales:estimate_detail', pk=self.object.pk)
                messages.success(
                    request,
                    _estimate_save_success_message(
                        self.object,
                        has_changes=True,
                        amount_affecting_changes=True,
                        result=result,
                        rev_before=rev_before,
                        revision_mode=pre_awaiting_resubmit_revision,
                    ),
                )
                est = self.object
                if est.assigned_to_id and est.assigned_to_id != old_assignee_id:
                    link = reverse('sales:estimate_detail', kwargs={'pk': est.pk})
                    notify_if_new_assignee(
                        est.assigned_to,
                        request.user,
                        f'Estimate assigned to you: {est.estimate_number}',
                        f'{est.customer.name} — reassigned by {request.user.get_full_name() or request.user.username}'
                        if est.customer
                        else est.estimate_number,
                        link,
                    )
                return detail_url
            items_formset = EstimateItemFormSet(request.POST, request.FILES, instance=self.object, prefix='items')
            return self.form_invalid(form, items_formset)

        form = self.get_form()
        items_formset = EstimateItemFormSet(request.POST, request.FILES, instance=self.object, prefix='items')

        form_valid = form.is_valid()
        formset_valid = items_formset.is_valid()

        if not form_valid:
            messages.error(request, f'Form errors: {form.errors}')
        if not formset_valid:
            messages.error(request, f'Formset errors: {items_formset.errors}')
            if items_formset.non_form_errors():
                messages.error(request, f'Formset non-form errors: {items_formset.non_form_errors()}')

        if form_valid and formset_valid:
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        has_changes = estimate_form_has_changes(form, items_formset)
        old_assignee_id = self.object.assigned_to_id
        pre_status = self.object.status
        pre_awaiting_resubmit_revision = _is_estimate_revision_session(self.request, self.object.pk)
        rev_before = self.object.revision_count or 0

        pricing_before = capture_estimate_pricing_snapshot(
            Estimate.objects.get(pk=self.object.pk)
        )
        revision_snapshot = None
        if has_changes:
            revision_snapshot = maybe_snapshot_before_revision(
                self.request,
                self.object,
                pre_status=pre_status,
                has_changes=True,
                pre_awaiting_resubmit_revision=pre_awaiting_resubmit_revision,
            )

        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        sync_document_line_vat_flags(self.object)
        self.object.calculate_totals()
        self.object.refresh_from_db()

        pricing_after = capture_estimate_pricing_snapshot(self.object)
        amount_affecting_changes = estimate_pricing_snapshots_differ(pricing_before, pricing_after)
        if not amount_affecting_changes:
            amount_affecting_changes = estimate_form_has_amount_affecting_changes(form, items_formset)
        discard_revision_snapshot_if_no_amount_change(revision_snapshot, amount_affecting_changes)

        result = None
        if has_changes:
            result = apply_after_estimate_save(
                self.request,
                self.object,
                pre_status=pre_status,
                pre_awaiting_resubmit_revision=pre_awaiting_resubmit_revision,
                has_changes=True,
                amount_affecting_changes=amount_affecting_changes,
            )
            self.object.refresh_from_db()
            _apply_estimate_edit_approval_if_needed(self.request, self.object, result)
            self.object.refresh_from_db()

        _clear_estimate_revision_session(self.request, self.object.pk)
        _clear_stale_estimate_revision_flag(self.object)

        messages.success(
            self.request,
            _estimate_save_success_message(
                self.object,
                has_changes=has_changes,
                amount_affecting_changes=amount_affecting_changes,
                result=result,
                rev_before=rev_before,
                revision_mode=pre_awaiting_resubmit_revision,
            ),
        )
        est = self.object
        if est.assigned_to_id and est.assigned_to_id != old_assignee_id:
            link = reverse('sales:estimate_detail', kwargs={'pk': est.pk})
            notify_if_new_assignee(
                est.assigned_to,
                self.request.user,
                f'Estimate assigned to you: {est.estimate_number}',
                f'{est.customer.name} — reassigned by {self.request.user.get_full_name() or self.request.user.username}'
                if est.customer
                else est.estimate_number,
                link,
            )
        return redirect('sales:estimate_detail', pk=self.object.pk)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class EstimateDetailView(PermissionRequiredMixin, DetailView):
    """View estimate details."""
    model = Estimate
    template_name = 'sales/estimate_detail.html'
    context_object_name = 'estimate'
    module_name = 'sales'
    permission_type = 'view'

    def get_queryset(self):
        items_qs = EstimateItem.objects.select_related('inventory_item', 'tax_code').order_by('sort_order', 'id')
        qs = Estimate.objects.filter(is_active=True).select_related(
            'customer', 'assigned_to', 'project', 'created_by', 'updated_by',
        ).prefetch_related(
            Prefetch('items', queryset=items_qs),
            Prefetch('proforma_invoices', queryset=EstimateProformaInvoice.objects.select_related('created_by')),
            Prefetch(
                'invoices',
                queryset=Invoice.objects.exclude(status='cancelled').order_by('-created_at'),
            ),
            Prefetch(
                'revision_snapshots',
                queryset=EstimateRevisionSnapshot.objects.select_related('created_by').order_by('-revision_number', '-created_at'),
            ),
        )
        from apps.core.visibility import filter_estimates_for_user

        return filter_estimates_for_user(qs, self.request.user)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)
        pk = kwargs.get('pk')
        est = Estimate.objects.filter(pk=pk, is_active=True).first()
        if est:
            from apps.core.visibility import user_can_access_estimate

            if not user_can_access_estimate(request.user, est):
                messages.error(request, 'You do not have permission to view this estimate.')
                return redirect('sales:estimate_list')
        if request.method == 'GET' and pk:
            _clear_estimate_revision_session(request, pk)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        _clear_stale_estimate_revision_flag(obj)
        return obj
    
    def get_context_data(self, **kwargs):
        from apps.purchase.email_outbound import outgoing_mail_hint

        context = super().get_context_data(**kwargs)
        context['title'] = f'Estimate: {self.object.estimate_number}'
        from .approval_rules import (
            get_estimate_status_actions,
            user_can_approve_estimate_edit,
            user_can_approve_estimate_status,
            user_can_convert_estimate_follow_on,
        )
        from .estimate_edit_flow import REVISE_QUOTATION_STATUSES

        context['can_edit'] = self.object.allows_edit_by(self.request.user)
        context['can_request_revision'] = (
            context['can_edit']
            and self.object.status in REVISE_QUOTATION_STATUSES
        )
        context['can_convert_estimate_follow_on'] = user_can_convert_estimate_follow_on(
            self.request.user, self.object
        )
        context['can_approve_estimate_status'] = user_can_approve_estimate_status(
            self.request.user, self.object
        )
        context['estimate_status_actions'] = get_estimate_status_actions(
            self.object, self.request.user
        )
        context['can_approve_estimate_edit'] = (
            user_can_approve_estimate_edit(self.request.user, self.object)
            and self.object.edit_approval_status == 'pending'
        )
        context['can_reject_estimate_edit'] = context['can_approve_estimate_edit']
        co = CompanySettings.get_settings()
        from .estimate_conversion import (
            eligible_existing_projects_for_estimate,
            estimate_convert_to_project_block_reason,
            estimate_show_b2b_compliance_banner,
        )

        block_reason = estimate_convert_to_project_block_reason(self.object)
        context['can_convert_to_project'] = (
            context['can_convert_estimate_follow_on']
            and self.object.allows_follow_on_conversion
            and self.object.is_active
            and not block_reason
        )
        context['convert_to_project_block_reason'] = block_reason
        context['existing_projects_for_conversion'] = list(
            eligible_existing_projects_for_estimate(self.object, self.request.user)
        )
        context['show_b2b_compliance_banner'] = estimate_show_b2b_compliance_banner(self.object)
        if self.object.customer_id:
            context['customer_edit_url'] = reverse(
                'crm:customer_edit', args=[self.object.customer_id]
            )

        context['estimate_email_hint'] = outgoing_mail_hint(co)
        context['can_send_estimate_email'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'sales', 'edit')
        ) and self.object.is_active
        context['estimate_email_send_url'] = reverse(
            'sales:estimate_send_email', args=[self.object.pk]
        )
        context['estimate_email_default_subject'] = (
            f'Estimate — {self.object.estimate_number}'
        )
        cust = self.object.customer
        who = 'Customer'
        to_addr = ''
        if cust:
            who = (cust.company or '').strip() or cust.name
            if (cust.email or '').strip():
                to_addr = cust.email.strip()
        context['estimate_email_default_body'] = (
            f'Dear {who},\n\n'
            f'Please find attached our estimate document ({self.object.estimate_number}) for your reference.\n\n'
        )
        if self.object.allows_public_view():
            public_url = self.object.build_public_view_url(self.request)
            if public_url:
                context['estimate_email_default_body'] += (
                    f'You can view the quotation online (no login required):\n{public_url}\n\n'
                )
        context['estimate_email_default_body'] += f'Kind regards,\n{co.company_name}'
        context['estimate_email_default_to'] = to_addr
        context['estimate_email_missing_customer_email'] = bool(cust) and not to_addr
        context['can_copy_public_link'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'sales', 'view')
        ) and self.object.is_active
        context['estimate_public_link'] = (
            self.object.build_public_view_url(self.request)
            if self.object.allows_public_view()
            else ''
        )
        context['estimate_public_link_pending'] = (
            context['can_copy_public_link'] and self.object.status == 'draft'
        )
        context['can_create_proforma'] = self.object.status == 'quotation_won'
        context['proforma_invoices'] = list(
            self.object.proforma_invoices.select_related('created_by').all()[:20]
        )
        from .estimate_pdf_groups import (
            build_expense_type_totals,
            build_item_groups_for_estimate_detail,
        )
        item_groups = build_item_groups_for_estimate_detail(self.object)
        expense_type_totals = build_expense_type_totals(item_groups)
        context['item_groups'] = item_groups
        context['expense_type_totals'] = expense_type_totals
        if expense_type_totals:
            context['expense_type_grand_total'] = sum(
                (row['line_total'] for row in expense_type_totals),
                Decimal('0.00'),
            )
        context['revision_snapshots'] = list(self.object.revision_snapshots.all())
        from .estimate_approval_comments import estimate_edit_rejection_detail

        context['edit_rejection_detail'] = estimate_edit_rejection_detail(self.object)
        return context


@login_required
def estimate_approve_edit(request, pk):
    """Clear pending edit-review flag (Settings → Approval configuration — Estimate)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    estimate = get_object_or_404(Estimate, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_estimate_edit

    if not user_can_approve_estimate_edit(request.user, estimate):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_detail', pk=pk)
    if estimate.edit_approval_status != 'pending':
        messages.warning(request, 'This estimate does not have a pending edit approval.')
        return redirect('sales:estimate_detail', pk=pk)

    submitter = estimate.edit_approval_submitted_by
    estimate.edit_approval_status = 'none'
    estimate.edit_approval_submitted_at = None
    estimate.edit_approval_submitted_by_id = None
    estimate.edit_approval_rejection_reason = ''
    estimate.save(
        update_fields=[
            'edit_approval_status',
            'edit_approval_submitted_at',
            'edit_approval_submitted_by',
            'edit_approval_rejection_reason',
            'updated_at',
        ]
    )
    from apps.settings_app.models import ApprovalAuditLog
    from .estimate_approval_notifications import notify_submitter_estimate_edit_approved

    ApprovalAuditLog.objects.create(
        module='estimate',
        reference=estimate.estimate_number,
        approver=request.user,
        action='approve',
        comment='Estimate edit acknowledged',
    )
    if submitter:
        notify_submitter_estimate_edit_approved(
            estimate, approver=request.user, submitter=submitter
        )
    messages.success(request, f'{estimate.estimate_number}: edit changes approved.')
    return redirect('sales:estimate_detail', pk=pk)


@login_required
def estimate_reject_edit(request, pk):
    """Mark pending edit review as rejected; editor can correct and save again."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    estimate = get_object_or_404(Estimate, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_estimate_edit

    if not user_can_approve_estimate_edit(request.user, estimate):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_detail', pk=pk)
    if estimate.edit_approval_status != 'pending':
        messages.warning(request, 'This estimate does not have a pending edit approval.')
        return redirect('sales:estimate_detail', pk=pk)
    comment = (request.POST.get('comment') or '').strip()
    estimate.edit_approval_status = 'rejected'
    estimate.edit_approval_rejection_reason = comment[:2000]
    estimate.save(
        update_fields=['edit_approval_status', 'edit_approval_rejection_reason', 'updated_at']
    )
    from apps.settings_app.models import ApprovalAuditLog
    from .estimate_approval_notifications import notify_submitter_estimate_edit_rejected

    ApprovalAuditLog.objects.create(
        module='estimate',
        reference=estimate.estimate_number,
        approver=request.user,
        action='reject',
        comment=comment[:2000],
    )
    notify_submitter_estimate_edit_rejected(
        estimate, approver=request.user, comment=comment
    )
    messages.success(request, 'Edit marked as rejected; the assigned user has been notified.')
    return redirect('sales:estimate_detail', pk=pk)


@login_required
def estimate_duplicate(request, pk):
    """Create a copy of an estimate as a new draft (new number, lines copied, no linked project)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'create')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_list')

    from apps.core.utils import get_client_ip

    source = get_object_or_404(Estimate.objects.select_related('customer'), pk=pk, is_active=True)
    items_qs = list(source.items.order_by('sort_order', 'id'))
    creator_ip = (get_client_ip(request) or '').strip()[:45]

    with transaction.atomic():
        dest = Estimate(
            customer=source.customer,
            assigned_to=source.assigned_to,
            prepared_by=source.prepared_by,
            document_title=source.document_title,
            type_of_occupancy=source.type_of_occupancy,
            type_of_work=source.type_of_work,
            scope_of_work=source.scope_of_work,
            date=source.date,
            valid_until=source.valid_until,
            status='draft',
            notes=source.notes,
            client_note=source.client_note,
            terms_and_conditions=source.terms_and_conditions,
            discount_type=source.discount_type,
            discount_value=source.discount_value,
            prices_include_vat=source.prices_include_vat,
            round_off=source.round_off,
            show_rates_on_pdf=source.show_rates_on_pdf,
            show_group_totals_on_pdf=source.show_group_totals_on_pdf,
            show_brand_name_on_pdf=source.show_brand_name_on_pdf,
            created_client_ip=creator_ip,
            # Fresh draft; avoids two estimates pinned to same project/invoices ambiguity
            project=None,
        )
        dest.save()

        for it in items_qs:
            EstimateItem.objects.create(
                estimate=dest,
                group_name=it.group_name,
                group_qty_multiplier=it.group_qty_multiplier,
                sort_order=it.sort_order,
                inventory_item=it.inventory_item,
                description=it.description,
                quantity=it.quantity,
                unit_price=it.unit_price,
                profit_type=it.profit_type,
                profit_value=it.profit_value,
                tax_code=it.tax_code,
                is_vat_inclusive=it.is_vat_inclusive,
            )

        dest.calculate_totals()

    notify_if_new_assignee(
        dest.assigned_to,
        request.user,
        f'Duplicated estimate assigned: {dest.estimate_number}',
        f'Copy of {source.estimate_number} — {dest.customer.name}' if dest.customer else dest.estimate_number,
        reverse('sales:estimate_detail', kwargs={'pk': dest.pk}),
    )
    messages.success(
        request,
        f'Duplicated {source.estimate_number} → {dest.estimate_number} (draft).',
    )
    return redirect('sales:estimate_edit', pk=dest.pk)


@login_required
def estimate_delete(request, pk):
    """Soft delete an estimate."""
    estimate = get_object_or_404(Estimate, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'delete'):
        estimate.is_active = False
        estimate.save()
        messages.success(request, f'Estimate {estimate.estimate_number} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('sales:estimate_list')


@login_required
def estimate_update_status(request, pk, status):
    """Update estimate status."""
    if request.method != 'POST':
        messages.error(request, 'Invalid request method.')
        return redirect('sales:estimate_detail', pk=pk)
    
    estimate = get_object_or_404(Estimate, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_detail', pk=pk)
    
    valid_statuses = [c[0] for c in Estimate.STATUS_CHOICES]
    if status not in valid_statuses:
        messages.error(request, 'Invalid status.')
        return redirect('sales:estimate_detail', pk=pk)

    if status in ('approved', 'rejected'):
        from .approval_rules import user_can_approve_estimate_status

        if not user_can_approve_estimate_status(request.user, estimate):
            messages.error(request, 'Only the configured estimate approver can approve or reject this estimate.')
            return redirect('sales:estimate_detail', pk=pk)

    from .approval_rules import estimate_status_change_allowed

    if not estimate_status_change_allowed(
        estimate.status, status, user=request.user, estimate=estimate
    ):
        if status in ('quotation_won', 'quotation_lost'):
            from .approval_rules import user_can_mark_estimate_won_lost

            if estimate.status not in ('approved', 'under_negotiation'):
                messages.error(
                    request,
                    'Mark estimate won or lost only when the estimate is approved or under negotiation.',
                )
            elif not user_can_mark_estimate_won_lost(request.user, estimate):
                messages.error(
                    request,
                    'Only the salesperson assigned to this estimate can mark it won or lost.',
                )
            else:
                messages.error(request, 'That status change is not allowed.')
        elif status == 'draft' and estimate.status == 'quotation_won':
            messages.error(request, 'A won quotation cannot be reverted to draft.')
        else:
            messages.error(request, 'That status change is not allowed.')
        return redirect('sales:estimate_detail', pk=pk)
    
    old_status = estimate.status
    rejection_reason = (request.POST.get('rejection_reason') or '').strip()

    from .estimate_status_change import (
        after_estimate_status_saved,
        apply_estimate_status_fields,
        validate_status_rejection_reason,
    )

    reason_error = validate_status_rejection_reason(status, old_status, rejection_reason)
    if reason_error:
        messages.error(request, reason_error)
        return redirect('sales:estimate_detail', pk=pk)

    update_fields = apply_estimate_status_fields(
        estimate,
        new_status=status,
        old_status=old_status,
        user=request.user,
        rejection_reason=rejection_reason,
    )
    estimate.save(update_fields=update_fields)
    after_estimate_status_saved(
        estimate,
        new_status=status,
        old_status=old_status,
        user=request.user,
        rejection_reason=rejection_reason,
    )

    if status == 'quotation_won' and old_status != 'quotation_won':
        from .estimate_conversion import warn_on_quotation_won_if_b2b_incomplete

        warn = warn_on_quotation_won_if_b2b_incomplete(estimate)
        if warn:
            messages.warning(request, warn)

    status_display = dict(Estimate.STATUS_CHOICES).get(status, status)
    messages.success(request, f'Estimate {estimate.estimate_number} status updated to {status_display}.')
    
    return redirect('sales:estimate_detail', pk=pk)


@login_required
@require_POST
def estimate_request_revision(request, pk):
    """Open revise mode — next save with amount changes creates a revision and sends for approval."""
    from .estimate_edit_flow import REVISE_QUOTATION_STATUSES

    estimate = get_object_or_404(Estimate, pk=pk, is_active=True)

    if not estimate.allows_edit_by(request.user):
        messages.error(request, 'You do not have permission to revise this quotation.')
        return redirect('sales:estimate_detail', pk=pk)

    if estimate.status not in REVISE_QUOTATION_STATUSES:
        if estimate.status == 'sent':
            messages.info(
                request,
                'This quotation is awaiting approval. Revise quotation is available after it is approved.',
            )
        else:
            messages.error(request, 'Revise quotation is not available for this status.')
        return redirect('sales:estimate_detail', pk=pk)

    if _is_estimate_revision_session(request, pk):
        messages.info(request, 'Continue editing and save amount changes to create the next revision.')
        return redirect('sales:estimate_edit', pk=pk)

    _clear_stale_estimate_revision_flag(estimate)
    _set_estimate_revision_session(request, pk)
    next_label = f'R{(estimate.revision_count or 0) + 1}'
    messages.success(
        request,
        f'Revision mode enabled. Change discount or line amounts and save to create {next_label} '
        f'and send for approval. Other edits save without a new revision or approval.',
    )
    return redirect('sales:estimate_edit', pk=pk)


@login_required
@require_POST
def estimate_cancel_revision(request, pk):
    """Exit revision mode without saving — restores the Revise quotation button."""
    estimate = get_object_or_404(Estimate, pk=pk, is_active=True)

    if not estimate.allows_edit_by(request.user):
        messages.error(request, 'You do not have permission to change this quotation.')
        return redirect('sales:estimate_detail', pk=pk)

    if not _is_estimate_revision_session(request, pk) and not estimate.awaiting_resubmit_revision:
        messages.info(request, 'Revision mode is not active.')
        return redirect('sales:estimate_detail', pk=pk)

    _clear_estimate_revision_session(request, pk)
    _clear_stale_estimate_revision_flag(estimate)
    messages.success(request, 'Revision mode cancelled.')
    return redirect('sales:estimate_detail', pk=pk)


@login_required
@require_POST
def estimate_convert_to_invoice(request, pk):
    """Convert a quotation-won estimate to invoice."""
    estimate = get_object_or_404(Estimate, pk=pk)

    from .approval_rules import user_can_convert_estimate_follow_on
    from .estimate_conversion import copy_estimate_lines_to_invoice
    from .invoice_project_link import resolve_estimate_project, save_invoice_project_link
    from .invoice_terms import default_invoice_terms_body

    if not user_can_convert_estimate_follow_on(request.user, estimate):
        messages.error(
            request,
            'Only the assigned salesperson or the user who created this estimate can convert it to an invoice.',
        )
        return redirect('sales:estimate_detail', pk=pk)

    if not estimate.allows_follow_on_conversion:
        messages.error(request, 'Only quotation-won estimates can be converted to an invoice.')
        return redirect('sales:estimate_detail', pk=pk)

    existing = estimate.primary_invoice
    if existing:
        messages.warning(
            request,
            f'This estimate already has invoice {existing.invoice_number}. '
            f'Record payments on the invoice, not the estimate.',
        )
        return redirect('sales:invoice_detail', pk=existing.pk)

    from apps.crm.customer_compliance import customer_documents_block_message

    blocked = customer_documents_block_message(estimate.customer)
    if blocked:
        messages.error(request, blocked)
        return redirect('sales:estimate_detail', pk=pk)

    # Create invoice from estimate
    invoice = Invoice.objects.create(
        estimate=estimate,
        customer=estimate.customer,
        invoice_date=date.today(),
        due_date=date.today(),
        status='draft',
        document_title='TAX INVOICE',
        source='standard',
        pos_payment_method='cash',
        prepared_by=estimate.prepared_by or '',
        notes=estimate.notes,
        terms_and_conditions=(
            default_invoice_terms_body() or (estimate.terms_and_conditions or '')
        ),
        prices_include_vat=estimate.prices_include_vat,
        discount_type=estimate.discount_type,
        discount_value=estimate.discount_value,
        round_off=estimate.round_off,
    )

    if estimate.authorized_signature:
        import os

        from django.core.files.base import ContentFile

        try:
            with estimate.authorized_signature.open('rb') as src:
                invoice.prepared_by_signature.save(
                    os.path.basename(estimate.authorized_signature.name),
                    ContentFile(src.read()),
                    save=True,
                )
        except (FileNotFoundError, OSError, ValueError):
            pass

    copy_estimate_lines_to_invoice(estimate, invoice)
    from apps.core.audit import audit_invoice_create
    audit_invoice_create(invoice, request.user, request=request)
    project = resolve_estimate_project(estimate)
    if project:
        save_invoice_project_link(invoice, project)
    messages.success(
        request,
        f'Invoice {invoice.invoice_number} created from estimate.'
        + (f' Linked to project {project.project_code}.' if project else ''),
    )
    link = reverse('sales:invoice_edit', kwargs={'pk': invoice.pk})
    notify_if_new_assignee(
        estimate.assigned_to,
        request.user,
        f'Invoice from estimate: {invoice.invoice_number}',
        f'{estimate.estimate_number} → {invoice.invoice_number} for {estimate.customer.name}'
        if estimate.customer
        else invoice.invoice_number,
        link,
    )
    return redirect('sales:invoice_edit', pk=invoice.pk)


@login_required
def estimate_convert_to_project(request, pk):
    """Create a project from a quotation-won estimate, or link to an existing project."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    estimate = get_object_or_404(
        Estimate.objects.filter(is_active=True).select_related('customer'),
        pk=pk,
    )

    if not user_can_convert_estimate_to_project(request.user, estimate):
        messages.error(
            request,
            'Only the assigned salesperson or the user who created this estimate can convert it to a project.',
        )
        return redirect('sales:estimate_detail', pk=pk)

    if not estimate.allows_follow_on_conversion:
        messages.error(request, 'Only quotation-won estimates can be converted to a project.')
        return redirect('sales:estimate_detail', pk=pk)

    from .estimate_conversion import (
        estimate_convert_to_project_block_reason,
        eligible_existing_projects_for_estimate,
        existing_project_link_block_reason,
    )

    block = estimate_convert_to_project_block_reason(estimate)
    if block:
        messages.error(request, block)
        return redirect('sales:estimate_detail', pk=pk)

    convert_mode = (request.POST.get('convert_mode') or 'new').strip().lower()
    if convert_mode == 'existing':
        from apps.core.visibility import filter_projects_for_user
        from apps.projects.models import Project
        from .estimate_to_project import link_estimate_to_existing_project

        project_pk = (request.POST.get('project_id') or '').strip()
        if not project_pk.isdigit():
            messages.error(request, 'Select an existing project.')
            return redirect('sales:estimate_detail', pk=pk)

        eligible_ids = set(
            eligible_existing_projects_for_estimate(estimate, request.user).values_list('pk', flat=True)
        )
        project = filter_projects_for_user(
            Project.objects.filter(pk=int(project_pk), is_active=True),
            request.user,
        ).first()
        if not project or project.pk not in eligible_ids:
            messages.error(request, 'You cannot link this quotation to the selected project.')
            return redirect('sales:estimate_detail', pk=pk)

        link_block = existing_project_link_block_reason(estimate, project)
        if link_block:
            messages.error(request, link_block)
            return redirect('sales:estimate_detail', pk=pk)

        link_estimate_to_existing_project(
            estimate=estimate,
            project=project,
            submitted_by=request.user,
        )
        messages.success(
            request,
            f'Quotation {estimate.estimate_number} linked to project {project.project_code}.',
        )
        return redirect('projects:project_detail', pk=project.pk)

    from .estimate_to_project import create_project_from_estimate

    project = create_project_from_estimate(
        estimate=estimate,
        submitted_by=request.user,
    )
    if project.status == 'draft' and project.conversion_approval_status == 'pending':
        messages.success(
            request,
            f'Project {project.project_code} created in Draft and sent for conversion approval.',
        )
    else:
        messages.success(
            request,
            f'Project {project.project_code} created from estimate {estimate.estimate_number}.',
        )
    return redirect('projects:project_detail', pk=project.pk)


def _estimate_pdf_prefetch_queryset():
    items_qs = EstimateItem.objects.select_related('inventory_item', 'tax_code').order_by('sort_order', 'id')
    return Estimate.objects.select_related('customer', 'assigned_to', 'project').prefetch_related(
        Prefetch('items', queryset=items_qs)
    )


def _estimate_public_not_available_html(request, message):
    return render(
        request,
        'sales/estimate_public_unavailable.html',
        {'message': message},
        status=404,
    )


def _stamp_estimate_created_client_ip(estimate, request):
    """Record creator IP at quotation creation only; never overwrite once saved."""
    from apps.core.utils import get_client_ip

    ip = (get_client_ip(request) or '').strip()
    if not ip or estimate.created_client_ip:
        return
    updated = Estimate.objects.filter(
        pk=estimate.pk,
        created_client_ip='',
    ).update(created_client_ip=ip[:45])
    if updated:
        estimate.created_client_ip = ip[:45]


def _should_count_public_estimate_view(request, estimate):
    from apps.core.utils import get_client_ip

    user = getattr(request, 'user', None)
    if user and user.is_authenticated and estimate.created_by_id:
        if user.pk == estimate.created_by_id:
            return False

    creator_ip = (estimate.created_client_ip or '').strip()
    if not creator_ip:
        return True
    viewer_ip = (get_client_ip(request) or '').strip()
    if not viewer_ip:
        return True
    return viewer_ip != creator_ip


def _record_public_estimate_view(request, estimate):
    if not _should_count_public_estimate_view(request, estimate):
        return
    from django.db.models import F

    Estimate.objects.filter(pk=estimate.pk).update(public_view_count=F('public_view_count') + 1)


def estimate_public_view(request, token):
    """Customer-facing quotation page — no login; views are counted."""
    estimate = _estimate_pdf_prefetch_queryset().filter(public_view_token=token).first()
    if not estimate:
        return _estimate_public_not_available_html(request, 'This quotation link is not valid.')
    if not estimate.allows_public_view():
        return _estimate_public_not_available_html(
            request,
            'This quotation is not available yet. Please contact us for an updated link.',
        )

    _record_public_estimate_view(request, estimate)

    context = _build_estimate_pdf_context(request, estimate)
    title = (estimate.document_title or 'QUOTATION').strip()
    context.update({
        'document_heading': title,
        'document_number': estimate.display_estimate_number,
        'page_title': f'{title} — {estimate.display_estimate_number}',
        'print_button_label': 'Print quotation',
        'show_pdf_status': False,
        'pdf_variant': 'quotation',
        'pdf_details_heading': 'Quotation details',
        'pdf_date_label': 'Quotation date',
        'is_public_view': True,
        'public_view_token': token,
    })
    return render(request, 'sales/estimate_pdf.html', context)


def estimate_public_pdf_download(request, token):
    """Download quotation PDF via public link — no login."""
    estimate = _estimate_pdf_prefetch_queryset().filter(public_view_token=token).first()
    if not estimate:
        return _estimate_public_not_available_html(request, 'This quotation link is not valid.')
    if not estimate.allows_public_view():
        return _estimate_public_not_available_html(
            request,
            'This quotation is not available yet. Please contact us for an updated link.',
        )

    from io import BytesIO
    from urllib.parse import urlencode

    from django.http import FileResponse

    def _pdf_download_error_redirect(detail: str):
        base = reverse('estimate_public_view', kwargs={'token': token})
        return redirect(f'{base}?{urlencode({"pdf_error": detail[:500]})}')

    try:
        pdf_bytes, err = render_estimate_quotation_pdf_bytes(request, estimate)
    except Exception as exc:
        return _pdf_download_error_redirect(f'Could not generate PDF: {exc}')

    if not pdf_bytes:
        return _pdf_download_error_redirect(err or 'Could not generate PDF.')

    safe_name = ''.join(
        c for c in estimate.display_estimate_number if c.isalnum() or c in ('-', '_')
    ) or str(estimate.pk)
    filename = f'Quotation_{safe_name}.pdf'
    return FileResponse(
        BytesIO(pdf_bytes),
        as_attachment=True,
        filename=filename,
        content_type='application/pdf',
    )


def _build_estimate_pdf_context(request, estimate, *, proforma_invoice=None, for_weasyprint=False):
    """
    Shared context for proposal and proforma invoice HTML (print/PDF).
    Caller adds document_heading, document_number, print_button_label, page_title.
    """
    from apps.core.pdf_branding import merge_pdf_branding
    from .estimate_pdf_groups import build_pdf_item_groups
    from .proforma_calculation import resolve_proforma_vat_rate_percent

    def number_to_words(n):
        ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
                'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
                'Seventeen', 'Eighteen', 'Nineteen']
        tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

        if n < 20:
            return ones[n]
        if n < 100:
            return tens[n // 10] + ('' if n % 10 == 0 else ' ' + ones[n % 10])
        if n < 1000:
            return ones[n // 100] + ' Hundred' + ('' if n % 100 == 0 else ' and ' + number_to_words(n % 100))
        if n < 1000000:
            return number_to_words(n // 1000) + ' Thousand' + ('' if n % 1000 == 0 else ' ' + number_to_words(n % 1000))
        if n < 1000000000:
            return number_to_words(n // 1000000) + ' Million' + ('' if n % 1000000 == 0 else ' ' + number_to_words(n % 1000000))
        return str(n)

    try:
        pdf_total = (
            proforma_invoice.total_amount
            if proforma_invoice is not None
            else estimate.total_amount
        )
        amount_whole = int(pdf_total)
        amount_decimal = int((pdf_total - amount_whole) * 100)
        amount_words = number_to_words(amount_whole)
        if amount_decimal > 0:
            amount_words += f" and {amount_decimal}/100"
        amount_words += " Dirhams Only"
    except Exception:
        amount_words = ""

    vat_summary = {}
    if proforma_invoice is not None:
        if proforma_invoice.line_subtotal > 0 and proforma_invoice.vat_amount > 0:
            rate = float(
                (proforma_invoice.vat_amount / proforma_invoice.line_subtotal * Decimal('100')).quantize(
                    Decimal('0.01')
                )
            )
        elif proforma_invoice.line_subtotal > 0:
            rate = float(resolve_proforma_vat_rate_percent(estimate))
        else:
            rate = 0.0
        vat_summary[rate] = {
            'taxable': float(proforma_invoice.line_subtotal),
            'vat': float(proforma_invoice.vat_amount),
        }
    else:
        vat_summary = estimate.build_vat_summary()

    from apps.settings_app.models import CompanySettings

    company = CompanySettings.get_settings()
    media_kw = {'for_weasyprint': for_weasyprint}

    authorized_sig = estimate.authorized_signature or company.estimate_default_authorized_signature
    authorized_signature_url = _pdf_media_absolute_url(request, authorized_sig, **media_kw)
    customer_signature_url = _pdf_media_absolute_url(
        request, estimate.customer_signature, **media_kw
    )

    context = {
        'estimate': estimate,
        'pdf_party': estimate.customer,
        'proforma_invoice': proforma_invoice,
        'authorized_signature_url': authorized_signature_url,
        'customer_signature_url': customer_signature_url,
        'amount_words': amount_words,
        'vat_summary': vat_summary,
        'pdf_item_groups': build_pdf_item_groups(estimate),
        'invoice_stamp_url': _pdf_media_absolute_url(request, company.invoice_stamp_image, **media_kw),
        'is_pdf': True,
    }
    return merge_pdf_branding(request, context, for_weasyprint=for_weasyprint)


@login_required
def estimate_pdf(request, pk):
    """
    Customer-facing quotation PDF (HTML for print / WeasyPrint): heading QUOTATION, quotation wording on document.
    """
    estimate = get_object_or_404(_estimate_pdf_prefetch_queryset(), pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_list')

    context = _build_estimate_pdf_context(request, estimate)
    title = (estimate.document_title or 'QUOTATION').strip()
    context.update({
        'document_heading': title,
        'document_number': estimate.display_estimate_number,
        'page_title': f'{title} — {estimate.display_estimate_number}',
        'print_button_label': 'Print quotation',
        'show_pdf_status': True,
        'pdf_variant': 'quotation',
        'pdf_details_heading': 'Quotation details',
        'pdf_date_label': 'Quotation date',
    })
    return render(request, 'sales/estimate_pdf.html', context)


@login_required
def estimate_pdf_download(request, pk):
    """Download quotation as a PDF file (WeasyPrint)."""
    estimate = get_object_or_404(_estimate_pdf_prefetch_queryset(), pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_list')

    from apps.core.visibility import user_can_access_estimate

    if not user_can_access_estimate(request.user, estimate):
        messages.error(request, 'You do not have permission to view this estimate.')
        return redirect('sales:estimate_list')

    from urllib.parse import urlencode

    def _pdf_download_error_redirect(detail: str):
        base = reverse('sales:estimate_pdf', kwargs={'pk': estimate.pk})
        return redirect(f'{base}?{urlencode({"pdf_error": detail[:500]})}')

    try:
        pdf_bytes, err = render_estimate_quotation_pdf_bytes(request, estimate)
    except Exception as exc:
        return _pdf_download_error_redirect(f'Could not generate PDF: {exc}')

    if not pdf_bytes:
        return _pdf_download_error_redirect(err or 'Could not generate PDF.')

    safe_name = ''.join(
        c for c in estimate.display_estimate_number if c.isalnum() or c in ('-', '_')
    ) or str(estimate.pk)
    from io import BytesIO

    from django.http import FileResponse

    filename = f'Quotation_{safe_name}.pdf'
    return FileResponse(
        BytesIO(pdf_bytes),
        as_attachment=True,
        filename=filename,
        content_type='application/pdf',
    )


def _get_estimate_revision_snapshot(request, pk, snapshot_id):
    """Load estimate + revision snapshot with view permission checks."""
    estimate = get_object_or_404(Estimate.objects.filter(is_active=True), pk=pk)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return None, None
    from apps.core.visibility import user_can_access_estimate

    if not user_can_access_estimate(request.user, estimate):
        messages.error(request, 'You do not have permission to view this estimate.')
        return None, None

    snapshot = get_object_or_404(
        EstimateRevisionSnapshot.objects.filter(estimate=estimate),
        pk=snapshot_id,
    )
    return estimate, snapshot


@login_required
def estimate_revision_detail(request, pk, snapshot_id):
    """Read-only view of a saved revision (line items and totals from snapshot JSON)."""
    estimate, snapshot = _get_estimate_revision_snapshot(request, pk, snapshot_id)
    if snapshot is None:
        return redirect('sales:estimate_list')

    from .revision_snapshot_render import revision_snapshot_detail_context

    context = {
        'estimate': estimate,
        'snapshot': snapshot,
        **revision_snapshot_detail_context(snapshot),
    }
    return render(request, 'sales/estimate_revision_snapshot.html', context)


@login_required
def estimate_revision_pdf(request, pk, snapshot_id):
    """View PDF for a revision; generates from snapshot data if not yet stored."""
    estimate, snapshot = _get_estimate_revision_snapshot(request, pk, snapshot_id)
    if snapshot is None:
        return redirect('sales:estimate_list')

    from .revision_snapshot_render import ensure_revision_snapshot_pdf

    if not ensure_revision_snapshot_pdf(request, snapshot):
        messages.warning(
            request,
            'Could not generate PDF for this revision. Open View for the saved details.',
        )
        return redirect('sales:estimate_revision_detail', pk=estimate.pk, snapshot_id=snapshot.pk)

    from django.http import FileResponse

    snapshot.refresh_from_db()
    return FileResponse(
        snapshot.pdf_file.open('rb'),
        content_type='application/pdf',
        as_attachment=False,
        filename=snapshot.pdf_file.name.rsplit('/', 1)[-1],
    )


@login_required
def estimate_proforma_pdf(request, pk):
    """Legacy full-estimate proforma; won quotations use partial proforma flow instead."""
    items_qs = EstimateItem.objects.select_related('inventory_item', 'tax_code').order_by('sort_order', 'id')
    estimate = get_object_or_404(
        Estimate.objects.select_related('customer', 'assigned_to', 'project').prefetch_related(
            Prefetch('items', queryset=items_qs)
        ),
        pk=pk,
    )

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_list')

    if estimate.status == 'quotation_won':
        messages.info(
            request,
            'Use Create Proforma Invoice on a won quotation to bill a percentage or fixed amount.',
        )
        return redirect('sales:estimate_detail', pk=pk)

    proforma_number = estimate.display_proforma_number
    context = _build_estimate_pdf_context(request, estimate)
    context.update({
        'document_heading': 'PROFORMA INVOICE',
        'document_number': proforma_number,
        'page_title': f'Proforma invoice — {proforma_number}',
        'print_button_label': 'Print proforma invoice',
        'show_pdf_status': False,
        'pdf_variant': 'proforma',
        'pdf_details_heading': 'Proforma invoice details',
        'pdf_date_label': 'Date',
    })
    return render(request, 'sales/estimate_pdf.html', context)


@login_required
@require_POST
def estimate_proforma_create(request, pk):
    """Create a partial proforma invoice from a won quotation (AJAX from modal)."""
    estimate = get_object_or_404(Estimate.objects.filter(is_active=True), pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)

    if estimate.status != 'quotation_won':
        return JsonResponse(
            {'ok': False, 'error': 'Proforma invoices can only be created for won quotations.'},
            status=400,
        )

    estimate.calculate_totals()
    estimate.refresh_from_db()

    from .proforma_form import apply_proforma_form_data

    proforma = EstimateProformaInvoice(
        estimate=estimate,
        proforma_number=EstimateProformaInvoice.allocate_number(estimate),
        created_by=request.user,
    )
    try:
        apply_proforma_form_data(proforma, estimate, request.POST)
    except ValueError as exc:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect('sales:estimate_detail', pk=pk)

    try:
        proforma.save()
    except Exception as exc:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': f'Could not save proforma: {exc}'}, status=500)
        messages.error(request, f'Could not save proforma: {exc}')
        return redirect('sales:estimate_detail', pk=pk)

    pdf_url = reverse('sales:estimate_proforma_invoice_pdf', kwargs={'pk': pk, 'proforma_pk': proforma.pk})
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'ok': True, 'pdf_url': pdf_url, 'proforma_number': proforma.proforma_number})
    return redirect('sales:estimate_proforma_invoice_pdf', pk=pk, proforma_pk=proforma.pk)


@login_required
def estimate_proforma_edit(request, pk, proforma_pk):
    """Edit an existing proforma invoice; save redirects to PDF."""
    estimate = get_object_or_404(Estimate.objects.filter(is_active=True), pk=pk)
    proforma = get_object_or_404(EstimateProformaInvoice, pk=proforma_pk, estimate=estimate)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_detail', pk=pk)

    if estimate.status != 'quotation_won':
        messages.error(request, 'Proforma invoices apply to won quotations only.')
        return redirect('sales:estimate_detail', pk=pk)

    if request.method == 'POST':
        estimate.calculate_totals()
        estimate.refresh_from_db()
        from .proforma_form import apply_proforma_form_data

        try:
            apply_proforma_form_data(proforma, estimate, request.POST)
            proforma.save()
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'Proforma {proforma.proforma_number} updated.')
            return redirect('sales:estimate_proforma_invoice_pdf', pk=pk, proforma_pk=proforma.pk)

    from .proforma_calculation import proforma_billing_limits

    billing_limits = proforma_billing_limits(estimate, exclude_proforma_pk=proforma.pk)
    return render(request, 'sales/proforma_invoice_edit.html', {
        'title': f'Edit {proforma.proforma_number}',
        'estimate': estimate,
        'proforma': proforma,
        'billing_limits': billing_limits,
    })


@login_required
def estimate_proforma_invoice_pdf(request, pk, proforma_pk):
    """Print/PDF for a partial proforma invoice created from a won quotation."""
    items_qs = EstimateItem.objects.select_related('inventory_item', 'tax_code').order_by('sort_order', 'id')
    estimate = get_object_or_404(
        Estimate.objects.select_related('customer', 'assigned_to', 'project').prefetch_related(
            Prefetch('items', queryset=items_qs)
        ),
        pk=pk,
    )
    proforma = get_object_or_404(EstimateProformaInvoice, pk=proforma_pk, estimate=estimate)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_list')

    context = _build_estimate_pdf_context(request, estimate, proforma_invoice=proforma)
    context.update({
        'document_heading': 'PROFORMA INVOICE',
        'document_number': proforma.proforma_number,
        'page_title': f'Proforma invoice — {proforma.proforma_number}',
        'print_button_label': 'Print proforma invoice',
        'show_pdf_status': False,
        'pdf_variant': 'proforma',
        'pdf_details_heading': 'Proforma invoice details',
        'pdf_date_label': 'Date',
        'proforma_single_line': True,
        'proforma_can_edit': (
            request.user.is_superuser
            or PermissionChecker.has_permission(request.user, 'sales', 'edit')
        ),
        'proforma_edit_url': reverse(
            'sales:estimate_proforma_edit', kwargs={'pk': pk, 'proforma_pk': proforma_pk}
        ),
    })
    return render(request, 'sales/estimate_pdf.html', context)


@login_required
@require_POST
def estimate_send_email(request, pk):
    """Email estimate: JSON API; attaches quotation PDF (same document as Estimate → PDF)."""

    from apps.purchase.email_outbound import (
        company_outgoing_from_email,
        email_sent_via_console,
        get_smtp_connection_or_default,
        outgoing_mail_configured,
        outgoing_mail_hint,
        validate_cc_addresses,
        validate_to_addresses,
    )

    items_qs = EstimateItem.objects.select_related('inventory_item', 'tax_code').order_by('sort_order', 'id')
    estimate = get_object_or_404(
        Estimate.objects.filter(is_active=True)
        .select_related('customer', 'assigned_to', 'project')
        .prefetch_related(Prefetch('items', queryset=items_qs)),
        pk=pk,
    )

    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'sales', 'edit')
    ):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)

    subject = (request.POST.get('subject') or '').strip()
    body = (request.POST.get('body') or '').strip()
    to_raw = request.POST.get('to', '')
    cc_raw = request.POST.get('cc', '')

    if not subject:
        return JsonResponse({'ok': False, 'error': 'Subject is required.'}, status=400)
    if not body:
        return JsonResponse({'ok': False, 'error': 'Message body is required.'}, status=400)

    try:
        to_list = validate_to_addresses(to_raw)
        cc_list = validate_cc_addresses(cc_raw)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    company = CompanySettings.get_settings()
    from apps.purchase.email_outbound import smtp_host_configuration_error

    smtp_err = smtp_host_configuration_error(company)
    if smtp_err:
        return JsonResponse({'ok': False, 'error': smtp_err}, status=400)
    if not outgoing_mail_configured(company):
        return JsonResponse(
            {'ok': False, 'error': outgoing_mail_hint(company) or 'Email is not configured.'},
            status=400,
        )

    pdf, pdf_err = render_estimate_quotation_pdf_bytes(request, estimate)
    if not pdf:
        return JsonResponse(
            {'ok': False, 'error': pdf_err or 'Could not generate PDF attachment.'},
            status=400,
        )

    from django.core.mail import EmailMessage

    connection = get_smtp_connection_or_default(company)
    from_email = company_outgoing_from_email(company)

    msg = EmailMessage(
        subject=subject,
        body=body,
        from_email=from_email,
        to=to_list,
        cc=cc_list,
        connection=connection,
    )
    msg.content_subtype = 'plain'
    safe_name = ''.join(
        c for c in estimate.display_estimate_number if c.isalnum() or c in ('-', '_')
    ) or str(estimate.pk)
    msg.attach(f'Quotation_{safe_name}.pdf', pdf, 'application/pdf')

    try:
        msg.send(fail_silently=False)
    except Exception as exc:
        from apps.purchase.email_outbound import smtp_host_configuration_error

        friendly = smtp_host_configuration_error(company, exc)
        detail = friendly or f'Could not send email: {exc}'
        return JsonResponse({'ok': False, 'error': detail}, status=502)

    if email_sent_via_console(company):
        return JsonResponse({
            'ok': True,
            'message': 'Email logged to the server console (development). Configure SMTP under Settings → Company for real delivery.',
        })
    return JsonResponse({'ok': True, 'message': 'Email sent.'})


@login_required
def estimate_set_status(request, pk):
    """POST: update estimate status from list (inline). Fields: status, next (optional relative URL)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    estimate = get_object_or_404(Estimate, pk=pk)

    status = request.POST.get('status')
    valid_statuses = [c[0] for c in Estimate.STATUS_CHOICES]
    if status not in valid_statuses:
        messages.error(request, 'Invalid status.')
        return redirect('sales:estimate_list')

    from .approval_rules import user_can_approve_estimate_status

    can_change_status = (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'sales', 'edit')
    )
    if status in ('approved', 'rejected') and user_can_approve_estimate_status(request.user, estimate):
        can_change_status = True

    if not can_change_status:
        messages.error(request, 'Permission denied.')
        return redirect('sales:estimate_list')

    if status in ('approved', 'rejected'):
        if not user_can_approve_estimate_status(request.user, estimate):
            messages.error(request, 'Only the configured estimate approver can approve or reject this estimate.')
            next_url = request.POST.get('next', '').strip()
            if next_url and next_url.startswith('/') and not next_url.startswith('//'):
                return redirect(next_url)
            return redirect('sales:estimate_detail', pk=pk)

    from .approval_rules import estimate_status_change_allowed

    if not estimate_status_change_allowed(
        estimate.status, status, user=request.user, estimate=estimate
    ):
        if status in ('quotation_won', 'quotation_lost'):
            from .approval_rules import user_can_mark_estimate_won_lost

            if estimate.status not in ('approved', 'under_negotiation'):
                messages.error(
                    request,
                    'Mark estimate won or lost only when the estimate is approved or under negotiation.',
                )
            elif not user_can_mark_estimate_won_lost(request.user, estimate):
                messages.error(
                    request,
                    'Only the salesperson assigned to this estimate can mark it won or lost.',
                )
            else:
                messages.error(request, 'That status change is not allowed.')
        elif status == 'draft' and estimate.status == 'quotation_won':
            messages.error(request, 'A won quotation cannot be reverted to draft.')
        else:
            messages.error(request, 'That status change is not allowed.')
        next_url = request.POST.get('next', '').strip()
        if next_url and next_url.startswith('/') and not next_url.startswith('//'):
            return redirect(next_url)
        return redirect('sales:estimate_detail', pk=pk)

    old_status = estimate.status
    rejection_reason = (request.POST.get('rejection_reason') or '').strip()

    from .estimate_status_change import (
        after_estimate_status_saved,
        apply_estimate_status_fields,
        validate_status_rejection_reason,
    )

    reason_error = validate_status_rejection_reason(status, old_status, rejection_reason)
    if reason_error:
        messages.error(request, reason_error)
        next_url = request.POST.get('next', '').strip()
        if next_url and next_url.startswith('/') and not next_url.startswith('//'):
            return redirect(next_url)
        return redirect('sales:estimate_detail', pk=pk)

    update_fields = apply_estimate_status_fields(
        estimate,
        new_status=status,
        old_status=old_status,
        user=request.user,
        rejection_reason=rejection_reason,
    )
    estimate.save(update_fields=update_fields)
    after_estimate_status_saved(
        estimate,
        new_status=status,
        old_status=old_status,
        user=request.user,
        rejection_reason=rejection_reason,
    )

    if status == 'quotation_won' and old_status != 'quotation_won':
        from .estimate_conversion import warn_on_quotation_won_if_b2b_incomplete

        warn = warn_on_quotation_won_if_b2b_incomplete(estimate)
        if warn:
            messages.warning(request, warn)

    status_display = dict(Estimate.STATUS_CHOICES).get(status, status)
    messages.success(request, f'Estimate {estimate.estimate_number} status updated to {status_display}.')

    next_url = request.POST.get('next', '').strip()
    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    return redirect('sales:estimate_detail', pk=pk)


@login_required
def inventory_item_json(request, pk):
    """JSON for populating estimate line from inventory item."""
    from apps.inventory.models import Item
    item = get_object_or_404(Item.usable(), pk=pk)
    return JsonResponse({
        'id': item.pk,
        'item_code': item.item_code,
        'name': item.name,
        'description': item.description or '',
        'selling_price': str(item.selling_price),
        'minimum_selling_price': str(item.get_effective_minimum_selling_price()),
        'maximum_selling_price': str(item.get_effective_maximum_selling_price()),
        'tax_code_id': item.tax_code_id,
    })


# ============ INVOICE VIEWS ============

from .picker_labels import invoice_project_option_label


def _invoice_form_project_context():
    """JSON data for invoice form project filtering by customer."""
    from apps.projects.models import Project

    projects = list(
        Project.objects.filter(is_active=True)
        .exclude(status='cancelled')
        .select_related('customer')
        .order_by('-created_at')
        .values(
            'id',
            'customer_id',
            'project_code',
            'name',
            'customer__company',
            'customer__name',
        )
    )
    inventory_items = _invoice_inventory_items_data()
    return {
        'invoice_project_options_json': json.dumps(
            [
                {
                    'id': p['id'],
                    'customer_id': p['customer_id'],
                    'label': invoice_project_option_label(p),
                }
                for p in projects
            ],
            cls=DjangoJSONEncoder,
        ),
        'invoice_inventory_items_data': inventory_items,
        'invoice_inventory_items_json': json.dumps(inventory_items, cls=DjangoJSONEncoder),
    }


def _invoice_terms_templates_context():
    """Active invoice terms templates for the invoice form dropdown."""
    from apps.settings_app.models import InvoiceTermsTemplate

    templates = list(
        InvoiceTermsTemplate.objects.filter(is_active=True)
        .order_by('sort_order', 'name')
        .values('id', 'name', 'body', 'is_default')
    )
    return {
        'invoice_terms_templates_json': json.dumps(templates, cls=DjangoJSONEncoder),
    }


def _invoice_stamp_context():
    from apps.settings_app.models import CompanySettings

    cs = CompanySettings.get_settings()
    return {
        'company_invoice_stamp_url': (
            cs.invoice_stamp_image.url if cs.invoice_stamp_image else ''
        ),
    }


def _invoice_income_accounts():
    """Leaf GL accounts for the per-line revenue picker, plus the mapped
    default sales-revenue account id (pre-selected on new lines)."""
    from apps.finance.models import Account, AccountMapping
    parent_ids = (
        Account.objects.filter(is_active=True, parent__isnull=False)
        .values_list('parent_id', flat=True)
    )
    accounts = list(
        Account.objects.filter(is_active=True)
        .exclude(pk__in=list(parent_ids))
        .order_by('code')
        .values('id', 'code', 'name')
    )
    default = AccountMapping.get_account('sales_invoice_revenue', raise_error=False)
    return accounts, (default.pk if default else None)


class InvoiceListView(PermissionRequiredMixin, ListView):
    """List all invoices."""
    model = Invoice
    template_name = 'sales/invoice_list.html'
    context_object_name = 'invoices'
    module_name = 'sales'
    permission_type = 'view'
    paginate_by = 25

    def get(self, request, *args, **kwargs):
        if request.GET.get('export') == 'csv':
            return self._export_csv()
        return super().get(request, *args, **kwargs)

    def _export_csv(self):
        from .unpaid_invoices import invoices_csv_response

        if not (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'sales', 'view')
        ):
            return HttpResponseForbidden('Permission denied.')
        qs = self.get_queryset()
        filename = f'invoices_{date.today().isoformat()}.csv'
        balance_filter = self._invoice_list_balance_filter()
        if balance_filter == 'outstanding':
            filename = f'unpaid_invoices_{date.today().isoformat()}.csv'
        return invoices_csv_response(qs, filename=filename)

    def _invoice_list_balance_filter(self):
        """Legacy ?unpaid=1 maps to status=outstanding."""
        status = (self.request.GET.get('status') or '').strip()
        if self.request.GET.get('unpaid') == '1':
            return 'outstanding'
        if status in ('outstanding', 'paid_in_full'):
            return status
        return ''
    
    def get_queryset(self):
        from .unpaid_invoices import paid_in_full_invoices_queryset, unpaid_invoices_queryset

        queryset = Invoice.objects.filter(is_active=True).select_related(
            'customer', 'customer__assigned_salesperson', 'estimate'
        )
        balance_filter = self._invoice_list_balance_filter()
        status = (self.request.GET.get('status') or '').strip()

        if balance_filter == 'outstanding':
            queryset = unpaid_invoices_queryset(queryset)
        elif balance_filter == 'paid_in_full':
            queryset = paid_in_full_invoices_queryset(queryset)
        else:
            queryset = queryset.order_by('-created_at')
            if status:
                queryset = queryset.filter(status=status)
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(invoice_number__icontains=search) |
                Q(customer__name__icontains=search) |
                Q(customer__company__icontains=search)
            )

        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .unpaid_invoices import INVOICE_LIST_BALANCE_FILTERS

        balance_filter = self._invoice_list_balance_filter()
        unpaid_only = balance_filter == 'outstanding'
        context['balance_filter_choices'] = INVOICE_LIST_BALANCE_FILTERS
        context['balance_filter'] = balance_filter
        status = (self.request.GET.get('status') or '').strip()
        context['status_filter'] = status if status not in ('outstanding', 'paid_in_full') else ''
        context['title'] = 'Unpaid Invoices' if unpaid_only else 'Invoices'
        context['unpaid_only'] = unpaid_only
        context['customers'] = Customer.objects.filter(is_active=True)
        context['status_choices'] = Invoice.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'create'
        )
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'edit'
        )
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'delete'
        )
        context['today'] = date.today().isoformat()
        
        # Summary stats (respect unpaid filter when active)
        invoices = self.get_queryset()
        context['invoice_count'] = invoices.count()
        context['total_invoiced'] = invoices.aggregate(Sum('total_amount'))['total_amount__sum'] or 0
        context['total_paid'] = invoices.aggregate(Sum('paid_amount'))['paid_amount__sum'] or 0
        context['total_outstanding'] = context['total_invoiced'] - context['total_paid']

        export_params = self.request.GET.copy()
        export_params['export'] = 'csv'
        context['export_csv_url'] = f"{reverse('sales:invoice_list')}?{export_params.urlencode()}"
        
        return context


class InvoiceCreateView(CreatePermissionMixin, CreateView):
    """Create a new invoice."""
    model = Invoice
    form_class = InvoiceForm
    template_name = 'sales/invoice_form.html'
    success_url = reverse_lazy('sales:invoice_list')
    module_name = 'sales'

    def get_initial(self):
        initial = super().get_initial()
        initial['invoice_date'] = date.today()
        project_pk = self.request.GET.get('project')
        if project_pk:
            from apps.projects.models import Project

            proj = Project.objects.filter(pk=project_pk, is_active=True).only('customer_id').first()
            if proj:
                initial['project'] = proj.pk
                if proj.customer_id:
                    initial['customer'] = proj.customer_id
        estimate_pk = self.request.GET.get('estimate')
        if estimate_pk:
            initial['estimate'] = estimate_pk
            est = Estimate.objects.filter(pk=estimate_pk).only(
                'customer_id',
                'project_id',
                'prices_include_vat',
                'discount_type',
                'discount_value',
                'round_off',
                'prepared_by',
            ).first()
            if est:
                if est.customer_id:
                    initial['customer'] = est.customer_id
                if est.project_id:
                    initial['project'] = est.project_id
                initial['prices_include_vat'] = est.prices_include_vat
                initial['discount_type'] = est.discount_type
                initial['discount_value'] = est.discount_value
                initial['round_off'] = est.round_off or Decimal('0.00')
                if (est.prepared_by or '').strip():
                    initial['prepared_by'] = est.prepared_by
        customer_pk = self.request.GET.get('customer')
        if customer_pk and str(customer_pk).isdigit() and 'customer' not in initial:
            initial['customer'] = int(customer_pk)
        if 'prices_include_vat' not in initial:
            initial['prices_include_vat'] = default_prices_include_vat()
        u = self.request.user
        initial.setdefault('prepared_by', (u.get_full_name() or '').strip() or u.username)
        return initial

    def _project_pk_from_request(self):
        raw = self.request.GET.get('project') or self.request.POST.get('return_project_id')
        if raw and str(raw).isdigit():
            return int(raw)
        return None
    
    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode

        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Invoice'
        context['today'] = date.today().isoformat()
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = get_default_estimate_csv_tax_code()
        context['income_accounts'], context['default_income_account_id'] = _invoice_income_accounts()
        prefill_rows = []
        billing_caps = None
        project_pk = self._project_pk_from_request()
        proj = None
        source_estimate = None

        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = PrefilledInvoiceItemCreateFormSet(self.request.POST)
            else:
                if project_pk:
                    from apps.projects.member_roles import get_project_source_estimate
                    from apps.projects.models import Project

                    proj = (
                        Project.objects.filter(pk=project_pk, is_active=True)
                        .select_related('customer')
                        .first()
                    )
                estimate_pk = self.request.GET.get('estimate')
                if estimate_pk and str(estimate_pk).isdigit():
                    source_estimate = (
                        Estimate.objects.filter(pk=int(estimate_pk), is_active=True)
                        .prefetch_related('items')
                        .first()
                    )
                elif proj:
                    source_estimate = get_project_source_estimate(proj)

                if proj and source_estimate:
                    from .project_invoice_billing import (
                        build_invoice_prefill_from_estimate,
                        project_billing_caps,
                    )

                    billing_caps = project_billing_caps(proj, source_estimate)
                    prefill_rows = build_invoice_prefill_from_estimate(
                        source_estimate, proj
                    )
                elif proj:
                    from .project_invoice_billing import project_billing_caps
                    from apps.finance.models import TaxCode

                    billing_caps = project_billing_caps(proj, None)
                    remaining = billing_caps['remaining_to_bill']
                    if remaining > 0:
                        default_tax = TaxCode.objects.filter(is_active=True, is_default=True).first()
                        prefill_rows = [
                            {
                                'description': (
                                    f'Project {proj.project_code} — remaining contract balance'
                                ),
                                'quantity': Decimal('1'),
                                'unit_price': remaining,
                                'tax_code': default_tax.pk if default_tax else None,
                            }
                        ]

                context['items_formset'] = PrefilledInvoiceItemCreateFormSet(
                    prefill_rows=prefill_rows or None,
                )
        else:
            context['items_formset'] = kwargs['items_formset']
        context.update(_invoice_form_project_context())
        context.update(_invoice_terms_templates_context())
        context.update(_invoice_stamp_context())
        context['prices_include_vat_editable'] = True
        if project_pk and proj is None:
            from apps.projects.models import Project

            proj = (
                Project.objects.filter(pk=project_pk, is_active=True)
                .select_related('customer')
                .first()
            )
        if proj:
            from apps.projects.project_receipt_metrics import project_linked_invoice_payment_summary

            context['invoice_from_project'] = proj
            context['invoice_from_project_summary'] = project_linked_invoice_payment_summary(proj)
            context['invoice_preselect_project_id'] = proj.pk
            context['invoice_return_project_id'] = proj.pk
        if billing_caps:
            context['invoice_project_billing_caps'] = billing_caps
            context['invoice_max_remaining_bill'] = float(billing_caps['remaining_to_bill'])
        if source_estimate and not self.request.POST:
            context['invoice_prefill_estimate'] = source_estimate
        customer_id = None
        if self.request.POST:
            raw = (self.request.POST.get('customer') or '').strip()
            customer_id = int(raw) if raw.isdigit() else None
        elif context.get('form') is not None:
            customer_id = context['form']['customer'].value()
        context['invoice_assigned_salesman'] = _invoice_assigned_salesman_label(customer_id)
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.get_form()
        items_formset = PrefilledInvoiceItemCreateFormSet(request.POST)
        
        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        sync_document_line_vat_flags(self.object)
        self.object.calculate_totals()
        from apps.advances.pending import create_pending_customer_applications
        for w in create_pending_customer_applications(self.object, self.request):
            messages.warning(self.request, w)
        from apps.core.document_signatures import apply_signature_post
        apply_signature_post(self.object, self.request)
        from apps.core.audit import audit_invoice_create
        audit_invoice_create(self.object, self.request.user, request=self.request)
        messages.success(self.request, f'Invoice {self.object.invoice_number} created successfully.')
        inv = self.object
        est = inv.estimate if inv.estimate_id else None
        if est and est.assigned_to_id:
            link = reverse('sales:invoice_detail', kwargs={'pk': inv.pk})
            notify_if_new_assignee(
                est.assigned_to,
                self.request.user,
                f'Invoice created: {inv.invoice_number}',
                f'From estimate {est.estimate_number} — {inv.customer.name}' if inv.customer else inv.invoice_number,
                link,
            )
        return_project_pk = self._project_pk_from_request()
        if return_project_pk:
            return redirect('projects:project_detail', pk=return_project_pk)
        return redirect(self.success_url)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class InvoiceUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit an invoice - only draft invoices can be edited."""
    model = Invoice
    form_class = InvoiceForm
    template_name = 'sales/invoice_form.html'
    module_name = 'sales'
    
    def get_object(self, queryset=None):
        from .invoice_approval_rules import user_can_edit_invoice

        obj = super().get_object(queryset)
        # Block editing posted invoices
        if obj.status not in ('draft', 'rejected'):
            messages.error(self.request, 'Posted invoices cannot be edited. Only draft invoices are editable.')
            return None
        if not user_can_edit_invoice(self.request.user, obj):
            messages.error(self.request, 'This tax invoice is pending approval and cannot be edited.')
            return None
        return obj
    
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object is None:
            return redirect('sales:invoice_list')
        return super().get(request, *args, **kwargs)
    
    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Invoice: {self.object.invoice_number}'
        context['today'] = date.today().isoformat()
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = get_default_estimate_csv_tax_code()
        context['income_accounts'], context['default_income_account_id'] = _invoice_income_accounts()
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = InvoiceItemFormSet(self.request.POST, instance=self.object)
            else:
                context['items_formset'] = InvoiceItemFormSet(instance=self.object)
        else:
            context['items_formset'] = kwargs['items_formset']
        context.update(_invoice_form_project_context())
        context.update(_invoice_terms_templates_context())
        context.update(_invoice_stamp_context())
        context['prices_include_vat_editable'] = self.object.status in ('draft', 'rejected')
        customer_id = self.object.customer_id
        if self.request.POST:
            raw = (self.request.POST.get('customer') or '').strip()
            if raw.isdigit():
                customer_id = int(raw)
        context['invoice_assigned_salesman'] = _invoice_assigned_salesman_label(customer_id)
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object is None:
            return redirect('sales:invoice_list')
        form = self.get_form()
        items_formset = InvoiceItemFormSet(request.POST, instance=self.object)

        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)

    def form_valid(self, form, items_formset):
        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        sync_document_line_vat_flags(self.object)
        self.object.calculate_totals()
        from apps.core.document_signatures import apply_signature_post
        apply_signature_post(self.object, self.request)
        self.object.refresh_from_db()
        messages.success(self.request, f'Invoice {self.object.invoice_number} updated successfully.')
        return redirect('sales:invoice_detail', pk=self.object.pk)

    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class InvoiceDetailView(PermissionRequiredMixin, DetailView):
    """View invoice details."""
    model = Invoice
    template_name = 'sales/invoice_detail.html'
    context_object_name = 'invoice'
    module_name = 'sales'
    permission_type = 'view'

    def get_queryset(self):
        from apps.projects.models import ProjectInvoice

        return (
            super()
            .get_queryset()
            .select_related(
                'customer',
                'customer__assigned_salesperson',
                'estimate',
                'created_by',
                'updated_by',
                'approval_submitted_by',
                'journal_entry',
            )
            .prefetch_related(
                Prefetch(
                    'items',
                    queryset=InvoiceItem.objects.select_related('inventory_item').order_by('id'),
                ),
                Prefetch(
                    'project_links',
                    queryset=ProjectInvoice.objects.filter(is_active=True).select_related('project'),
                ),
            )
        )
    
    def get_context_data(self, **kwargs):
        from .invoice_activity import build_invoice_activity
        from .invoice_project_link import get_invoice_project

        context = super().get_context_data(**kwargs)
        context['title'] = f'Invoice: {self.object.invoice_number}'
        context['linked_project'] = get_invoice_project(self.object)
        has_permission = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'sales', 'edit'
        )
        from apps.advances.pending import invoice_advance_context
        context.update(invoice_advance_context(self.object, has_permission))
        from .invoice_approval_rules import (
            user_can_act_on_invoice,
            user_can_edit_invoice,
            user_can_post_invoice,
            user_can_submit_invoice,
        )
        # Only allow editing draft invoices (not while pending approval)
        context['can_edit'] = user_can_edit_invoice(self.request.user, self.object)
        context['can_submit_approval'] = user_can_submit_invoice(self.request.user, self.object)
        context['can_approve_invoice'] = user_can_act_on_invoice(self.request.user, self.object)
        from apps.core.document_signatures import user_display_name
        context['signature_user_name'] = user_display_name(self.request.user)
        context['invoice_submit_url'] = reverse('sales:invoice_submit_approval', args=[self.object.pk])
        context['invoice_approve_url'] = reverse('sales:invoice_approve', args=[self.object.pk])
        # Allow posting draft invoices (after approval when configured)
        context['can_post'] = user_can_post_invoice(self.request.user, self.object)
        from .invoice_stock import invoice_stock_shortages
        context['stock_shortages'] = (
            invoice_stock_shortages(self.object)
            if self.object.status in Invoice.PRE_ACCOUNTING_STATUSES else []
        )
        from apps.inventory.models import StockMovement
        context['stock_movements'] = StockMovement.objects.filter(
            reference=self.object.invoice_number, source__in=('sales', 'return'), stock_applied=True,
        ).select_related('item', 'warehouse').order_by('pk')
        from .models import CreditNote
        context['can_create_credit_note'] = (
            has_permission
            and self.object.status in CreditNote.CREDITABLE_INVOICE_STATUSES
        )
        context['tax_credit_notes'] = self.object.tax_credit_notes.filter(is_active=True).order_by('-created_at')
        context['tax_credit_notes_total'] = CreditNote.posted_total_for_invoice(self.object)
        
        context['invoice_activity'] = build_invoice_activity(self.object)

        from datetime import date
        from apps.advances.forms import CustomerAdvanceForm
        from apps.advances.models import CustomerAdvance

        customer = self.object.customer
        linked_project = context['linked_project']
        context['customer_advances'] = CustomerAdvance.objects.filter(
            customer=customer, is_active=True
        ).select_related('bank_account', 'project', 'journal_entry').order_by('-date')
        advance_form = CustomerAdvanceForm(
            initial={
                'date': date.today(),
                'reference': f'Re: {self.object.invoice_number}',
                **({'project': linked_project.pk} if linked_project else {}),
            },
            customer=customer,
            user=self.request.user,
        )
        advance_form.customer = customer
        context['advance_form'] = advance_form
        context['can_create_advance'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'crm', 'create')
            or PermissionChecker.has_permission(self.request.user, 'crm', 'edit')
            or PermissionChecker.has_permission(self.request.user, 'sales', 'edit')
        )
        context['can_edit_advance'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'crm', 'edit'
        )
        context['advance_form_action'] = reverse(
            'advances:customer_advance_invoice_tab',
            args=[self.object.pk],
        )

        from apps.finance.models import Payment

        context['invoice_payments'] = (
            Payment.objects.filter(
                invoice=self.object,
                payment_type='received',
                status='confirmed',
            )
            .select_related('bank_account', 'journal_entry')
            .order_by('-payment_date', '-pk')
        )
        context['can_receive_payment'] = (
            has_permission
            and self.object.status not in Invoice.PRE_ACCOUNTING_STATUSES
            and self.object.balance > 0
        )
        latest_payment = context['invoice_payments'].first() if context['invoice_payments'] else None
        context['latest_invoice_payment'] = latest_payment
        context['show_receipt_vouchers'] = (
            self.object.status not in Invoice.PRE_ACCOUNTING_STATUSES
            and (context['invoice_payments'] or context['can_receive_payment'])
        )
        context['can_toggle_stamp'] = has_permission
        context.update(_invoice_stamp_context())

        return context


@login_required
def invoice_delete(request, pk):
    """Soft delete an invoice."""
    invoice = get_object_or_404(Invoice, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'delete'):
        invoice.is_active = False
        invoice.save()
        messages.success(request, f'Invoice {invoice.invoice_number} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('sales:invoice_list')


@login_required
@require_POST
def invoice_toggle_stamp(request, pk):
    """Show or hide the company stamp on this invoice PDF."""
    invoice = get_object_or_404(Invoice, pk=pk)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_detail', pk=pk)

    raw = request.POST.get('show_stamp_on_pdf', '0')
    if isinstance(raw, list):
        raw = raw[-1]
    show = str(raw).strip().lower() in {'1', 'true', 'on', 'yes'}
    if invoice.show_stamp_on_pdf != show:
        invoice.show_stamp_on_pdf = show
        invoice.save(update_fields=['show_stamp_on_pdf'])
    if show:
        messages.success(request, 'Stamp will show on the invoice PDF.')
    else:
        messages.success(request, 'Stamp is hidden on the invoice PDF.')
    return redirect('sales:invoice_detail', pk=pk)


@login_required
def invoice_post(request, pk):
    """
    Post invoice to accounting - creates journal entry.
    Debit AR, Credit Sales, Credit VAT Payable
    """
    from apps.core.audit import audit_invoice_post
    
    if request.method != 'POST':
        messages.error(request, 'Invalid request method.')
        return redirect('sales:invoice_detail', pk=pk)
    
    invoice = get_object_or_404(Invoice, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_list')
    
    if invoice.status not in Invoice.POSTABLE_STATUSES:
        messages.error(request, 'Only draft or approved invoices can be posted to accounting.')
        return redirect('sales:invoice_detail', pk=pk)

    from .invoice_approval_rules import user_can_post_invoice
    if not user_can_post_invoice(request.user, invoice):
        messages.error(request, 'This tax invoice must be approved before it can be posted.')
        return redirect('sales:invoice_detail', pk=pk)
    
    try:
        journal = invoice.post_to_accounting(user=request.user)
        # Audit log with IP address
        audit_invoice_post(invoice, request.user, request=request)
        messages.success(request, f'Invoice {invoice.invoice_number} posted to accounting. Journal: {journal.entry_number}')
        _applied, _adv_errs = getattr(invoice, '_advance_apply_result', ([], []))
        for _a in _applied:
            messages.success(request, f'Advance applied — {_a}.')
        for _e in _adv_errs:
            messages.warning(request, f'Advance not applied — {_e}')
    except ValidationError as e:
        for msg in e.messages:
            messages.error(request, msg)
    except Exception as e:
        import traceback
        traceback.print_exc()
        messages.error(request, f'Error posting invoice: {e}')
    
    return redirect('sales:invoice_detail', pk=pk)


@login_required
@require_POST
def invoice_submit_approval(request, pk):
    from apps.settings_app.models import ApprovalConfiguration
    from .invoice_approval_rules import user_can_submit_invoice

    invoice = get_object_or_404(Invoice, pk=pk)
    if not user_can_submit_invoice(request.user, invoice):
        messages.error(request, 'This tax invoice cannot be submitted for approval.')
        return redirect('sales:invoice_detail', pk=pk)
    from apps.core.document_signatures import apply_signature_post, user_display_name
    apply_signature_post(invoice, request)
    if not (invoice.prepared_by or '').strip():
        invoice.prepared_by = user_display_name(request.user)
        invoice.save(update_fields=['prepared_by', 'updated_at'])
    if not invoice.prepared_by_signature:
        messages.error(request, 'Sign as Prepared by before submitting this tax invoice for approval.')
        return redirect('sales:invoice_detail', pk=pk)
    invoice.approval_status = 'pending'
    invoice.status = 'pending_approval'
    invoice.approval_submitted_at = timezone.now()
    invoice.approval_submitted_by = request.user
    invoice.approval_rejection_reason = ''
    invoice.save(update_fields=[
        'status', 'approval_status', 'approval_submitted_at', 'approval_submitted_by',
        'approval_rejection_reason', 'updated_at',
    ])
    ApprovalConfiguration.notify_approver(invoice, 'invoice')
    messages.success(request, f'Tax invoice {invoice.invoice_number} submitted for approval.')
    return redirect('sales:invoice_detail', pk=pk)


@login_required
@require_POST
def invoice_approve(request, pk):
    from apps.core.notification_utils import notify_user
    from apps.settings_app.models import ApprovalAuditLog
    from .invoice_approval_rules import user_can_act_on_invoice

    invoice = get_object_or_404(Invoice, pk=pk)
    if not user_can_act_on_invoice(request.user, invoice):
        messages.error(request, 'Only the configured approver can approve this tax invoice.')
        return redirect('sales:invoice_detail', pk=pk)
    from apps.core.document_signatures import apply_signature_post
    apply_signature_post(invoice, request, default_approved_by=request.user)
    if not invoice.approved_by_signature:
        messages.error(request, 'Sign in the box to approve this tax invoice.')
        return redirect('sales:invoice_detail', pk=pk)
    invoice.approval_status = 'approved'
    invoice.status = 'approved'
    invoice.approval_rejection_reason = ''
    invoice.save(update_fields=['status', 'approval_status', 'approval_rejection_reason', 'updated_at'])
    ApprovalAuditLog.objects.create(
        module='invoice',
        reference=invoice.invoice_number,
        approver=request.user,
        action='approve',
        comment='',
    )
    notify_user(
        invoice.approval_submitted_by or invoice.created_by,
        f'Tax invoice {invoice.invoice_number} approved',
        f'{invoice.invoice_number} was approved and can now be posted to accounting.',
        reverse('sales:invoice_detail', kwargs={'pk': invoice.pk}),
    )
    messages.success(request, f'Tax invoice {invoice.invoice_number} approved. You can now post it to accounting.')
    return redirect('sales:invoice_detail', pk=pk)


@login_required
@require_POST
def invoice_save_signatures(request, pk):
    from apps.core.document_signatures import apply_signature_post
    from .invoice_approval_rules import user_can_act_on_invoice

    invoice = get_object_or_404(Invoice, pk=pk)
    if invoice.status == 'cancelled':
        messages.error(request, 'Cannot update signatures on a cancelled invoice.')
        return redirect('sales:invoice_detail', pk=pk)
    can_save = (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'sales', 'edit')
        or user_can_act_on_invoice(request.user, invoice)
    )
    if not can_save:
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_detail', pk=pk)
    apply_signature_post(invoice, request)
    messages.success(request, 'Signatures saved.')
    return redirect('sales:invoice_detail', pk=pk)


@login_required
@require_POST
def invoice_reject(request, pk):
    from apps.core.notification_utils import notify_user
    from apps.settings_app.models import ApprovalAuditLog
    from .invoice_approval_rules import user_can_act_on_invoice

    invoice = get_object_or_404(Invoice, pk=pk)
    if not user_can_act_on_invoice(request.user, invoice):
        messages.error(request, 'Only the configured approver can reject this tax invoice.')
        return redirect('sales:invoice_detail', pk=pk)
    comment = (request.POST.get('comment') or '').strip()
    invoice.approval_status = 'rejected'
    invoice.status = 'rejected'
    invoice.approval_rejection_reason = comment
    invoice.save(update_fields=['status', 'approval_status', 'approval_rejection_reason', 'updated_at'])
    ApprovalAuditLog.objects.create(
        module='invoice',
        reference=invoice.invoice_number,
        approver=request.user,
        action='reject',
        comment=comment,
    )
    notify_user(
        invoice.approval_submitted_by or invoice.created_by,
        f'Tax invoice {invoice.invoice_number} rejected',
        comment or f'{invoice.invoice_number} was rejected. Correct it and submit again.',
        reverse('sales:invoice_detail', kwargs={'pk': invoice.pk}),
    )
    messages.success(request, f'Tax invoice {invoice.invoice_number} rejected.')
    return redirect('sales:invoice_detail', pk=pk)


@login_required
def invoice_update_status(request, pk, status):
    """Update invoice status."""
    if request.method != 'POST':
        messages.error(request, 'Invalid request method.')
        return redirect('sales:invoice_detail', pk=pk)
    
    invoice = get_object_or_404(Invoice, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_detail', pk=pk)
    
    valid_statuses = ['sent', 'paid', 'partial', 'overdue', 'cancelled']
    if status not in valid_statuses:
        messages.error(request, 'Invalid status.')
        return redirect('sales:invoice_detail', pk=pk)
    
    # Don't allow changing unposted invoices - they need to be posted first
    if invoice.status in Invoice.PRE_ACCOUNTING_STATUSES:
        messages.error(request, 'Please post the invoice to accounting first.')
        return redirect('sales:invoice_detail', pk=pk)
    
    old_status = invoice.status
    invoice.status = status
    invoice.save()
    
    status_display = dict(Invoice.STATUS_CHOICES).get(status, status)
    messages.success(request, f'Invoice {invoice.invoice_number} status updated to {status_display}.')
    
    return redirect('sales:invoice_detail', pk=pk)


@login_required
def invoice_pdf(request, pk):
    """
    Generate FTA-compliant Tax Invoice PDF.
    UAE VAT Requirements per FTA guidelines:
    - Seller details (Name, Address, TRN)
    - Buyer details (Name, Address, TRN if B2B)
    - Invoice number and date
    - Description of goods/services
    - Quantity and unit price
    - VAT rate and amount
    - Total amount in AED
    """
    from django.http import HttpResponse
    
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer', 'customer__assigned_salesperson', 'estimate').prefetch_related(
            Prefetch(
                'items',
                queryset=InvoiceItem.objects.select_related('inventory_item').order_by('id'),
            ),
        ),
        pk=pk,
    )
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_list')
    
    # Convert amount to words (simple implementation)
    def number_to_words(n):
        """Convert number to words (simplified English)."""
        ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
                'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen', 
                'Seventeen', 'Eighteen', 'Nineteen']
        tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']
        
        if n < 20:
            return ones[n]
        elif n < 100:
            return tens[n // 10] + ('' if n % 10 == 0 else ' ' + ones[n % 10])
        elif n < 1000:
            return ones[n // 100] + ' Hundred' + ('' if n % 100 == 0 else ' and ' + number_to_words(n % 100))
        elif n < 1000000:
            return number_to_words(n // 1000) + ' Thousand' + ('' if n % 1000 == 0 else ' ' + number_to_words(n % 1000))
        elif n < 1000000000:
            return number_to_words(n // 1000000) + ' Million' + ('' if n % 1000000 == 0 else ' ' + number_to_words(n % 1000000))
        return str(n)
    
    try:
        amount_whole = int(invoice.total_amount)
        amount_decimal = int((invoice.total_amount - amount_whole) * 100)
        amount_words = number_to_words(amount_whole)
        if amount_decimal > 0:
            amount_words += f" and {amount_decimal}/100"
        amount_words += " Dirhams Only"
    except:
        amount_words = ""
    
    vat_summary = invoice.build_vat_summary()

    from apps.core.pdf_branding import (
        compact_pdf_header_for_invoice,
        merge_pdf_branding_with_compact_header,
        pdf_media_absolute_url,
        write_weasyprint_pdf,
    )
    from .invoice_terms import invoice_terms_for_pdf

    output_format = request.GET.get('format', 'html')
    for_weasy = output_format == 'pdf'
    from apps.core.document_signatures import pdf_signature_context

    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'invoice': invoice,
            'amount_words': amount_words,
            'vat_summary': vat_summary,
            'invoice_terms_text': invoice_terms_for_pdf(invoice),
            'is_pdf': True,
            **pdf_signature_context(request, invoice, for_weasyprint=for_weasy),
        },
        compact_pdf_header_for_invoice(invoice),
        for_weasyprint=for_weasy,
    )
    if not invoice.show_stamp_on_pdf:
        context['invoice_stamp_url'] = ''
    elif not context.get('invoice_stamp_url'):
        stamp_field = getattr(context.get('company'), 'invoice_stamp_image', None)
        context['invoice_stamp_url'] = pdf_media_absolute_url(
            request, stamp_field, for_weasyprint=for_weasy
        )
    
    # Check if we should return HTML (for browser print) or try PDF generation
    if output_format == 'pdf':
        # Try to generate actual PDF using weasyprint
        try:
            from django.template.loader import get_template

            template = get_template('sales/invoice_pdf.html')
            html_string = template.render(context)
            pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
            
            from io import BytesIO

            from django.http import FileResponse

            safe_name = ''.join(
                c for c in str(invoice.invoice_number) if c.isalnum() or c in ('-', '_')
            ) or str(invoice.pk)
            return FileResponse(
                BytesIO(pdf),
                as_attachment=True,
                filename=f'Invoice_{safe_name}.pdf',
                content_type='application/pdf',
            )

        except ImportError:
            # WeasyPrint not installed, fall back to HTML
            messages.info(request, 'PDF generation requires WeasyPrint. Showing printable HTML version.')
            return render(request, 'sales/invoice_pdf.html', context)
        except Exception as exc:
            messages.warning(request, f'PDF generation failed ({exc}). Showing printable HTML version.')
            return render(request, 'sales/invoice_pdf.html', context)
    
    # Return printable HTML version
    return render(request, 'sales/invoice_pdf.html', context)



# ============ PAYMENT RECEIPT FOR INVOICE ============

@login_required
def invoice_receive_payment(request, pk):
    """
    Record payment received for an invoice.
    SAP/Oracle Standard: Payment creates clearing entry for AR.
    
    Dr Bank
    Cr Accounts Receivable
    """
    from apps.finance.models import (
        Payment, BankAccount, JournalEntry, JournalEntryLine, 
        Account, AccountType, AccountMapping
    )
    
    invoice = get_object_or_404(Invoice, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_detail', pk=pk)
    
    # Invoice must be posted first
    if invoice.status in Invoice.PRE_ACCOUNTING_STATUSES:
        messages.error(request, 'Invoice must be posted to accounting before receiving payment.')
        return redirect('sales:invoice_detail', pk=pk)
    
    # Check if already fully paid
    if invoice.balance <= 0:
        messages.error(request, 'Invoice is already fully paid.')
        return redirect('sales:invoice_detail', pk=pk)
    
    if request.method == 'POST':
        # Get payment details
        amount = request.POST.get('amount')
        payment_method = request.POST.get('payment_method', 'bank')
        bank_account_id = request.POST.get('bank_account')
        payment_date = request.POST.get('payment_date')
        reference = request.POST.get('reference', '')
        cheque_number = request.POST.get('cheque_number', '').strip()
        cheque_bank = request.POST.get('cheque_bank', '').strip()
        cheque_date_raw = request.POST.get('cheque_date', '')
        cash_account_id = request.POST.get('cash_account')
        
        try:
            amount = Decimal(amount)
            if amount <= 0:
                raise ValueError("Amount must be positive")
            if amount > invoice.balance:
                messages.warning(request, f'Amount exceeds balance. Adjusted to {invoice.balance}')
                amount = invoice.balance
        except (ValueError, InvalidOperation) as e:
            messages.error(request, f'Invalid amount: {e}')
            return redirect('sales:invoice_detail', pk=pk)
        
        # Get bank account (required for bank transfer and cheque)
        bank_account = None
        if payment_method in ('bank', 'cheque', 'card'):
            if bank_account_id:
                bank_account = BankAccount.objects.filter(pk=bank_account_id, is_active=True).first()
                if not bank_account:
                    messages.error(request, 'Invalid bank account selected.')
                    return redirect('sales:invoice_detail', pk=pk)
            elif payment_method == 'bank':
                from apps.finance.payment_accounts import bank_accounts_qs
                bank_account = bank_accounts_qs().first()
            if payment_method in ('bank', 'cheque') and not bank_account:
                messages.error(request, 'Bank account is required for bank transfer and cheque payments.')
                return redirect('sales:invoice_detail', pk=pk)
        
        # Parse payment date
        from datetime import datetime
        try:
            if payment_date:
                payment_date = datetime.strptime(payment_date, '%Y-%m-%d').date()
            else:
                payment_date = date.today()
        except ValueError:
            payment_date = date.today()

        # Parse optional cheque date (cheque method only)
        cheque_date = None
        if payment_method == 'cheque' and cheque_date_raw:
            try:
                cheque_date = datetime.strptime(cheque_date_raw, '%Y-%m-%d').date()
            except ValueError:
                cheque_date = None

        # Create Payment record
        payment = Payment.objects.create(
            payment_type='received',
            payment_method=payment_method,
            payment_date=payment_date,
            party_type='customer',
            party_id=invoice.customer_id,
            party_name=(invoice.customer.display_name or '').strip() or invoice.customer.name or invoice.customer.customer_number,
            amount=amount,
            reference=reference or invoice.invoice_number,
            invoice=invoice,
            bank_account=bank_account,
            cheque_number=cheque_number if payment_method == 'cheque' else '',
            cheque_bank=cheque_bank if payment_method == 'cheque' else '',
            cheque_date=cheque_date,
            status='draft',
        )
        
        # Get accounts using Account Mapping — strict AR resolution, no Revenue fallback
        try:
            ar_account = AccountMapping.require_posting_account(
                'customer_receipt_ar_clear',
                context='customer receipt AR clearing',
            )
        except ValidationError:
            ar_account = Account.objects.filter(
                account_type=AccountType.ASSET, is_active=True, name__icontains='receivable'
            ).first()
            if ar_account:
                ar_account = Account.resolve_for_posting(
                    ar_account,
                    transaction_type='customer_receipt_ar_clear',
                    context='customer receipt AR clearing',
                )

        if not ar_account:
            messages.error(request, 'Accounts Receivable account not configured. '
                           'Set up "customer_receipt_ar_clear" in Account Mapping.')
            return redirect('sales:invoice_detail', pk=pk)
        
        if ar_account.account_type == AccountType.INCOME:
            messages.error(request, 'AR clearing account is mapped to a Revenue account. '
                           'Payments must credit Accounts Receivable, not Revenue.')
            return redirect('sales:invoice_detail', pk=pk)
        
        # Get bank GL account
        if payment_method in ('bank', 'cheque', 'card') and bank_account and bank_account.gl_account:
            bank_gl_account = bank_account.gl_account
        elif payment_method == 'cash':
            # Cash must post to a LEAF, postable cash account — never a parent
            # header like "Cash & Bank" (1001) or "Current Assets" (1000), which
            # the posting validator rejects ("Cannot post to parent account").
            # Honour the cash account the user picked (e.g. Cash in Hand vs
            # Petty Cash); fall back to the first cash account otherwise.
            bank_gl_account = None
            if cash_account_id:
                from apps.finance.payment_accounts import cash_gl_accounts_qs
                bank_gl_account = cash_gl_accounts_qs().filter(pk=cash_account_id).first()
            if not (bank_gl_account and bank_gl_account.is_leaf):
                bank_gl_account = (
                    Account.objects.filter(
                        account_type=AccountType.ASSET, is_active=True,
                        is_cash_account=True, name__icontains='cash',
                    )
                    .order_by('code')
                    .first()
                )
            if not (bank_gl_account and bank_gl_account.is_leaf):
                bank_gl_account = (
                    Account.objects.filter(
                        account_type=AccountType.ASSET, is_active=True,
                        is_cash_account=True,
                    )
                    .order_by('code')
                    .first()
                )
            if not (bank_gl_account and bank_gl_account.is_leaf):
                # Last resort: resolve any "cash" asset, mapping a parent header
                # down to a postable leaf child when necessary.
                candidate = (
                    Account.objects.filter(
                        account_type=AccountType.ASSET, is_active=True,
                        name__icontains='cash',
                    )
                    .order_by('code')
                    .first()
                )
                bank_gl_account = Account.resolve_for_posting(
                    candidate,
                    transaction_type='customer_receipt_cash',
                    context='customer cash receipt',
                ) if candidate else None
            # Only accept a genuinely postable leaf; otherwise fall through to
            # the "not configured" guard below rather than failing at posting.
            if bank_gl_account and not bank_gl_account.is_leaf:
                bank_gl_account = None
        else:
            messages.error(request, 'Bank account GL is required for this payment method.')
            payment.delete()
            return redirect('sales:invoice_detail', pk=pk)
        
        if not bank_gl_account:
            messages.error(request, 'Bank/Cash account not configured.')
            return redirect('sales:invoice_detail', pk=pk)
        
        # Create journal entry: Dr Bank, Cr AR
        journal = JournalEntry.objects.create(
            date=payment_date,
            reference=payment.payment_number,
            description=f"Payment Receipt: {invoice.invoice_number} - {invoice.customer.name}",
            entry_type='standard',
            source_module='payment',
        )
        
        # Debit Bank/Cash
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=bank_gl_account,
            description=f"Payment from {invoice.customer.name}",
            debit=amount,
            credit=Decimal('0.00'),
        )
        
        # Credit Accounts Receivable
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ar_account,
            description=f"AR Clearing - {invoice.invoice_number}",
            debit=Decimal('0.00'),
            credit=amount,
        )
        
        journal.calculate_totals()
        
        try:
            journal.post(request.user)
            payment.journal_entry = journal
            payment.status = 'confirmed'
            payment.allocated_amount = amount
            payment.save()
            
            # Update invoice
            invoice.paid_amount += amount
            if invoice.paid_amount >= invoice.total_amount:
                invoice.status = 'paid'
            else:
                invoice.status = 'partial'
            invoice.save()
            
            messages.success(
                request,
                f'Payment of AED {amount:,.2f} received. Receipt voucher: {payment.payment_number}.',
            )
        except Exception as e:
            journal.delete()
            payment.delete()
            messages.error(request, f'Error posting payment: {e}')
            return redirect('sales:invoice_detail', pk=pk)

        return redirect(
            reverse('sales:invoice_payment_receipt_pdf', kwargs={'invoice_pk': pk, 'payment_pk': payment.pk})
            + '?format=pdf'
        )
    
    # GET - Show payment form
    from apps.finance.payment_accounts import bank_accounts_qs, cash_gl_accounts_qs
    bank_accounts = bank_accounts_qs()
    cash_accounts = cash_gl_accounts_qs()
    context = {
        'title': f'Receive Payment - {invoice.invoice_number}',
        'invoice': invoice,
        'bank_accounts': bank_accounts,
        'cash_accounts': cash_accounts,
        'today': date.today().strftime('%Y-%m-%d'),
    }
    return render(request, 'sales/invoice_receive_payment.html', context)


@login_required
def invoice_payment_receipt_pdf(request, invoice_pk, payment_pk):
    """Printable receipt voucher for a payment recorded against a sales invoice."""
    from django.http import HttpResponse
    from django.template.loader import get_template

    from apps.finance.models import Payment
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer'),
        pk=invoice_pk,
    )
    payment = get_object_or_404(
        Payment.objects.select_related('bank_account', 'journal_entry'),
        pk=payment_pk,
        invoice_id=invoice.pk,
        payment_type='received',
    )

    if payment.status == 'cancelled':
        messages.error(request, 'This payment was cancelled.')
        return redirect('sales:invoice_detail', pk=invoice_pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'sales', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_detail', pk=invoice_pk)

    from apps.core.pdf_branding import compact_pdf_header_for_payment_receipt, merge_pdf_branding_with_compact_header

    def number_to_words(n):
        ones = [
            '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
            'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
            'Seventeen', 'Eighteen', 'Nineteen',
        ]
        tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

        if n < 20:
            return ones[n]
        if n < 100:
            return tens[n // 10] + ('' if n % 10 == 0 else ' ' + ones[n % 10])
        if n < 1000:
            return ones[n // 100] + ' Hundred' + ('' if n % 100 == 0 else ' and ' + number_to_words(n % 100))
        if n < 1000000:
            return (
                number_to_words(n // 1000)
                + ' Thousand'
                + ('' if n % 1000 == 0 else ' ' + number_to_words(n % 1000))
            )
        if n < 1000000000:
            return (
                number_to_words(n // 1000000)
                + ' Million'
                + ('' if n % 1000000 == 0 else ' ' + number_to_words(n % 1000000))
            )
        return str(n)

    try:
        amount_whole = int(payment.amount)
        amount_decimal = int((payment.amount - amount_whole) * 100)
        amount_words = number_to_words(amount_whole)
        if amount_decimal > 0:
            amount_words += f' and {amount_decimal}/100'
        amount_words += ' Dirhams Only'
    except (TypeError, ValueError, OverflowError):
        amount_words = ''

    balance_after = invoice.total_amount
    for p in Payment.objects.filter(
        invoice=invoice,
        payment_type='received',
        status='confirmed',
    ).order_by('payment_date', 'pk'):
        balance_after -= p.amount
        if p.pk == payment.pk:
            break

    output_format = request.GET.get('format', 'html')
    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'invoice': invoice,
            'payment': payment,
            'amount_words': amount_words,
            'balance_after': balance_after,
            'is_pdf': True,
        },
        compact_pdf_header_for_payment_receipt(invoice, payment),
        for_weasyprint=output_format == 'pdf',
    )

    if output_format == 'pdf':
        try:
            from apps.core.pdf_branding import write_weasyprint_pdf

            template = get_template('sales/invoice_payment_receipt_pdf.html')
            html_string = template.render(context)
            pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
            response = HttpResponse(pdf, content_type='application/pdf')
            safe_ref = payment.payment_number.replace('/', '-')
            response['Content-Disposition'] = f'inline; filename="Receipt_{safe_ref}.pdf"'
            return response
        except ImportError:
            messages.info(request, 'PDF generation requires WeasyPrint. Showing printable HTML version.')
        except Exception as exc:
            messages.warning(request, f'PDF generation failed ({exc}). Showing printable HTML version.')

    return render(request, 'sales/invoice_payment_receipt_pdf.html', context)
