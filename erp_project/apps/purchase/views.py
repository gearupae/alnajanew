"""
Purchase Views - Vendors, Purchase Requests, Purchase Orders, Vendor Bills, Expense Claims, Recurring Expenses
All purchase transactions post to accounting module as single source of truth.
"""
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.views.generic import ListView, CreateView, UpdateView, DetailView, TemplateView
from django.urls import reverse, reverse_lazy
from django.db.models import Q, Sum, Prefetch
from django.core.exceptions import ValidationError
from django.http import JsonResponse, HttpResponse
from django.utils.dateparse import parse_date
from django.utils import timezone

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json

from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from django.utils.decorators import method_decorator

from .models import (
    Vendor, PurchaseRequest, PurchaseRequestItem, PurchaseRequestAttachment,
    PurchaseOrder, PurchaseOrderItem, PurchaseOrderReceipt, PurchaseOrderReceiptLine,
    VendorBill, VendorBillItem, VendorBillAttachment,
    ExpenseClaim, ExpenseClaimItem, RecurringExpense, RecurringExpenseLog,
    DebitNote,
)
from .forms import (
    VendorForm, PurchaseRequestForm, PurchaseRequestItemFormSet,
    PurchaseOrderForm, PurchaseOrderItemFormSet,
    VendorBillForm, VendorBillProjectForm, VendorBillItemFormSet,
    ExpenseClaimForm, ExpenseClaimItemFormSet, ExpenseClaimPaymentForm,
    RecurringExpenseForm
)
from .pr_approval_rules import annotate_pr_approval_actions, user_can_act_on_purchase_request
from apps.core.mixins import PermissionRequiredMixin, CreatePermissionMixin, UpdatePermissionMixin
from apps.core.utils import PermissionChecker


def _active_inventory_items_data():
    """Active inventory items for PR/PO line dropdowns (embedded in forms)."""
    from apps.inventory.models import Item
    from apps.inventory.serial_stock import annotate_item_available_stock

    from apps.inventory.picker import picker_fields, sorted_for_picker

    rows = sorted_for_picker(annotate_item_available_stock(Item.usable()))
    return [
        {
            **picker_fields(r),
            'id': r.pk,
            'name': r.name,
            'item_code': r.item_code,
            'unit': (r.unit or 'pcs').strip(),
            'purchase_price': str(r.purchase_price),
            'current_stock': str(r.total_stock_calc or Decimal('0.00')),
        }
        for r in rows
    ]


def _active_inventory_items_json():
    return json.dumps(_active_inventory_items_data())


def _po_terms_templates_context():
    """Active PO terms templates for the purchase order form dropdown."""
    from django.core.serializers.json import DjangoJSONEncoder

    from apps.settings_app.models import PurchaseOrderTermsTemplate

    templates = list(
        PurchaseOrderTermsTemplate.objects.filter(is_active=True)
        .order_by('sort_order', 'name')
        .values('id', 'name', 'body', 'is_default')
    )
    return {
        'po_terms_templates_json': json.dumps(templates, cls=DjangoJSONEncoder),
    }


def _pr_inventory_items_json():
    return _active_inventory_items_json()


def _inventory_id_for_description(description: str):
    """Match a bill line description to an active inventory item, if possible."""
    from apps.inventory.models import Item

    text = (description or '').strip()
    if not text:
        return ''
    item_id = Item.usable().filter(name__iexact=text).values_list('pk', flat=True).first()
    return item_id or ''


def _bill_line_description(form):
    if form.instance.pk and form.instance.description:
        return form.instance.description.strip()
    if form.is_bound:
        return (form.data.get(f'{form.prefix}-description') or '').strip()
    return (form.initial.get('description') or '').strip()


def _bill_line_meta(form):
    from apps.inventory.models import Item

    inv_id = ''
    po_item = getattr(form.instance, 'purchase_order_item', None)
    if po_item and po_item.inventory_item_id:
        inv_id = po_item.inventory_item_id
    else:
        inv_id = _inventory_id_for_description(_bill_line_description(form))

    label = ''
    name = _bill_line_description(form)
    purchase_price = ''
    if inv_id:
        item = Item.usable().filter(pk=inv_id).only('name', 'item_code', 'purchase_price').first()
        if item:
            label = str(item)
            name = item.name
            purchase_price = str(item.purchase_price)
    elif name:
        label = name

    return {
        'inventory_id': str(inv_id) if inv_id else '',
        'description': name,
        'label': label,
        'purchase_price': purchase_price,
    }


def _bill_expense_accounts():
    """Leaf GL accounts offered in the per-line account picker, plus the
    mapped default expense account id (pre-selected on new lines)."""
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
    default = AccountMapping.require_account('vendor_bill_expense')
    return accounts, (default.pk if default else None)


def _bill_formset_context(items_formset):
    expense_accounts, default_expense_account_id = _bill_expense_accounts()
    return {
        'items_formset': items_formset,
        'bill_lines': [(form, _bill_line_meta(form)) for form in items_formset.forms],
        'expense_accounts': expense_accounts,
        'default_expense_account_id': default_expense_account_id,
    }


@login_required
def vendor_picker_search(request):
    """JSON search for vendor Select2 pickers (payments, etc.)."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'purchase', 'view')
        or PermissionChecker.has_permission(request.user, 'purchase', 'create')
        or PermissionChecker.has_permission(request.user, 'finance', 'view')
        or PermissionChecker.has_permission(request.user, 'finance', 'create')
        or PermissionChecker.has_permission(request.user, 'projects', 'view')
        or PermissionChecker.has_permission(request.user, 'projects', 'create')
        or PermissionChecker.has_permission(request.user, 'projects', 'edit')
        or PermissionChecker.has_permission(request.user, 'service_request', 'view')
        or PermissionChecker.has_permission(request.user, 'service_request', 'create')
        or PermissionChecker.has_permission(request.user, 'service_request', 'edit')
    ):
        return JsonResponse({'results': []}, status=403)

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    selected_raw = (request.GET.get('selected') or '').strip()
    selected_ids = [int(x) for x in selected_raw.split(',') if x.isdigit()]

    qs = Vendor.objects.filter(is_active=True).order_by('name')
    if q:
        qs = qs.filter(
            Q(vendor_number__icontains=q)
            | Q(name__icontains=q)
            | Q(email__icontains=q)
            | Q(phone__icontains=q)
        )

    results = []
    seen = set()
    if selected_ids:
        for vendor in Vendor.objects.filter(pk__in=selected_ids, is_active=True):
            results.append({'id': vendor.pk, 'text': f'{vendor.vendor_number} — {vendor.name}'})
            seen.add(vendor.pk)

    for vendor in qs[:50]:
        if vendor.pk in seen:
            continue
        results.append({'id': vendor.pk, 'text': f'{vendor.vendor_number} — {vendor.name}'})
        seen.add(vendor.pk)

    return JsonResponse({'results': results})


def _bill_picker_can_view(request):
    return (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'purchase', 'view')
        or PermissionChecker.has_permission(request.user, 'purchase', 'create')
        or PermissionChecker.has_permission(request.user, 'purchase', 'edit')
    )


@login_required
def po_picker_search(request):
    """JSON search for the vendor-bill purchase-order Select2 picker."""
    if not _bill_picker_can_view(request):
        return JsonResponse({'results': []}, status=403)

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    vendor = (request.GET.get('vendor') or '').strip()
    selected_raw = (request.GET.get('selected') or '').strip()
    selected_ids = [int(x) for x in selected_raw.split(',') if x.isdigit()]

    qs = PurchaseOrder.objects.filter(is_active=True).select_related('vendor').order_by('-pk')
    if vendor.isdigit():
        qs = qs.filter(vendor_id=int(vendor))
    if q:
        qs = qs.filter(Q(po_number__icontains=q) | Q(vendor__name__icontains=q))

    results = []
    seen = set()
    if selected_ids:
        for po in PurchaseOrder.objects.filter(pk__in=selected_ids).select_related('vendor'):
            results.append({'id': po.pk, 'text': str(po), 'vendor_id': po.vendor_id})
            seen.add(po.pk)

    for po in qs[:50]:
        if po.pk in seen:
            continue
        results.append({'id': po.pk, 'text': str(po), 'vendor_id': po.vendor_id})
        seen.add(po.pk)

    return JsonResponse({'results': results})


@login_required
def project_picker_search(request):
    """JSON search for the vendor-bill project Select2 picker."""
    from apps.projects.models import Project

    if not _bill_picker_can_view(request):
        return JsonResponse({'results': []}, status=403)

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    selected_raw = (request.GET.get('selected') or '').strip()
    selected_ids = [int(x) for x in selected_raw.split(',') if x.isdigit()]

    qs = (
        Project.objects.filter(is_active=True)
        .exclude(status='cancelled')
        .order_by('name')
    )
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(project_code__icontains=q))

    results = []
    seen = set()
    if selected_ids:
        for project in Project.objects.filter(pk__in=selected_ids):
            results.append({'id': project.pk, 'text': str(project)})
            seen.add(project.pk)

    for project in qs[:50]:
        if project.pk in seen:
            continue
        results.append({'id': project.pk, 'text': str(project)})
        seen.add(project.pk)

    return JsonResponse({'results': results})


@login_required
def bill_item_picker_search(request):
    """JSON search for vendor bill line item picker (Select2 AJAX)."""
    from apps.inventory.models import Item

    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'purchase', 'view')
        or PermissionChecker.has_permission(request.user, 'purchase', 'create')
        or PermissionChecker.has_permission(request.user, 'purchase', 'edit')
        or PermissionChecker.has_permission(request.user, 'inventory', 'view')
    ):
        return JsonResponse({'results': []})

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    from apps.inventory.picker import picker_fields, picker_label, picker_sort_key, picker_text_filter

    qs = picker_text_filter(Item.usable().select_related('product'), q).order_by('item_code', 'name')
    results = [
        {
            **picker_fields(item),
            'id': item.pk,
            'text': picker_label(item),
            'name': item.name,
            'purchase_price': str(item.purchase_price),
        }
        for item in sorted(qs[:80], key=picker_sort_key)
    ]
    return JsonResponse({'results': results})


def _save_vendor_bill_attachments(request, bill):
    """Persist uploaded files from `attachments` multi-file input."""
    uploaded = request.FILES.getlist('attachments')
    if not uploaded:
        return
    for f in uploaded:
        VendorBillAttachment.objects.create(
            vendor_bill=bill,
            file=f,
            filename=getattr(f, 'name', '') or '',
            uploaded_by=request.user if request.user.is_authenticated else None,
        )


def _can_manage_pr_vendor_attachments(user, pr) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if pr.requested_by_id == user.id:
        return True
    return PermissionChecker.has_permission(user, 'purchase', 'edit')


def _pr_vendor_quotes_context(request, pr):
    """Shared context for vendor quote UI on PR detail and edit pages."""
    _ph = 999_999_999
    return {
        'can_manage_vendor_quotes': _can_manage_pr_vendor_attachments(request.user, pr),
        'quote_attachments': pr.attachments.select_related('vendor_ref').order_by('id'),
        'vendor_choices': Vendor.objects.filter(is_active=True).order_by('name'),
        'pr_vendor_add_url': reverse('purchase:pr_vendor_add', args=[pr.pk]),
        'pr_vendor_upload_url': reverse('purchase:pr_vendor_attachment_upload', args=[pr.pk]),
        'pr_vendor_update_url_pattern': reverse(
            'purchase:pr_vendor_attachment_update',
            args=[pr.pk, _ph],
        ).replace(str(_ph), '__ATT_ID__'),
    }


def _serialize_pr_vendor_attachment(att):
    name = att.filename or ''
    if not name and att.file:
        name = Path(att.file.name).name
    vendor_id = att.vendor_ref_id or ''
    vendor_label = att.vendor_display if att.vendor_ref_id or att.vendor else ''
    return {
        'id': att.pk,
        'vendor_id': vendor_id,
        'vendor': att.vendor or '',
        'vendor_label': vendor_label,
        'total_price': str(att.total_price) if att.total_price is not None else '',
        'filename': name,
        'file_url': att.file.url if att.file else '',
        'has_file': bool(att.file),
    }


# ============ VENDOR VIEWS ============

class VendorListView(PermissionRequiredMixin, ListView):
    model = Vendor
    template_name = 'purchase/vendor_list.html'
    context_object_name = 'vendors'
    module_name = 'purchase'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = Vendor.objects.filter(is_active=True).order_by('-created_at', '-pk')
        name_q = (self.request.GET.get('search') or '').strip()
        if name_q:
            queryset = queryset.filter(
                Q(name__icontains=name_q)
                | Q(contact_person__icontains=name_q)
                | Q(email__icontains=name_q)
            )
        vendor_number = (self.request.GET.get('vendor_number') or '').strip()
        if vendor_number:
            queryset = queryset.filter(vendor_number__icontains=vendor_number)
        status = (self.request.GET.get('status') or '').strip()
        if status in dict(Vendor.STATUS_CHOICES):
            queryset = queryset.filter(status=status)
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Vendors'
        context['status_choices'] = Vendor.STATUS_CHOICES
        context['form'] = VendorForm()
        filter_params = self.request.GET.copy()
        filter_params.pop('page', None)
        context['filters_query'] = filter_params.urlencode()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'delete')
        
        # Calculate metrics
        all_vendors = Vendor.objects.filter(is_active=True)
        context['total_vendors'] = all_vendors.count()
        context['active_vendors'] = all_vendors.filter(status='active').count()
        context['total_pos'] = PurchaseOrder.objects.filter(is_active=True, vendor__is_active=True).count()
        
        return context
    
    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('purchase:vendor_list')
        
        form = VendorForm(request.POST, request.FILES)
        if form.is_valid():
            vendor = form.save()
            from apps.core.audit import audit_vendor_create
            audit_vendor_create(vendor, request.user, request=request)
            messages.success(request, f'Vendor {vendor.name} created successfully.')
            return redirect('purchase:vendor_list')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        return redirect('purchase:vendor_list')


class VendorUpdateView(UpdatePermissionMixin, UpdateView):
    model = Vendor
    form_class = VendorForm
    template_name = 'purchase/vendor_form.html'
    success_url = reverse_lazy('purchase:vendor_list')
    module_name = 'purchase'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Vendor: {self.object.name}'
        from apps.documents.document_utils import entity_documents_context

        context.update(
            entity_documents_context(
                self.request.user,
                entity_type='vendor',
                entity_id=self.object.pk,
                entity_name=self.object.name,
            )
        )
        return context
    
    def form_valid(self, form):
        response = super().form_valid(form)
        from apps.core.audit import audit_vendor_update
        audit_vendor_update(form.instance, self.request.user, request=self.request)
        messages.success(self.request, f'Vendor {form.instance.name} updated successfully.')
        return response


@login_required
def vendor_delete(request, pk):
    vendor = get_object_or_404(Vendor, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'delete'):
        from apps.core.audit import audit_vendor_delete
        audit_vendor_delete(vendor, request.user, request=request)
        vendor.is_active = False
        vendor.save()
        messages.success(request, f'Vendor {vendor.name} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('purchase:vendor_list')


# ============ PURCHASE REQUEST VIEWS ============

class PurchaseRequestListView(PermissionRequiredMixin, ListView):
    model = PurchaseRequest
    template_name = 'purchase/pr_list.html'
    context_object_name = 'purchase_requests'
    module_name = 'purchase'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = PurchaseRequest.objects.filter(is_active=True).select_related(
            'requested_by', 'created_by'
        )
        from apps.core.visibility import filter_purchase_requests_for_user

        queryset = filter_purchase_requests_for_user(queryset, self.request.user)
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(pr_number__icontains=search)
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Purchase Requests'
        context['status_choices'] = PurchaseRequest.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'delete')
        context['can_convert'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['today'] = date.today().isoformat()

        from .pr_approval_rules import (
            annotate_pr_approval_actions,
            pending_purchase_requests_for_user,
            user_is_purchase_request_approver,
        )

        purchase_requests = context.get('purchase_requests')
        if purchase_requests is not None:
            annotate_pr_approval_actions(self.request.user, purchase_requests)

        pending_for_approver = pending_purchase_requests_for_user(self.request.user)
        context['pending_approval_prs'] = pending_for_approver
        context['pending_approval_count'] = len(pending_for_approver)
        context['is_pr_approver'] = user_is_purchase_request_approver(self.request.user)

        return context


class PurchaseRequestCreateView(CreatePermissionMixin, CreateView):
    model = PurchaseRequest
    form_class = PurchaseRequestForm
    template_name = 'purchase/pr_form.html'
    success_url = reverse_lazy('purchase:pr_list')
    module_name = 'purchase'
    
    def get_initial(self):
        initial = super().get_initial()
        initial.setdefault('date', date.today())
        sr_id = self.request.GET.get('sr')
        if sr_id:
            initial['service_request'] = sr_id
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Purchase Request'
        context['today'] = date.today().isoformat()
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = PurchaseRequestItemFormSet(self.request.POST)
            else:
                context['items_formset'] = PurchaseRequestItemFormSet()
        else:
            context['items_formset'] = kwargs['items_formset']
        context['pr_inventory_items_data'] = _active_inventory_items_data()
        context['pr_inventory_items_json'] = json.dumps(context['pr_inventory_items_data'])
        context['preselect_sr'] = self.request.GET.get('sr')
        return context

    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.get_form()
        items_formset = PurchaseRequestItemFormSet(request.POST)

        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)

    def form_valid(self, form, items_formset):
        form.instance.requested_by = self.request.user
        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        self.object.calculate_total()
        # Save attachments
        for f in self.request.FILES.getlist('attachments'):
            PurchaseRequestAttachment.objects.create(
                purchase_request=self.object,
                file=f,
                filename=f.name,
                uploaded_by=self.request.user
            )
        messages.success(self.request, f'Purchase Request {self.object.pr_number} created.')
        return redirect(self.success_url)

    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class PurchaseRequestUpdateView(UpdatePermissionMixin, UpdateView):
    model = PurchaseRequest
    form_class = PurchaseRequestForm
    template_name = 'purchase/pr_form.html'
    module_name = 'purchase'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit PR: {self.object.pr_number}'
        context['today'] = date.today().isoformat()
        context['can_convert'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = PurchaseRequestItemFormSet(self.request.POST, instance=self.object)
            else:
                context['items_formset'] = PurchaseRequestItemFormSet(instance=self.object)
        else:
            context['items_formset'] = kwargs['items_formset']
        context['pr_inventory_items_data'] = _active_inventory_items_data()
        context['pr_inventory_items_json'] = json.dumps(context['pr_inventory_items_data'])
        if self.object and self.object.pk:
            context.update(_pr_vendor_quotes_context(self.request, self.object))
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        items_formset = PurchaseRequestItemFormSet(request.POST, instance=self.object)
        
        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        pr = form.save(commit=False)
        if self.object.pk and self.object.status not in ('draft', 'returned'):
            pr.status = self.object.status
        pr.save()
        self.object = pr
        items_formset.instance = self.object
        items_formset.save()
        self.object.calculate_total()
        # Save new attachments
        for f in self.request.FILES.getlist('attachments'):
            PurchaseRequestAttachment.objects.create(
                purchase_request=self.object,
                file=f,
                filename=f.name,
                uploaded_by=self.request.user
            )
        messages.success(self.request, f'Purchase Request {self.object.pr_number} updated.')
        return redirect('purchase:pr_detail', pk=self.object.pk)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class PurchaseRequestDetailView(PermissionRequiredMixin, DetailView):
    model = PurchaseRequest
    template_name = 'purchase/pr_detail.html'
    context_object_name = 'pr'
    module_name = 'purchase'
    permission_type = 'view'

    def get_queryset(self):
        qs = (
            PurchaseRequest.objects.filter(is_active=True)
            .select_related('requested_by', 'department', 'created_by', 'vendor', 'service_request')
            .prefetch_related('items', 'attachments')
        )
        from apps.core.visibility import filter_purchase_requests_for_user

        return filter_purchase_requests_for_user(qs, self.request.user)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'PR: {self.object.pr_number}'
        context['can_edit'] = (
            (self.request.user.is_superuser or
             PermissionChecker.has_permission(self.request.user, 'purchase', 'edit'))
            and (self.object.status in ['draft', 'returned'] or
                 (self.request.user.is_superuser and self.object.status == 'approved'))
        )
        context['can_submit'] = context['can_edit'] and self.object.status in ['draft', 'returned']
        can_act = user_can_act_on_purchase_request(self.request.user, self.object)
        context['can_approve'] = can_act
        context['can_reject'] = can_act
        context['can_return'] = can_act
        context['can_convert'] = (
            self.request.user.is_superuser or
            PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        ) and self.object.status == 'approved'
        from apps.inventory.models import Item
        from apps.inventory.serial_stock import annotate_item_available_stock

        items = list(self.object.items.select_related('inventory_item').all())
        inv_ids = [i.inventory_item_id for i in items if i.inventory_item_id]
        stock_by_id = {}
        if inv_ids:
            for row in annotate_item_available_stock(
                Item.objects.filter(pk__in=inv_ids)
            ).values('pk', 'total_stock_calc'):
                stock_by_id[row['pk']] = row['total_stock_calc']
        for line in items:
            if line.inventory_item_id:
                line.current_stock = stock_by_id.get(line.inventory_item_id, Decimal('0.00'))
            else:
                line.current_stock = None
        context['pr_line_items'] = items
        context.update(_pr_vendor_quotes_context(self.request, self.object))
        return context


@login_required
@require_POST
def pr_vendor_attachment_upload(request, pk):
    """Upload one or more vendor quote files (PDF / Excel) for a purchase request."""
    pr = get_object_or_404(PurchaseRequest, pk=pk, is_active=True)
    if not _can_manage_pr_vendor_attachments(request.user, pr):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)
    allowed_ext = {'.pdf', '.xlsx', '.xls'}
    files = request.FILES.getlist('files')
    if not files:
        return JsonResponse({'ok': False, 'error': 'No files uploaded.'}, status=400)
    for f in files:
        ext = Path(f.name).suffix.lower()
        if ext not in allowed_ext:
            return JsonResponse(
                {
                    'ok': False,
                    'error': (
                        f'File type not allowed: {f.name}. '
                        'Use PDF or Excel (.xlsx, .xls).'
                    ),
                },
                status=400,
            )
    created = []
    for f in files:
        att = PurchaseRequestAttachment.objects.create(
            purchase_request=pr,
            file=f,
            filename=f.name,
            uploaded_by=request.user,
        )
        created.append(att)
    return JsonResponse(
        {
            'ok': True,
            'attachments': [_serialize_pr_vendor_attachment(a) for a in created],
        }
    )


@login_required
@require_POST
def pr_vendor_attachment_update(request, pk, attachment_id):
    """Auto-save vendor name and total price for one attachment (JSON body)."""
    ct = (request.content_type or '').split(';')[0].strip().lower()
    if ct != 'application/json':
        return JsonResponse({'ok': False, 'error': 'Expected application/json.'}, status=400)
    pr = get_object_or_404(PurchaseRequest, pk=pk, is_active=True)
    if not _can_manage_pr_vendor_attachments(request.user, pr):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)
    att = get_object_or_404(PurchaseRequestAttachment, pk=attachment_id, purchase_request=pr)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)
    update_fields = []
    if 'vendor_id' in data:
        raw_id = data.get('vendor_id')
        if raw_id in (None, '', 0, '0'):
            att.vendor_ref = None
            update_fields.append('vendor_ref')
        else:
            try:
                vendor = Vendor.objects.filter(pk=int(raw_id), is_active=True).first()
            except (TypeError, ValueError):
                return JsonResponse({'ok': False, 'error': 'Invalid vendor.'}, status=400)
            if not vendor:
                return JsonResponse({'ok': False, 'error': 'Vendor not found.'}, status=400)
            att.vendor_ref = vendor
            att.vendor = vendor.name[:500]
            update_fields.extend(['vendor_ref', 'vendor'])
    elif 'vendor' in data:
        att.vendor = (data.get('vendor') or '')[:500]
        update_fields.append('vendor')
    if 'total_price' in data:
        raw = data.get('total_price')
        if raw is None or raw == '':
            att.total_price = None
        else:
            try:
                att.total_price = Decimal(str(raw))
            except (InvalidOperation, TypeError, ValueError):
                return JsonResponse({'ok': False, 'error': 'Invalid total price.'}, status=400)
        update_fields.append('total_price')
    if not update_fields:
        return JsonResponse({'ok': False, 'error': 'No fields to update.'}, status=400)
    att.save(update_fields=update_fields)
    payload = _serialize_pr_vendor_attachment(att)
    payload['ok'] = True
    return JsonResponse(payload)


@login_required
@require_POST
def pr_vendor_add(request, pk):
    """Add a vendor quote row without requiring a file (JSON body)."""
    ct = (request.content_type or '').split(';')[0].strip().lower()
    if ct != 'application/json':
        return JsonResponse({'ok': False, 'error': 'Expected application/json.'}, status=400)
    pr = get_object_or_404(PurchaseRequest, pk=pk, is_active=True)
    if not _can_manage_pr_vendor_attachments(request.user, pr):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)

    vendor_ref = None
    vendor_name = (data.get('vendor') or '').strip()[:500]
    raw_id = data.get('vendor_id')
    if raw_id not in (None, '', 0, '0'):
        try:
            vendor_ref = Vendor.objects.filter(pk=int(raw_id), is_active=True).first()
        except (TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'Invalid vendor.'}, status=400)
        if not vendor_ref:
            return JsonResponse({'ok': False, 'error': 'Vendor not found.'}, status=400)
        vendor_name = vendor_ref.name[:500]
    if not vendor_name:
        return JsonResponse({'ok': False, 'error': 'Select a vendor.'}, status=400)

    total_price = None
    raw_total = data.get('total_price')
    if raw_total not in (None, ''):
        try:
            total_price = Decimal(str(raw_total))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'Invalid total price.'}, status=400)

    att = PurchaseRequestAttachment.objects.create(
        purchase_request=pr,
        vendor_ref=vendor_ref,
        vendor=vendor_name,
        total_price=total_price,
        uploaded_by=request.user,
    )
    payload = _serialize_pr_vendor_attachment(att)
    payload['ok'] = True
    return JsonResponse(payload)


@login_required
def pr_submit(request, pk):
    """Submit purchase request for approval."""
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    
    if pr.status not in ['draft', 'returned']:
        messages.error(request, 'Only draft or returned requests can be submitted.')
        return redirect('purchase:pr_detail', pk=pk)
    
    if pr.items.count() == 0:
        messages.error(request, 'Cannot submit without at least one line item.')
        return redirect('purchase:pr_detail', pk=pk)
    
    pr.status = 'pending'
    pr.rejection_reason = ''
    pr.save()
    
    from apps.settings_app.models import ApprovalConfiguration
    ApprovalConfiguration.notify_approver(pr, 'purchase_request')
    
    from apps.settings_app.models import Notification
    Notification.create(
        user=pr.requested_by,
        title='Purchase Request Submitted',
        message=f'Your Purchase Request {pr.pr_number} has been submitted for approval.',
        link=f'/purchase/requests/{pr.pk}/'
    )
    
    messages.success(request, f'Purchase Request {pr.pr_number} submitted for approval.')
    return redirect('purchase:pr_detail', pk=pk)


@login_required
def pr_approve(request, pk):
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    if pr.status != 'pending':
        messages.error(request, 'Only pending requests can be approved.')
        return redirect('purchase:pr_detail', pk=pk)
    if not user_can_act_on_purchase_request(request.user, pr):
        messages.error(request, 'Only the configured approver can approve this request.')
        return redirect('purchase:pr_detail', pk=pk)
    pr.status = 'approved'
    pr.rejection_reason = ''
    pr.save()
    from apps.settings_app.models import ApprovalAuditLog
    ApprovalAuditLog.objects.create(
        module='purchase_request',
        reference=pr.pr_number,
        approver=request.user,
        action='approve',
        comment=''
    )
    from apps.settings_app.models import Notification
    Notification.create(
        user=pr.requested_by,
        title='Purchase Request Approved',
        message=f'Purchase Request {pr.pr_number} has been approved.',
        link=f'/purchase/requests/{pr.pk}/'
    )
    messages.success(request, f'PR {pr.pr_number} approved.')
    return redirect('purchase:pr_detail', pk=pk)


@login_required
def pr_reject(request, pk):
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    if not user_can_act_on_purchase_request(request.user, pr):
        messages.error(request, 'Only the configured approver can reject this request.')
        return redirect('purchase:pr_list')
    if pr.status != 'pending':
        messages.error(request, 'Only pending requests can be rejected.')
        return redirect('purchase:pr_detail', pk=pk)
    if request.method == 'POST':
        comment = request.POST.get('comment', '').strip()
        pr.status = 'rejected'
        pr.rejection_reason = comment
        pr.save()
        from apps.settings_app.models import ApprovalAuditLog, Notification
        ApprovalAuditLog.objects.create(
            module='purchase_request',
            reference=pr.pr_number,
            approver=request.user,
            action='reject',
            comment=comment
        )
        Notification.create(
            user=pr.requested_by,
            title='Purchase Request Rejected',
            message=f'Purchase Request {pr.pr_number} has been rejected.' + (f' Reason: {comment[:100]}...' if comment else ''),
            link=f'/purchase/requests/{pr.pk}/'
        )
        messages.success(request, f'PR {pr.pr_number} rejected.')
        return redirect('purchase:pr_list')
    return redirect('purchase:pr_detail', pk=pk)


@login_required
def pr_return(request, pk):
    """Return purchase request for revision with comment."""
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    if not user_can_act_on_purchase_request(request.user, pr):
        messages.error(request, 'Only the configured approver can reject this request.')
        return redirect('purchase:pr_list')
    if pr.status != 'pending':
        messages.error(request, 'Only pending requests can be returned.')
        return redirect('purchase:pr_detail', pk=pk)
    if request.method == 'POST':
        comment = request.POST.get('comment', '').strip()
        pr.status = 'returned'
        pr.rejection_reason = comment
        pr.save()
        from apps.settings_app.models import ApprovalAuditLog, Notification
        ApprovalAuditLog.objects.create(
            module='purchase_request',
            reference=pr.pr_number,
            approver=request.user,
            action='return',
            comment=comment
        )
        Notification.create(
            user=pr.requested_by,
            title='Purchase Request Returned for Revision',
            message=f'Purchase Request {pr.pr_number} has been returned for revision. {comment[:100]}{"..." if len(comment) > 100 else ""}',
            link=f'/purchase/requests/{pr.pk}/'
        )
        messages.success(request, f'PR {pr.pr_number} returned for revision.')
        return redirect('purchase:pr_list')
    return redirect('purchase:pr_detail', pk=pk)


@login_required
def pr_delete(request, pk):
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'delete'):
        pr.is_active = False
        pr.save()
        messages.success(request, f'PR {pr.pr_number} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('purchase:pr_list')


@login_required
def pr_convert(request, pk):
    """Redirect to PO create with PR pre-selected. Only for approved PRs."""
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'create')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:pr_list')
    if pr.status != 'approved':
        messages.error(request, 'Only approved Purchase Requests can be converted to Purchase Order.')
        return redirect('purchase:pr_detail', pk=pk)
    url = reverse('purchase:po_create') + '?pr=' + str(pr.pk)
    return redirect(url)


@login_required
def pr_items_json(request, pk):
    """Return PR items as JSON for AJAX requests."""
    pr = get_object_or_404(PurchaseRequest, pk=pk)
    items = []
    for item in pr.items.select_related('inventory_item__tax_code').all():
        vat_rate = Decimal('0.00')
        tax_code_id = None
        if item.inventory_item_id and item.inventory_item.tax_code_id:
            tax_code_id = item.inventory_item.tax_code_id
            vat_rate = item.inventory_item.tax_code.rate
        items.append({
            'description': item.effective_line_description(),
            'quantity': str(item.quantity),
            'estimated_price': str(item.estimated_price),
            'unit_price': str(item.estimated_price),
            'vat_rate': str(vat_rate.quantize(Decimal('0.01'))),
            'tax_code_id': tax_code_id,
            'inventory_item_id': item.inventory_item_id,
        })
    return JsonResponse({
        'items': items,
        'vendor_id': pr.vendor_id,
        'service_request_id': pr.service_request_id,
    })


@login_required
def po_items_json(request, pk):
    """Return PO items as JSON for vendor bill / AJAX."""
    from .po_billing import po_items_billing_payload

    po = get_object_or_404(PurchaseOrder.objects.prefetch_related('items'), pk=pk)
    bill_received = request.GET.get('bill_received', '1') != '0'
    exclude_bill_id = request.GET.get('exclude_bill')
    exclude = int(exclude_bill_id) if exclude_bill_id and str(exclude_bill_id).isdigit() else None
    return JsonResponse(
        po_items_billing_payload(
            po,
            bill_received_only=bill_received,
            exclude_bill_id=exclude,
        )
    )


# ============ PURCHASE ORDER VIEWS ============

def _sync_po_line_vat_and_totals(purchase_order):
    """Align line VAT flags with PO tax setting and refresh header totals."""
    inclusive = purchase_order.prices_include_vat
    for item in purchase_order.items.all():
        if item.is_vat_inclusive != inclusive:
            item.is_vat_inclusive = inclusive
            item.save(update_fields=['is_vat_inclusive', 'total', 'vat_amount'])
    purchase_order.calculate_totals()


class PurchaseOrderListView(PermissionRequiredMixin, ListView):
    model = PurchaseOrder
    template_name = 'purchase/po_list.html'
    context_object_name = 'purchase_orders'
    module_name = 'purchase'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = PurchaseOrder.objects.filter(is_active=True).select_related(
            'vendor', 'project', 'created_by', 'purchase_request', 'purchase_request__requested_by'
        )
        from apps.core.visibility import filter_purchase_orders_for_user

        queryset = filter_purchase_orders_for_user(queryset, self.request.user)
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(po_number__icontains=search) |
                Q(vendor__name__icontains=search)
            )
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Purchase Orders'
        context['status_choices'] = PurchaseOrder.STATUS_CHOICES
        # Keep search/status filters when moving between pages.
        filters = self.request.GET.copy()
        filters.pop('page', None)
        context['filters_query'] = filters.urlencode()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'delete')
        context['today'] = date.today().isoformat()
        
        # Calculate metrics
        all_pos = PurchaseOrder.objects.filter(is_active=True)
        context['total_pos'] = all_pos.count()
        context['total_amount'] = all_pos.aggregate(total=Sum('total_amount'))['total'] or 0
        context['pending_pos'] = all_pos.filter(status__in=['draft', 'sent', 'confirmed', 'partial_received']).count()
        context['confirmed_pos'] = all_pos.filter(status='confirmed').count()
        
        return context


class PurchaseOrderCreateView(CreatePermissionMixin, CreateView):
    model = PurchaseOrder
    form_class = PurchaseOrderForm
    template_name = 'purchase/po_form.html'
    success_url = reverse_lazy('purchase:po_list')
    module_name = 'purchase'
    
    def get_initial(self):
        initial = super().get_initial()
        initial.setdefault('order_date', date.today())
        sr_id = self.request.GET.get('sr')
        if sr_id:
            initial['service_request'] = sr_id
        pr_id = self.request.GET.get('pr')
        if pr_id:
            initial['purchase_request'] = pr_id
        u = self.request.user
        initial.setdefault('prepared_by', (u.get_full_name() or '').strip() or u.username)
        return initial

    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Purchase Order'
        context['today'] = date.today().isoformat()
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = TaxCode.objects.filter(is_active=True, is_default=True).first()
        context['preselect_pr'] = self.request.GET.get('pr')
        context['preselect_sr'] = self.request.GET.get('sr')
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = PurchaseOrderItemFormSet(self.request.POST)
            else:
                context['items_formset'] = PurchaseOrderItemFormSet()
        else:
            context['items_formset'] = kwargs['items_formset']
        context['po_inventory_items_data'] = _active_inventory_items_data()
        context['po_inventory_items_json'] = json.dumps(context['po_inventory_items_data'])
        context.update(_po_terms_templates_context())
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.get_form()
        items_formset = PurchaseOrderItemFormSet(request.POST)
        
        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        _sync_po_line_vat_and_totals(self.object)
        from apps.core.document_signatures import apply_signature_post
        apply_signature_post(self.object, self.request)
        # When PO is created from PR, update PR status to converted
        if self.object.purchase_request:
            self.object.purchase_request.status = 'converted'
            self.object.purchase_request.save(update_fields=['status'])
        # When PO is created from SR, update SR status to converted
        if self.object.service_request:
            self.object.service_request.status = 'converted'
            self.object.service_request.save(update_fields=['status'])
        messages.success(self.request, f'Purchase Order {self.object.po_number} created.')
        return redirect(self.success_url)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class PurchaseOrderUpdateView(UpdatePermissionMixin, UpdateView):
    model = PurchaseOrder
    form_class = PurchaseOrderForm
    template_name = 'purchase/po_form.html'
    module_name = 'purchase'

    def dispatch(self, request, *args, **kwargs):
        from .po_approval_rules import user_can_edit_purchase_order

        po = get_object_or_404(PurchaseOrder.objects.filter(is_active=True), pk=kwargs['pk'])
        if not user_can_edit_purchase_order(request.user, po):
            messages.error(request, 'This purchase order is pending approval and cannot be edited.')
            return redirect('purchase:po_detail', pk=po.pk)
        return super().dispatch(request, *args, **kwargs)
    
    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit PO: {self.object.po_number}'
        context['today'] = date.today().isoformat()
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = TaxCode.objects.filter(is_active=True, is_default=True).first()
        if 'items_formset' not in kwargs:
            if self.request.POST:
                context['items_formset'] = PurchaseOrderItemFormSet(self.request.POST, instance=self.object)
            else:
                context['items_formset'] = PurchaseOrderItemFormSet(instance=self.object)
        else:
            context['items_formset'] = kwargs['items_formset']
        context['po_inventory_items_data'] = _active_inventory_items_data()
        context['po_inventory_items_json'] = json.dumps(context['po_inventory_items_data'])
        context.update(_po_terms_templates_context())
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        items_formset = PurchaseOrderItemFormSet(request.POST, instance=self.object)
        
        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        _sync_po_line_vat_and_totals(self.object)
        from apps.core.document_signatures import apply_signature_post
        apply_signature_post(self.object, self.request)
        messages.success(self.request, f'Purchase Order {self.object.po_number} updated.')
        return redirect('purchase:po_detail', pk=self.object.pk)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class PurchaseOrderDetailView(PermissionRequiredMixin, DetailView):
    model = PurchaseOrder
    template_name = 'purchase/po_detail.html'
    context_object_name = 'po'
    module_name = 'purchase'
    permission_type = 'view'

    def get_queryset(self):
        rcpt_qs = (
            PurchaseOrderReceipt.objects.select_related('warehouse', 'created_by')
            .prefetch_related(
                Prefetch(
                    'lines',
                    queryset=PurchaseOrderReceiptLine.objects.select_related(
                        'purchase_order_item',
                        'purchase_order_item__inventory_item',
                    ),
                )
            )
            .order_by('created_at')
        )
        qs = (
            PurchaseOrder.objects.filter(is_active=True)
            .select_related('vendor', 'project', 'purchase_request', 'service_request', 'created_by')
            .prefetch_related(
                Prefetch('goods_receipts', queryset=rcpt_qs),
                'items__inventory_item',
                Prefetch(
                    'bills',
                    queryset=VendorBill.objects.filter(is_active=True).order_by('-created_at'),
                ),
            )
        )
        from apps.core.visibility import filter_purchase_orders_for_user

        return filter_purchase_orders_for_user(qs, self.request.user)

    def get_context_data(self, **kwargs):
        from apps.settings_app.models import CompanySettings

        from .email_outbound import outgoing_mail_hint
        from .receiving import purchase_order_can_receive

        context = super().get_context_data(**kwargs)
        from .po_approval_rules import (
            po_may_send_to_vendor,
            po_pdf_available,
            user_can_act_on_purchase_order,
            user_can_confirm_purchase_order,
            user_can_edit_purchase_order,
            user_can_submit_purchase_order,
        )

        context['title'] = f'PO: {self.object.po_number}'
        context['can_view_po_pdf'] = po_pdf_available(self.object)
        context['can_edit'] = user_can_edit_purchase_order(self.request.user, self.object)
        company = CompanySettings.get_settings()
        context['po_email_hint'] = outgoing_mail_hint(company)
        context['can_send_po_email'] = (
            (
                self.request.user.is_superuser
                or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
            )
            and po_may_send_to_vendor(self.object)
        )
        context['can_submit_approval'] = user_can_submit_purchase_order(self.request.user, self.object)
        context['can_approve_po'] = user_can_act_on_purchase_order(self.request.user, self.object)
        from apps.core.document_signatures import user_display_name
        context['signature_user_name'] = user_display_name(self.request.user)
        context['po_submit_url'] = reverse('purchase:po_submit_approval', args=[self.object.pk])
        context['po_approve_url'] = reverse('purchase:po_approve', args=[self.object.pk])
        context['po_email_send_url'] = reverse('purchase:po_send_email', args=[self.object.pk])
        context['po_email_default_subject'] = f'Purchase Order {self.object.po_number}'
        vendor_name = self.object.vendor.name if self.object.vendor_id else 'Vendor'
        context['po_email_default_body'] = (
            f'Dear {vendor_name},\n\n'
            f'Please find attached Purchase Order {self.object.po_number} for your reference.\n\n'
            f'Kind regards,\n{company.company_name}'
        )
        ve = ''
        if self.object.vendor_id and (self.object.vendor.email or '').strip():
            ve = self.object.vendor.email.strip()
        context['po_email_default_to'] = ve

        context['can_receive_po'] = (
            context['can_edit'] and purchase_order_can_receive(self.object)
        )
        context['can_confirm_po'] = user_can_confirm_purchase_order(self.request.user, self.object)
        context['po_receive_url'] = reverse('purchase:po_receive', args=[self.object.pk])

        from apps.inventory.models import Item
        from apps.inventory.serial_stock import annotate_item_available_stock

        items = list(self.object.items.select_related('inventory_item').all())
        inv_ids = [i.inventory_item_id for i in items if i.inventory_item_id]
        stock_by_id = {}
        if inv_ids:
            for row in annotate_item_available_stock(
                Item.objects.filter(pk__in=inv_ids)
            ).values('pk', 'total_stock_calc'):
                stock_by_id[row['pk']] = row['total_stock_calc']
        for line in items:
            if line.inventory_item_id:
                line.current_stock = stock_by_id.get(line.inventory_item_id, Decimal('0.00'))
            else:
                line.current_stock = None
            from .po_billing import annotate_po_item_billing_details
            annotate_po_item_billing_details(line)
        # Per-line VAT amount, split exactly as the header VAT is (after any document discount),
        # so the line VAT column adds up to the PO's VAT total.
        line_amounts, _, _ = self.object.discounted_line_amounts(items)
        for line, (line_net, line_vat) in zip(items, line_amounts):
            line.display_net = line_net
            line.display_vat = line_vat
        context['po_line_items'] = items
        from .po_billing import po_has_billable_items, po_has_received_items, vendor_bills_for_po

        context['po_vendor_bills'] = list(
            vendor_bills_for_po(self.object).prefetch_related(
                'items__purchase_order_item',
            )
        )
        context['po_vendor_bill_count'] = len(context['po_vendor_bills'])
        context['can_create_bill'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'purchase', 'create'
        )
        context['po_has_received_items'] = po_has_received_items(self.object)
        context['po_has_billable_items'] = po_has_billable_items(self.object)
        return context


@login_required
@require_POST
def po_confirm(request, pk):
    """Mark a draft PO as confirmed so goods can be received."""
    po = get_object_or_404(PurchaseOrder.objects.filter(is_active=True), pk=pk)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:po_detail', pk=pk)
    if po.status != 'draft':
        messages.warning(request, f'PO {po.po_number} is already {po.get_status_display().lower()}.')
        return redirect('purchase:po_detail', pk=pk)
    if not po.items.exists():
        messages.error(request, 'Add at least one line item before confirming this PO.')
        return redirect('purchase:po_edit', pk=pk)
    from .po_approval_rules import user_can_confirm_purchase_order
    if not user_can_confirm_purchase_order(request.user, po):
        messages.error(request, 'This purchase order must be approved before it can be confirmed.')
        return redirect('purchase:po_detail', pk=pk)
    po.status = 'confirmed'
    po.save(update_fields=['status', 'updated_at'])
    messages.success(
        request,
        f'PO {po.po_number} confirmed. You can now receive goods into inventory.',
    )
    return redirect('purchase:po_detail', pk=pk)


@login_required
@require_POST
def po_submit_approval(request, pk):
    from apps.settings_app.models import ApprovalConfiguration
    from .po_approval_rules import user_can_submit_purchase_order

    po = get_object_or_404(PurchaseOrder.objects.filter(is_active=True), pk=pk)
    if not user_can_submit_purchase_order(request.user, po):
        messages.error(request, 'This purchase order cannot be submitted for approval.')
        return redirect('purchase:po_detail', pk=pk)
    from apps.core.document_signatures import apply_signature_post, user_display_name
    apply_signature_post(po, request)
    if not (po.prepared_by or '').strip():
        po.prepared_by = user_display_name(request.user)
        po.save(update_fields=['prepared_by', 'updated_at'])
    if not po.prepared_by_signature:
        messages.error(request, 'Sign as Prepared by before submitting this purchase order for approval.')
        return redirect('purchase:po_detail', pk=pk)
    po.approval_status = 'pending'
    po.approval_submitted_at = timezone.now()
    po.approval_submitted_by = request.user
    po.approval_rejection_reason = ''
    po.save(update_fields=[
        'approval_status', 'approval_submitted_at', 'approval_submitted_by',
        'approval_rejection_reason', 'updated_at',
    ])
    ApprovalConfiguration.notify_approver(po, 'purchase_order')
    messages.success(request, f'Purchase order {po.po_number} submitted for approval.')
    return redirect('purchase:po_detail', pk=pk)


@login_required
@require_POST
def po_approve(request, pk):
    from apps.core.notification_utils import notify_user
    from apps.settings_app.models import ApprovalAuditLog
    from .po_approval_rules import user_can_act_on_purchase_order

    po = get_object_or_404(PurchaseOrder.objects.filter(is_active=True), pk=pk)
    if not user_can_act_on_purchase_order(request.user, po):
        messages.error(request, 'Only the configured approver can approve this purchase order.')
        return redirect('purchase:po_detail', pk=pk)
    from apps.core.document_signatures import apply_signature_post
    apply_signature_post(po, request, default_approved_by=request.user)
    if not po.approved_by_signature:
        messages.error(request, 'Sign in the box to approve this purchase order.')
        return redirect('purchase:po_detail', pk=pk)
    po.approval_status = 'approved'
    po.approval_rejection_reason = ''
    po.save(update_fields=['approval_status', 'approval_rejection_reason', 'updated_at'])
    ApprovalAuditLog.objects.create(
        module='purchase_order',
        reference=po.po_number,
        approver=request.user,
        action='approve',
        comment='',
    )
    notify_user(
        po.approval_submitted_by or po.created_by,
        f'Purchase order {po.po_number} approved',
        f'{po.po_number} was approved and can now be confirmed or sent to the vendor.',
        reverse('purchase:po_detail', kwargs={'pk': po.pk}),
    )
    messages.success(request, f'PO {po.po_number} approved. You can now confirm it or send it to the vendor.')
    return redirect('purchase:po_detail', pk=pk)


@login_required
@require_POST
def po_save_signatures(request, pk):
    from apps.core.document_signatures import apply_signature_post
    from .po_approval_rules import user_can_act_on_purchase_order

    po = get_object_or_404(PurchaseOrder.objects.filter(is_active=True), pk=pk)
    if po.status == 'cancelled':
        messages.error(request, 'Cannot update signatures on a cancelled purchase order.')
        return redirect('purchase:po_detail', pk=pk)
    can_save = (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'purchase', 'edit')
        or user_can_act_on_purchase_order(request.user, po)
    )
    if not can_save:
        messages.error(request, 'Permission denied.')
        return redirect('purchase:po_detail', pk=pk)
    apply_signature_post(po, request)
    messages.success(request, 'Signatures saved.')
    return redirect('purchase:po_detail', pk=pk)


@login_required
@require_POST
def po_reject(request, pk):
    from apps.core.notification_utils import notify_user
    from apps.settings_app.models import ApprovalAuditLog
    from .po_approval_rules import user_can_act_on_purchase_order

    po = get_object_or_404(PurchaseOrder.objects.filter(is_active=True), pk=pk)
    if not user_can_act_on_purchase_order(request.user, po):
        messages.error(request, 'Only the configured approver can reject this purchase order.')
        return redirect('purchase:po_detail', pk=pk)
    comment = (request.POST.get('comment') or '').strip()
    po.approval_status = 'rejected'
    po.approval_rejection_reason = comment
    po.save(update_fields=['approval_status', 'approval_rejection_reason', 'updated_at'])
    ApprovalAuditLog.objects.create(
        module='purchase_order',
        reference=po.po_number,
        approver=request.user,
        action='reject',
        comment=comment,
    )
    notify_user(
        po.approval_submitted_by or po.created_by,
        f'Purchase order {po.po_number} rejected',
        comment or f'{po.po_number} was rejected. Correct it and submit again.',
        reverse('purchase:po_detail', kwargs={'pk': po.pk}),
    )
    messages.success(request, f'PO {po.po_number} rejected.')
    return redirect('purchase:po_detail', pk=pk)


def _po_receive_line_rows(po, post_data=None, *, prefill_remaining=False):
    """Build template rows with optional reposted qty/price/model numbers."""
    rows = []
    for line in po.items.all():
        if post_data is not None:
            posted_qty = (post_data.get(f'qty_{line.pk}') or '0').strip()
            posted_price = post_data.get(f'price_{line.pk}')
            if posted_price is None or posted_price == '':
                posted_price = f'{line.unit_price:.2f}'
            posted_models = post_data.getlist(f'model_number_{line.pk}')
        else:
            remaining = line.quantity_remaining or Decimal('0')
            posted_qty = f'{remaining:.2f}' if prefill_remaining and remaining > 0 else '0'
            posted_price = f'{line.unit_price:.2f}'
            posted_models = []
        rows.append({
            'line': line,
            'posted_qty': posted_qty,
            'posted_price': posted_price,
            'posted_model_numbers': posted_models,
        })
    return rows


def _po_receive_context(po, warehouses, *, post_data=None, warehouse_pk=None, recv_date=None, notes='', from_bill_id=None, prefill_remaining=False):
    if recv_date is None:
        recv_date = timezone.now().date()
    if warehouse_pk is None:
        first_wh = warehouses.first()
        warehouse_pk = first_wh.pk if first_wh else None
    from_bill = None
    if from_bill_id:
        from_bill = VendorBill.objects.filter(pk=from_bill_id, is_active=True, purchase_order=po).first()
    return {
        'title': f'Receive — {po.po_number}',
        'po': po,
        'warehouses': warehouses,
        'receive_lines': _po_receive_line_rows(po, post_data, prefill_remaining=prefill_remaining),
        'posted_warehouse_pk': warehouse_pk,
        'posted_received_on': recv_date.isoformat(),
        'posted_notes': notes or '',
        'from_bill': from_bill,
    }


@login_required
def po_receive(request, pk):
    """Goods receipt against PO — partial/full receive, stock in, audit trail."""
    from apps.inventory.models import Warehouse

    from .receiving import purchase_order_can_receive, process_goods_receipt

    po = get_object_or_404(
        PurchaseOrder.objects.filter(is_active=True).prefetch_related('items__inventory_item'),
        pk=pk,
    )

    can_edit = request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')
    if not can_edit:
        messages.error(request, 'Permission denied.')
        return redirect('purchase:po_detail', pk=pk)

    if not purchase_order_can_receive(po):
        messages.error(request, 'This purchase order cannot receive goods.')
        return redirect('purchase:po_detail', pk=pk)

    warehouses = Warehouse.objects.filter(is_active=True, status='active').order_by('name')

    if request.method == 'POST':
        wid_raw = request.POST.get('warehouse')
        try:
            warehouse_pk = int(wid_raw)
        except (TypeError, ValueError):
            warehouse_pk = None
        recv_date = parse_date(request.POST.get('received_on') or '')
        if not recv_date:
            recv_date = timezone.now().date()
        notes = (request.POST.get('notes') or '').strip()
        from_bill_id = request.POST.get('from_bill') or request.GET.get('from_bill')

        payloads = []
        for line in po.items.all():
            payloads.append(
                {
                    'purchase_order_item_id': line.pk,
                    'qty_raw': request.POST.get(f'qty_{line.pk}', ''),
                    'unit_price_raw': request.POST.get(f'price_{line.pk}', ''),
                    'model_numbers': request.POST.getlist(f'model_number_{line.pk}'),
                }
            )

        try:
            process_goods_receipt(
                po.pk,
                warehouse_pk,
                recv_date,
                notes,
                payloads,
                request.user,
            )
        except ValidationError as exc:
            errs = getattr(exc, 'messages', None)
            if errs:
                for msg in errs:
                    messages.error(request, msg)
            else:
                messages.error(request, str(exc))
            return render(
                request,
                'purchase/po_receive.html',
                _po_receive_context(
                    po,
                    warehouses,
                    post_data=request.POST,
                    warehouse_pk=warehouse_pk,
                    recv_date=recv_date,
                    notes=notes,
                    from_bill_id=from_bill_id,
                ),
            )

        from .bill_po import sync_linked_bills_after_receipt

        po.refresh_from_db()
        linked_bills = sync_linked_bills_after_receipt(po, user=request.user)
        messages.success(request, f'Goods received for PO {po.po_number}. Inventory updated.')
        linked_bill = None
        if from_bill_id and str(from_bill_id).isdigit():
            linked_bill = VendorBill.objects.filter(
                pk=int(from_bill_id), is_active=True, purchase_order=po
            ).first()
        if linked_bill is None and len(linked_bills) == 1:
            linked_bill = linked_bills[0]
        if linked_bill:
            messages.success(
                request,
                f'{linked_bill.bill_number} is already linked to {po.po_number}. No new vendor bill is needed.',
            )
            return redirect('purchase:bill_detail', pk=linked_bill.pk)
        return redirect('purchase:po_detail', pk=po.pk)

    from_bill_id = request.GET.get('from_bill')
    return render(
        request,
        'purchase/po_receive.html',
        _po_receive_context(
            po,
            warehouses,
            from_bill_id=from_bill_id,
            prefill_remaining=bool(from_bill_id),
        ),
    )


@login_required
def pr_pdf(request, pk):
    """Purchase request PDF / printable HTML."""
    from .pr_pdf_render import build_pr_pdf_context, render_pr_pdf_bytes
    from apps.core.visibility import filter_purchase_requests_for_user

    pr = get_object_or_404(
        PurchaseRequest.objects.filter(is_active=True)
        .select_related('requested_by', 'department', 'vendor')
        .prefetch_related('items', 'attachments'),
        pk=pk,
    )
    if not filter_purchase_requests_for_user(
        PurchaseRequest.objects.filter(pk=pr.pk), request.user
    ).exists():
        messages.error(request, 'Permission denied.')
        return redirect('purchase:pr_list')

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:pr_list')

    context = build_pr_pdf_context(request, pr)
    output_format = request.GET.get('format', 'html')
    if output_format == 'pdf':
        pdf, err = render_pr_pdf_bytes(request, pr)
        if pdf is not None:
            response = HttpResponse(pdf, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="PR_{pr.pr_number}.pdf"'
            return response
        if err:
            messages.info(request, err)
        return render(request, 'purchase/pr_pdf.html', context)

    return render(request, 'purchase/pr_pdf.html', context)


@login_required
def po_pdf(request, pk):
    """
    Purchase order PDF / printable HTML — same visual design as tax invoice PDF.
    """
    from .po_pdf_render import build_po_pdf_context, render_po_pdf_bytes

    po = get_object_or_404(
        PurchaseOrder.objects.filter(is_active=True)
        .select_related('vendor', 'purchase_request', 'service_request')
        .prefetch_related('items'),
        pk=pk,
    )

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:po_list')

    from .po_approval_rules import po_pdf_available
    if not po_pdf_available(po):
        messages.error(
            request,
            'This purchase order must be approved before its PDF can be viewed or downloaded.',
        )
        return redirect('purchase:po_detail', pk=pk)

    context = build_po_pdf_context(request, po)

    output_format = request.GET.get('format', 'html')
    if output_format == 'pdf':
        pdf, err = render_po_pdf_bytes(request, po)
        if pdf is not None:
            response = HttpResponse(pdf, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="PO_{po.po_number}.pdf"'
            return response
        if err:
            messages.info(request, err)
        return render(request, 'purchase/po_pdf.html', context)

    return render(request, 'purchase/po_pdf.html', context)


@login_required
@require_POST
def po_send_email(request, pk):
    """Send purchase order by email with PO PDF attached (SMTP from Company Settings or env)."""
    from apps.settings_app.models import CompanySettings

    from .email_outbound import (
        company_outgoing_from_email,
        get_smtp_connection_or_default,
        validate_cc_addresses,
        validate_to_addresses,
    )
    from .po_pdf_render import render_po_pdf_bytes

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)

    po = get_object_or_404(
        PurchaseOrder.objects.filter(is_active=True)
        .select_related('vendor', 'purchase_request', 'service_request')
        .prefetch_related('items'),
        pk=pk,
    )
    if po.status == 'cancelled':
        return JsonResponse({'ok': False, 'error': 'Cannot email a cancelled purchase order.'}, status=400)
    from .po_approval_rules import po_may_send_to_vendor, po_pdf_available
    if not po_may_send_to_vendor(po) or not po_pdf_available(po):
        return JsonResponse({'ok': False, 'error': 'This purchase order must be approved before it can be emailed.'}, status=400)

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
    pdf, pdf_err = render_po_pdf_bytes(request, po)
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
    safe_name = ''.join(c for c in po.po_number if c.isalnum() or c in ('-', '_')) or str(po.pk)
    msg.attach(f'PO_{safe_name}.pdf', pdf, 'application/pdf')

    try:
        msg.send(fail_silently=False)
    except Exception as exc:
        return JsonResponse({'ok': False, 'error': f'Could not send email: {exc}'}, status=502)

    if po.status in ('draft', 'confirmed'):
        po.status = 'sent'
        po.save(update_fields=['status', 'updated_at'])

    return JsonResponse({'ok': True, 'message': 'Email sent.'})


@login_required
def po_delete(request, pk):
    po = get_object_or_404(PurchaseOrder, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'delete'):
        po.is_active = False
        po.save()
        messages.success(request, f'PO {po.po_number} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('purchase:po_list')


# ============ VENDOR BILL VIEWS ============

class VendorBillListView(PermissionRequiredMixin, ListView):
    model = VendorBill
    template_name = 'purchase/bill_list.html'
    context_object_name = 'bills'
    module_name = 'purchase'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = VendorBill.objects.filter(is_active=True).select_related('vendor', 'project')
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(bill_number__icontains=search) |
                Q(vendor__name__icontains=search)
            )
        vendor = self.request.GET.get('vendor')
        if vendor and vendor.isdigit():
            queryset = queryset.filter(vendor_id=int(vendor))
        bill_number = self.request.GET.get('bill_number')
        if bill_number:
            queryset = queryset.filter(bill_number__icontains=bill_number)
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        date_from = self.request.GET.get('date_from')
        if date_from:
            queryset = queryset.filter(bill_date__gte=date_from)
        date_to = self.request.GET.get('date_to')
        if date_to:
            queryset = queryset.filter(bill_date__lte=date_to)
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Vendor Bills'
        context['status_choices'] = VendorBill.STATUS_CHOICES
        context['vendors'] = Vendor.objects.filter(is_active=True).order_by('name')
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'delete')
        context['today'] = date.today().isoformat()
        
        # Summary
        bills = self.get_queryset()
        context['total_billed'] = bills.aggregate(Sum('total_amount'))['total_amount__sum'] or 0
        context['total_paid'] = bills.aggregate(Sum('paid_amount'))['paid_amount__sum'] or 0
        context['total_outstanding'] = context['total_billed'] - context['total_paid']
        return context


@method_decorator(never_cache, name='dispatch')
class VendorBillCreateView(CreatePermissionMixin, CreateView):
    model = VendorBill
    form_class = VendorBillForm
    template_name = 'purchase/bill_form.html'
    success_url = reverse_lazy('purchase:bill_list')
    module_name = 'purchase'

    def get_initial(self):
        initial = super().get_initial()
        today = date.today()
        initial.setdefault('bill_date', today)
        initial.setdefault('due_date', today)
        po_id = self.request.GET.get('po')
        if po_id and str(po_id).isdigit():
            from apps.core.visibility import filter_purchase_orders_for_user

            po = (
                filter_purchase_orders_for_user(
                    PurchaseOrder.objects.filter(is_active=True), self.request.user
                )
                .filter(pk=int(po_id))
                .first()
            )
            if po:
                # "Convert to bill" from a PO: vendor, PO and project arrive pre-selected.
                initial['purchase_order'] = po.pk
                initial['vendor'] = po.vendor_id
                if po.project_id:
                    initial['project'] = po.project_id
                initial['goods_received'] = True
        return initial
    
    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Vendor Bill'
        context['today'] = date.today().isoformat()
        context['preselect_po'] = self.request.GET.get('po')
        context['bill_received_mode'] = self.request.GET.get('from_received', '1')
        context['form_was_posted'] = self.request.method == 'POST'
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = TaxCode.objects.filter(is_active=True, is_default=True).first()
        if 'items_formset' not in kwargs:
            if self.request.POST:
                items_formset = VendorBillItemFormSet(self.request.POST)
            else:
                items_formset = VendorBillItemFormSet()
        else:
            items_formset = kwargs['items_formset']
        context.update(_bill_formset_context(items_formset))
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.get_form()
        items_formset = VendorBillItemFormSet(request.POST)
        
        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        from .po_billing import bill_formset_lines_for_validation, validate_vendor_bill_po_lines

        bill = form.save(commit=False)
        line_rows = bill_formset_lines_for_validation(items_formset)
        po_errors = validate_vendor_bill_po_lines(bill, line_rows)
        if po_errors:
            for err in po_errors:
                form.add_error(None, err)
            return self.form_invalid(form, items_formset)

        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        _save_vendor_bill_attachments(self.request, self.object)
        self.object.calculate_totals()
        from apps.advances.pending import create_pending_vendor_applications
        for w in create_pending_vendor_applications(self.object, self.request):
            messages.warning(self.request, w)
        messages.success(self.request, f'Vendor Bill {self.object.bill_number} created.')
        return_po = self.request.GET.get('po') or self.request.POST.get('return_po')
        if return_po and str(return_po).isdigit():
            return redirect('purchase:po_detail', pk=int(return_po))
        return redirect(self.success_url)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


@method_decorator(never_cache, name='dispatch')
class VendorBillUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit a vendor bill - only draft bills can be edited."""
    model = VendorBill
    form_class = VendorBillForm
    template_name = 'purchase/bill_form.html'
    module_name = 'purchase'
    
    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        # Block editing posted bills
        if obj.status != 'draft':
            messages.error(self.request, 'Posted bills cannot be edited. Only draft bills are editable.')
            return None
        return obj
    
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object is None:
            return redirect('purchase:bill_list')
        return super().get(request, *args, **kwargs)
    
    def get_context_data(self, **kwargs):
        from apps.finance.models import TaxCode
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Bill: {self.object.bill_number}'
        context['today'] = date.today().isoformat()
        context['preselect_po'] = None
        context['bill_received_mode'] = '1'
        context['form_was_posted'] = self.request.method == 'POST'
        # Tax Codes for VAT selection (SAP/Oracle Standard)
        context['tax_codes'] = TaxCode.objects.filter(is_active=True).order_by('code')
        context['default_tax_code'] = TaxCode.objects.filter(is_active=True, is_default=True).first()
        if 'items_formset' not in kwargs:
            if self.request.POST:
                items_formset = VendorBillItemFormSet(self.request.POST, instance=self.object)
            else:
                items_formset = VendorBillItemFormSet(instance=self.object)
        else:
            items_formset = kwargs['items_formset']
        context.update(_bill_formset_context(items_formset))
        return context
    
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object is None:
            return redirect('purchase:bill_list')
        form = self.get_form()
        items_formset = VendorBillItemFormSet(request.POST, instance=self.object)
        
        if form.is_valid() and items_formset.is_valid():
            return self.form_valid(form, items_formset)
        else:
            return self.form_invalid(form, items_formset)
    
    def form_valid(self, form, items_formset):
        from .po_billing import bill_formset_lines_for_validation, validate_vendor_bill_po_lines

        bill = form.save(commit=False)
        line_rows = bill_formset_lines_for_validation(items_formset)
        po_errors = validate_vendor_bill_po_lines(
            bill, line_rows, exclude_bill_id=self.object.pk
        )
        if po_errors:
            for err in po_errors:
                form.add_error(None, err)
            return self.form_invalid(form, items_formset)

        self.object = form.save()
        items_formset.instance = self.object
        items_formset.save()
        _save_vendor_bill_attachments(self.request, self.object)
        self.object.calculate_totals()
        messages.success(self.request, f'Vendor Bill {self.object.bill_number} updated.')
        return redirect('purchase:bill_detail', pk=self.object.pk)
    
    def form_invalid(self, form, items_formset):
        return self.render_to_response(
            self.get_context_data(form=form, items_formset=items_formset)
        )


class VendorBillDetailView(PermissionRequiredMixin, DetailView):
    model = VendorBill
    template_name = 'purchase/bill_detail.html'
    context_object_name = 'bill'
    module_name = 'purchase'
    permission_type = 'view'

    def get_queryset(self):
        return (
            VendorBill.objects.filter(is_active=True)
            .select_related('vendor', 'journal_entry', 'project', 'purchase_order')
            .prefetch_related('items', 'attachments')
        )

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if obj.items.count() == 0 and (obj.subtotal > 0 or obj.total_amount > 0):
            obj.calculate_totals()
            obj.refresh_from_db()
        return obj

    def get_context_data(self, **kwargs):
        from apps.core.audit import get_entity_audit_history
        
        context = super().get_context_data(**kwargs)
        context['title'] = f'Bill: {self.object.bill_number}'
        has_permission = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        from apps.advances.pending import bill_advance_context
        context.update(bill_advance_context(self.object, has_permission))
        # Only allow editing draft bills
        context['can_edit'] = has_permission and self.object.status == 'draft'
        context['can_change_project'] = has_permission and self.object.status != 'draft'
        if context['can_change_project']:
            context['project_form'] = VendorBillProjectForm(instance=self.object)
        # Allow posting draft bills
        context['can_post'] = has_permission and self.object.status == 'draft' and self.object.total_amount > 0
        # Allow reversing a posted bill (back out VAT + GL, return to draft).
        # Blocked once there are payments or posted debit notes against it.
        context['can_reverse'] = (
            has_permission
            and self.object.status != 'draft'
            and self.object.journal_entry_id
            and self.object.journal_entry.status != 'reversed'
            and (self.object.paid_amount or 0) == 0
            and DebitNote.posted_total_for_bill(self.object) == 0
        )
        context['can_create_debit_note'] = (
            has_permission
            and self.object.status in DebitNote.DEBITABLE_BILL_STATUSES
        )
        context['debit_notes'] = self.object.debit_notes.filter(is_active=True).order_by('-created_at')
        context['debit_notes_total'] = DebitNote.posted_total_for_bill(self.object)

        from apps.finance.models import Payment
        context['bill_payments'] = (
            Payment.objects.filter(
                bill=self.object,
                payment_type='made',
                status='confirmed',
            )
            .select_related('bank_account', 'journal_entry')
            .order_by('-payment_date', '-pk')
        )
        context['can_make_payment'] = (
            has_permission
            and self.object.status != 'draft'
            and self.object.balance > 0
        )
        context['show_payment_vouchers'] = (
            self.object.status != 'draft'
            and (context['bill_payments'] or context['can_make_payment'])
        )

        context['audit_history'] = get_entity_audit_history('Bill', self.object.pk)
        from .bill_po import bill_can_create_po
        from .receiving import purchase_order_can_receive

        context['can_create_po_from_bill'] = has_permission and bill_can_create_po(self.object)
        context['can_receive_linked_po'] = (
            has_permission
            and self.object.purchase_order_id
            and purchase_order_can_receive(self.object.purchase_order)
        )
        if self.object.purchase_order_id:
            from .po_billing import vendor_bills_for_po

            context['po_sibling_bills'] = list(
                vendor_bills_for_po(self.object.purchase_order).exclude(pk=self.object.pk)
            )
        else:
            context['po_sibling_bills'] = []
        
        return context


def _purchase_can_create_or_edit(user):
    return (
        user.is_superuser
        or PermissionChecker.has_permission(user, 'purchase', 'create')
        or PermissionChecker.has_permission(user, 'purchase', 'edit')
    )


@login_required
def bill_create_po(request, pk):
    """Create a PO from a vendor bill that has no PO, and link that same bill."""
    from .bill_po import bill_can_create_po, bill_po_line_rows, create_po_from_vendor_bill
    from .receiving import purchase_order_can_receive

    bill = get_object_or_404(
        VendorBill.objects.filter(is_active=True).select_related('vendor', 'purchase_order').prefetch_related('items'),
        pk=pk,
    )
    if not _purchase_can_create_or_edit(request.user):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_detail', pk=pk)

    if bill.purchase_order_id:
        messages.info(request, f'This bill is already linked to {bill.purchase_order.po_number}.')
        return redirect('purchase:po_detail', pk=bill.purchase_order_id)

    if not bill_can_create_po(bill):
        messages.error(request, 'Add at least one bill line before creating a purchase order.')
        return redirect('purchase:bill_detail', pk=pk)

    rows = bill_po_line_rows(bill)
    if request.method == 'POST':
        line_item_ids = {
            line.pk: request.POST.get(f'inventory_item_{line.pk}', '')
            for line in bill.items.all()
        }
        try:
            po = create_po_from_vendor_bill(bill, line_item_ids, user=request.user)
        except ValidationError as exc:
            errs = getattr(exc, 'messages', None) or [str(exc)]
            for msg in errs:
                messages.error(request, msg)
            posted_rows = []
            for row in rows:
                posted_id = request.POST.get(f'inventory_item_{row["bill_item"].pk}', '')
                posted_rows.append({
                    **row,
                    'matched_item_id': posted_id,
                    'matched_item_label': request.POST.get(f'inventory_label_{row["bill_item"].pk}', row['matched_item_label']),
                })
            return render(request, 'purchase/bill_create_po.html', {
                'title': f'Create PO from {bill.bill_number}',
                'bill': bill,
                'line_rows': posted_rows,
            })

        messages.success(
            request,
            f'Purchase order {po.po_number} created and linked to {bill.bill_number}. '
            f'Approve and confirm the PO, then receive the items. '
            f'Do not create another vendor bill — {bill.bill_number} is already linked.',
        )
        if purchase_order_can_receive(po):
            return redirect(f"{reverse('purchase:po_receive', kwargs={'pk': po.pk})}?from_bill={bill.pk}")
        return redirect('purchase:po_detail', pk=po.pk)

    return render(request, 'purchase/bill_create_po.html', {
        'title': f'Create PO from {bill.bill_number}',
        'bill': bill,
        'line_rows': rows,
    })


@login_required
def bill_delete(request, pk):
    bill = get_object_or_404(VendorBill, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'delete'):
        bill.is_active = False
        bill.save()
        messages.success(request, f'Bill {bill.bill_number} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('purchase:bill_list')


@login_required
def bill_post(request, pk):
    """
    Post vendor bill to accounting - creates journal entry.
    Debit Expense, Debit VAT Recoverable, Credit AP
    """
    from apps.core.audit import audit_bill_post
    
    bill = get_object_or_404(VendorBill, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_list')
    
    if bill.status != 'draft':
        messages.error(request, 'Only draft bills can be posted to accounting.')
        return redirect('purchase:bill_detail', pk=pk)
    
    try:
        journal = bill.post_to_accounting(user=request.user)
        # Audit log with IP address
        audit_bill_post(bill, request.user, request=request)
        messages.success(request, f'Bill {bill.bill_number} posted to accounting. Journal: {journal.entry_number}')
        _applied, _adv_errs = getattr(bill, '_advance_apply_result', ([], []))
        for _a in _applied:
            messages.success(request, f'Advance applied — {_a}.')
        for _e in _adv_errs:
            messages.warning(request, f'Advance not applied — {_e}')
    except ValidationError as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f'Error posting bill: {e}')
    
    return redirect('purchase:bill_detail', pk=pk)


@login_required
@require_POST
def bill_reverse(request, pk):
    """
    Reverse a posted vendor bill. Creates a mirror reversal journal entry that
    backs out the expense/GRN clearing, Input VAT Recoverable and Accounts
    Payable, then releases the bill to draft so it can be corrected and
    re-posted or deleted. Audit-safe: original + reversal journals are retained.
    """
    from apps.core.audit import audit_journal_reverse

    bill = get_object_or_404(VendorBill, pk=pk, is_active=True)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_detail', pk=pk)

    reason = (request.POST.get('reason') or '').strip() or f'Reversal of vendor bill {bill.bill_number}'
    original_journal = bill.journal_entry

    try:
        reversal = bill.reverse_posting(user=request.user, reason=reason)
        if original_journal:
            audit_journal_reverse(original_journal, reversal, request.user, reason=reason, request=request)
        messages.success(
            request,
            f'Bill {bill.bill_number} reversed. Reversal journal: {reversal.entry_number}. '
            f'The bill has returned to draft for correction or deletion.'
        )
    except ValidationError as e:
        for error in getattr(e, 'messages', None) or [str(e)]:
            messages.error(request, error)
    except Exception as e:
        messages.error(request, f'Error reversing bill: {e}')

    return redirect('purchase:bill_detail', pk=pk)


@login_required
@require_POST
def bill_update_project(request, pk):
    """Update project on a posted vendor bill without changing accounting lines."""
    from apps.core.audit import audit_bill_project_update

    bill = get_object_or_404(VendorBill, pk=pk, is_active=True)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_detail', pk=pk)

    if bill.status == 'draft':
        messages.error(request, 'Use Edit to change the project on a draft bill.')
        return redirect('purchase:bill_detail', pk=pk)

    form = VendorBillProjectForm(request.POST, instance=bill)
    if not form.is_valid():
        messages.error(request, 'Invalid project selection.')
        return redirect('purchase:bill_detail', pk=pk)

    old_project = bill.project
    new_project = form.cleaned_data['project']
    if old_project == new_project:
        messages.info(request, 'Project is unchanged.')
        return redirect('purchase:bill_detail', pk=pk)

    try:
        bill.update_project_assignment(new_project, user=request.user)
        audit_bill_project_update(bill, request.user, old_project, new_project, request=request)
        if new_project:
            messages.success(
                request,
                f'Project updated to {new_project.project_code} — {new_project.name}.',
            )
        else:
            messages.success(request, 'Project removed from this bill.')
    except ValidationError as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f'Error updating project: {e}')

    return redirect('purchase:bill_detail', pk=pk)


# ============ EXPENSE CLAIM VIEWS ============

class ExpenseClaimListView(PermissionRequiredMixin, ListView):
    """
    List all expense claims.
    Moved from Finance module to Purchase module.
    """
    model = ExpenseClaim
    template_name = 'purchase/expenseclaim_list.html'
    context_object_name = 'claims'
    module_name = 'purchase'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = ExpenseClaim.objects.filter(is_active=True).select_related(
            'employee', 'project'
        ).prefetch_related('items')
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)

        # Month filter (YYYY-MM from a <input type="month">)
        month = self.request.GET.get('month')
        if month:
            try:
                year_str, month_str = month.split('-')
                queryset = queryset.filter(
                    claim_date__year=int(year_str),
                    claim_date__month=int(month_str),
                )
            except (ValueError, AttributeError):
                pass

        # Specific claim date
        claim_date = self.request.GET.get('date')
        if claim_date:
            queryset = queryset.filter(claim_date=claim_date)

        # Employee
        employee = self.request.GET.get('employee')
        if employee:
            queryset = queryset.filter(employee_id=employee)

        # Category (lives on the line items)
        category = self.request.GET.get('category')
        if category:
            queryset = queryset.filter(items__category=category).distinct()

        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(claim_number__icontains=search) |
                Q(description__icontains=search) |
                Q(employee__first_name__icontains=search) |
                Q(employee__last_name__icontains=search)
            )

        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Expense Claims'
        context['status_choices'] = ExpenseClaim.STATUS_CHOICES
        context['category_choices'] = ExpenseClaimItem.CATEGORY_CHOICES
        # Employees who actually have claims, for the filter dropdown
        from django.contrib.auth import get_user_model
        User = get_user_model()
        context['employees'] = (
            User.objects.filter(purchase_expense_claims__isnull=False)
            .distinct().order_by('first_name', 'last_name', 'username')
        )
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_approve'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'approve')
        context['today'] = date.today().isoformat()
        
        # Metrics
        all_claims = ExpenseClaim.objects.filter(is_active=True)
        context['total_claims'] = all_claims.count()
        context['pending_claims'] = all_claims.filter(status='submitted').count()
        context['approved_unpaid'] = all_claims.filter(status='approved').count()
        context['total_amount'] = all_claims.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')
        
        return context


class ExpenseClaimCreateView(CreatePermissionMixin, CreateView):
    """Create a new expense claim."""
    model = ExpenseClaim
    form_class = ExpenseClaimForm
    template_name = 'purchase/expenseclaim_form.html'
    success_url = reverse_lazy('purchase:expenseclaim_list')
    module_name = 'purchase'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Expense Claim'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['items_formset'] = ExpenseClaimItemFormSet(self.request.POST, self.request.FILES)
        else:
            context['items_formset'] = ExpenseClaimItemFormSet()
        return context

    def get_initial(self):
        initial = super().get_initial()
        initial.setdefault('claim_date', date.today())
        return initial
    
    def form_valid(self, form):
        context = self.get_context_data()
        items_formset = context['items_formset']
        
        if items_formset.is_valid():
            from apps.core.audit import audit_expense_create

            form.instance.employee = self.request.user
            self.object = form.save()
            items_formset.instance = self.object
            items_formset.save()
            self.object.calculate_totals()
            audit_expense_create(self.object, self.request.user, request=self.request)
            messages.success(self.request, f'Expense Claim {self.object.claim_number} created.')
            return redirect(self.success_url)
        else:
            return self.render_to_response(context)


class ExpenseClaimUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit a draft expense claim (items, date, description, project)."""
    model = ExpenseClaim
    form_class = ExpenseClaimForm
    template_name = 'purchase/expenseclaim_form.html'
    module_name = 'purchase'

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.status != 'draft':
            messages.error(request, 'Only draft claims can be edited.')
            return redirect('purchase:expenseclaim_detail', pk=self.object.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Expense Claim: {self.object.claim_number}'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['items_formset'] = ExpenseClaimItemFormSet(
                self.request.POST, self.request.FILES, instance=self.object
            )
        elif 'items_formset' not in context:
            context['items_formset'] = ExpenseClaimItemFormSet(instance=self.object)
        return context

    def form_valid(self, form):
        context = self.get_context_data()
        items_formset = context['items_formset']
        if items_formset.is_valid():
            from apps.core.audit import audit_expense_update

            self.object = form.save()
            items_formset.instance = self.object
            items_formset.save()
            self.object.calculate_totals()
            audit_expense_update(self.object, self.request.user, request=self.request)
            messages.success(self.request, f'Expense Claim {self.object.claim_number} updated.')
            return redirect('purchase:expenseclaim_detail', pk=self.object.pk)
        return self.render_to_response(context)


class ExpenseClaimDetailView(PermissionRequiredMixin, DetailView):
    """View expense claim details."""
    model = ExpenseClaim
    template_name = 'purchase/expenseclaim_detail.html'
    context_object_name = 'claim'
    module_name = 'purchase'
    permission_type = 'view'

    def get_queryset(self):
        return super().get_queryset().select_related('employee', 'project', 'journal_entry', 'payment_journal_entry')
    
    def get_context_data(self, **kwargs):
        from apps.core.audit import get_entity_audit_history
        
        context = super().get_context_data(**kwargs)
        context['title'] = f'Expense Claim: {self.object.claim_number}'
        
        # Permissions
        has_permission = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        can_approve = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'approve')
        
        context['can_edit'] = has_permission and self.object.status == 'draft'
        context['can_submit'] = has_permission and self.object.status == 'draft'
        context['can_approve'] = can_approve and self.object.status == 'submitted'
        context['can_reject'] = can_approve and self.object.status == 'submitted'
        context['can_pay'] = has_permission and self.object.status == 'approved'
        context['can_reverse'] = can_approve and self.object.status == 'paid'
        context['can_clear_cheque'] = (
            has_permission and self.object.status == 'paid'
            and self.object.paid_by_cheque and not self.object.cheque_cleared
        )
        context['today'] = date.today().isoformat()

        # Payment form for approved claims
        if self.object.status == 'approved':
            context['payment_form'] = ExpenseClaimPaymentForm(initial={'payment_date': date.today()})
        
        # Audit History
        context['audit_history'] = get_entity_audit_history('ExpenseClaim', self.object.pk)
        
        return context


@login_required
def expenseclaim_submit(request, pk):
    """Submit expense claim for approval."""
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    
    if claim.status != 'draft':
        messages.error(request, 'Only draft claims can be submitted.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    if claim.items.count() == 0:
        messages.error(request, 'Cannot submit claim without any expense items.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    claim.status = 'submitted'
    claim.save()
    from apps.core.audit import audit_expense_submit
    audit_expense_submit(claim, request.user, request=request)
    messages.success(request, f'Expense Claim {claim.claim_number} submitted for approval.')
    return redirect('purchase:expenseclaim_detail', pk=pk)


@login_required
def expenseclaim_approve(request, pk):
    """
    Approve an expense claim and post to accounting.
    Creates journal entry: Dr Expense, Dr VAT Recoverable, Cr Employee Payable
    """
    from apps.core.audit import audit_expense_approve
    
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    if claim.status != 'submitted':
        messages.error(request, 'Only submitted claims can be approved.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    claim.status = 'approved'
    claim.approved_by = request.user
    claim.approved_date = timezone.now()
    claim.save()
    
    # Post to accounting
    try:
        journal = claim.post_approval_journal(user=request.user)
        # Audit log with IP address
        audit_expense_approve(claim, request.user, request=request)
        messages.success(request, f'Expense Claim {claim.claim_number} approved and posted to accounting. Journal: {journal.entry_number}')
    except ValidationError as e:
        messages.warning(request, f'Claim approved but journal entry failed: {str(e)}')
    except Exception as e:
        messages.warning(request, f'Claim approved but journal entry failed: {str(e)}')
    
    return redirect('purchase:expenseclaim_detail', pk=pk)


@login_required
def expenseclaim_reject(request, pk):
    """Reject an expense claim."""
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    if claim.status != 'submitted':
        messages.error(request, 'Only submitted claims can be rejected.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    reason = request.POST.get('rejection_reason', '')
    claim.status = 'rejected'
    claim.rejection_reason = reason
    claim.save()

    from apps.core.audit import audit_expense_reject
    audit_expense_reject(claim, request.user, reason=reason, request=request)
    messages.success(request, f'Expense Claim {claim.claim_number} rejected.')
    return redirect('purchase:expenseclaim_detail', pk=pk)


@login_required
def expenseclaim_pay(request, pk):
    """
    Pay an approved expense claim.
    Creates journal entry: Dr Employee Payable, Cr Bank Account
    """
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    if claim.status != 'approved':
        messages.error(request, 'Only approved claims can be paid.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    
    if request.method == 'POST':
        form = ExpenseClaimPaymentForm(request.POST)
        if form.is_valid():
            try:
                journal = claim.post_payment_journal(
                    bank_account=form.cleaned_data.get('bank_account'),
                    credit_card=form.cleaned_data.get('credit_card'),
                    payment_date=form.cleaned_data['payment_date'],
                    reference=form.cleaned_data['payment_reference'],
                    user=request.user,
                    cheque_number=form.cleaned_data.get('cheque_number', ''),
                    cheque_bank=form.cleaned_data.get('cheque_bank', ''),
                    cheque_date=form.cleaned_data.get('cheque_date'),
                )
                from apps.core.audit import audit_expense_pay
                audit_expense_pay(claim, request.user, request=request)
                messages.success(request, f'Expense Claim {claim.claim_number} paid. Journal: {journal.entry_number}')
            except ValidationError as e:
                messages.error(request, str(e))
            except Exception as e:
                messages.error(request, f'Error processing payment: {str(e)}')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')

    return redirect('purchase:expenseclaim_detail', pk=pk)


@login_required
@require_POST
def expenseclaim_clear_cheque(request, pk):
    """Clear a cheque-paid expense claim (move from clearing account to bank)."""
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:expenseclaim_detail', pk=pk)
    clear_date = parse_date(request.POST.get('clear_date') or '')
    try:
        journal = claim.clear_cheque(clear_date, user=request.user)
        messages.success(request, f'Cheque cleared. Journal: {journal.entry_number}')
    except ValidationError as exc:
        messages.error(request, '; '.join(getattr(exc, 'messages', [str(exc)])))
    except Exception as exc:
        messages.error(request, f'Error clearing cheque: {exc}')
    return redirect('purchase:expenseclaim_detail', pk=pk)


@login_required
def expenseclaim_reverse(request, pk):
    """
    Reverse a PAID expense claim.

    Backs out BOTH posted journals (approval: expense + input VAT; payment: bank),
    so the full GL impact is unwound, then moves the claim to the terminal
    'reversed' status. Blocked automatically if the original entries fall in a
    filed/locked VAT period or a closed fiscal period.
    """
    from apps.core.audit import audit_journal_reverse, audit_expense_reverse

    claim = get_object_or_404(ExpenseClaim, pk=pk)

    # Reversal unwinds posted GL and input VAT, so gate it behind approve rights.
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:expenseclaim_detail', pk=pk)

    if claim.status != 'paid':
        messages.error(request, 'Only paid claims can be reversed.')
        return redirect('purchase:expenseclaim_detail', pk=pk)

    reason = (request.POST.get('reversal_reason') or '').strip() if request.method == 'POST' else ''

    payment_je = claim.payment_journal_entry
    approval_je = claim.journal_entry

    try:
        claim.reverse_claim(user=request.user, reason=reason)

        # Claim-level activity entry (shows on the claim's activity log).
        audit_expense_reverse(claim, request.user, reason=reason, request=request)

        # Audit each original -> its freshly created reversal entry.
        for original in (payment_je, approval_je):
            if not original:
                continue
            reversal = original.reversed_by.order_by('-id').first()
            if reversal:
                audit_journal_reverse(original, reversal, request.user, reason=reason, request=request)

        messages.success(
            request,
            f'Expense Claim {claim.claim_number} reversed. The expense, input VAT '
            f'and payment have been backed out of the General Ledger.'
        )
    except ValidationError as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f'Error reversing claim: {str(e)}')

    return redirect('purchase:expenseclaim_detail', pk=pk)


@require_GET
def public_expense_projects(request):
    """JSON: active projects for an employee code (public expense form)."""
    from .public_expense import resolve_employee_for_public_expense, projects_for_public_expense

    emp, err = resolve_employee_for_public_expense(request.GET.get('code', ''))
    if err:
        status = 404 if 'not found' in err.lower() else 400
        return JsonResponse({'ok': False, 'error': err}, status=status)
    rows = [
        {'id': p.pk, 'label': f'{p.project_code} — {p.name}'}
        for p in projects_for_public_expense(emp)
    ]
    return JsonResponse({
        'ok': True,
        'employee_name': emp.full_name,
        'projects': rows,
    })


@method_decorator(ensure_csrf_cookie, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class PublicExpenseSubmitView(TemplateView):
    """Public page for employees to submit bill receipts without logging in."""

    template_name = 'purchase/public_expense_submit.html'

    def get_context_data(self, **kwargs):
        from apps.hr.views_leave_extended import _public_leave_branding_context

        ctx = super().get_context_data(**kwargs)
        ctx.update(_public_leave_branding_context())
        ctx['title'] = 'Submit expense bills'
        ctx['preselect_project_id'] = (self.request.GET.get('project') or '').strip()
        return ctx

    def post(self, request, *args, **kwargs):
        from .public_expense import (
            create_public_expense_claim,
            projects_for_public_expense,
            resolve_employee_for_public_expense,
        )

        code = (request.POST.get('employee_code') or '').strip()
        emp, err = resolve_employee_for_public_expense(code)
        if err:
            messages.error(request, err)
            return self.get(request, *args, **kwargs)

        files = request.FILES.getlist('bills')
        if not files:
            messages.error(request, 'Attach at least one bill (PDF, image, or Excel).')
            return self.get(request, *args, **kwargs)

        project = None
        project_id = (request.POST.get('project') or '').strip()
        if project_id:
            if not project_id.isdigit():
                messages.error(request, 'Invalid project selected.')
                return self.get(request, *args, **kwargs)
            project = projects_for_public_expense(emp).filter(pk=int(project_id)).first()
            if not project:
                messages.error(request, 'You cannot submit expenses for the selected project.')
                return self.get(request, *args, **kwargs)

        claim, count = create_public_expense_claim(
            employee=emp,
            project=project,
            files=files,
        )
        messages.success(
            request,
            f'Thank you. {count} bill(s) submitted as claim {claim.claim_number}. '
            'Finance will review before approval.',
        )
        return redirect('purchase:public_expense_submit')


# ============ RECURRING EXPENSE VIEWS ============

class RecurringExpenseListView(PermissionRequiredMixin, ListView):
    """List all recurring expenses."""
    model = RecurringExpense
    template_name = 'purchase/recurringexpense_list.html'
    context_object_name = 'recurring_expenses'
    module_name = 'purchase'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = RecurringExpense.objects.filter(is_active=True).select_related(
            'vendor', 'expense_account', 'bank_account'
        )
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(vendor__name__icontains=search)
            )
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Recurring Expenses'
        context['status_choices'] = RecurringExpense.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'delete')
        context['today'] = date.today()
        
        # Metrics
        all_recurring = RecurringExpense.objects.filter(is_active=True)
        context['total_recurring'] = all_recurring.count()
        context['active_recurring'] = all_recurring.filter(status='active').count()
        context['monthly_total'] = all_recurring.filter(
            status='active', frequency='monthly'
        ).aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')
        
        # Due this month
        today = date.today()
        context['due_this_month'] = all_recurring.filter(
            status='active',
            next_run_date__year=today.year,
            next_run_date__month=today.month
        ).count()
        
        return context


class RecurringExpenseCreateView(CreatePermissionMixin, CreateView):
    """Create a new recurring expense."""
    model = RecurringExpense
    form_class = RecurringExpenseForm
    template_name = 'purchase/recurringexpense_form.html'
    success_url = reverse_lazy('purchase:recurringexpense_list')
    module_name = 'purchase'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Recurring Expense'
        context['today'] = date.today().isoformat()
        return context

    def get_initial(self):
        initial = super().get_initial()
        initial.setdefault('start_date', date.today())
        return initial
    
    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, f'Recurring Expense "{self.object.name}" created.')
        return redirect(self.success_url)


class RecurringExpenseUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit a recurring expense."""
    model = RecurringExpense
    form_class = RecurringExpenseForm
    template_name = 'purchase/recurringexpense_form.html'
    success_url = reverse_lazy('purchase:recurringexpense_list')
    module_name = 'purchase'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit: {self.object.name}'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, f'Recurring Expense "{self.object.name}" updated.')
        return redirect(self.success_url)


class RecurringExpenseDetailView(PermissionRequiredMixin, DetailView):
    """View recurring expense details and execution history."""
    model = RecurringExpense
    template_name = 'purchase/recurringexpense_detail.html'
    context_object_name = 'recurring_expense'
    module_name = 'purchase'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Recurring Expense: {self.object.name}'
        context['logs'] = self.object.logs.all()[:20]  # Last 20 executions
        
        has_permission = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'purchase', 'edit')
        context['can_edit'] = has_permission
        context['can_execute'] = has_permission and self.object.status == 'active'
        context['can_pause'] = has_permission and self.object.status == 'active'
        context['can_resume'] = has_permission and self.object.status == 'paused'
        
        return context


@login_required
def recurringexpense_delete(request, pk):
    """Soft delete a recurring expense."""
    expense = get_object_or_404(RecurringExpense, pk=pk)
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'delete'):
        expense.is_active = False
        expense.save()
        messages.success(request, f'Recurring Expense "{expense.name}" deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('purchase:recurringexpense_list')


@login_required
def recurringexpense_execute(request, pk):
    """Manually execute a recurring expense (generate expense and journal entry)."""
    expense = get_object_or_404(RecurringExpense, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:recurringexpense_detail', pk=pk)
    
    if expense.status != 'active':
        messages.error(request, 'Only active recurring expenses can be executed.')
        return redirect('purchase:recurringexpense_detail', pk=pk)
    
    try:
        log = expense.execute(user=request.user)
        if log:
            if log.status == 'success':
                messages.success(request, f'Recurring expense executed successfully. Journal: {log.journal_entry.entry_number if log.journal_entry else "N/A"}')
            else:
                messages.warning(request, f'Execution failed: {log.error_message}')
        else:
            messages.info(request, 'Expense not due for execution or already completed.')
    except Exception as e:
        messages.error(request, f'Error executing recurring expense: {str(e)}')
    
    return redirect('purchase:recurringexpense_detail', pk=pk)


@login_required
def recurringexpense_pause(request, pk):
    """Pause a recurring expense."""
    expense = get_object_or_404(RecurringExpense, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:recurringexpense_detail', pk=pk)
    
    if expense.status != 'active':
        messages.error(request, 'Only active recurring expenses can be paused.')
        return redirect('purchase:recurringexpense_detail', pk=pk)
    
    expense.status = 'paused'
    expense.save()
    messages.success(request, f'Recurring Expense "{expense.name}" paused.')
    return redirect('purchase:recurringexpense_detail', pk=pk)


@login_required
def recurringexpense_resume(request, pk):
    """Resume a paused recurring expense."""
    expense = get_object_or_404(RecurringExpense, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:recurringexpense_detail', pk=pk)
    
    if expense.status != 'paused':
        messages.error(request, 'Only paused recurring expenses can be resumed.')
        return redirect('purchase:recurringexpense_detail', pk=pk)
    
    expense.status = 'active'
    expense.save()
    messages.success(request, f'Recurring Expense "{expense.name}" resumed.')
    return redirect('purchase:recurringexpense_detail', pk=pk)



# ============ PAYMENT VOUCHER FOR VENDOR BILL ============

@login_required
def bill_make_payment(request, pk):
    """
    Record payment made for a vendor bill.
    SAP/Oracle Standard: Payment creates clearing entry for AP.

    Dr Accounts Payable
    Cr Bank
    """
    from apps.finance.models import BankAccount, CreditCard
    from .vendor_bill_payment import (
        record_vendor_bill_payment,
        resolve_bank_account,
        resolve_credit_card,
        parse_payment_date,
    )

    bill = get_object_or_404(VendorBill, pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_detail', pk=pk)

    if bill.status == 'draft':
        messages.error(request, 'Bill must be posted to accounting before making payment.')
        return redirect('purchase:bill_detail', pk=pk)

    if bill.balance <= 0:
        messages.error(request, 'Bill is already fully paid.')
        return redirect('purchase:bill_detail', pk=pk)

    if request.method == 'POST':
        payment_method = request.POST.get('payment_method', 'bank')
        bank_account_id = request.POST.get('bank_account')
        credit_card_id = request.POST.get('credit_card')
        reference = request.POST.get('reference', '')

        # Cash → resolve to the specific cash/petty-cash account the user picked.
        if payment_method == 'cash':
            cash_account_id = request.POST.get('cash_account')
            if cash_account_id:
                from apps.finance.payment_accounts import cash_gl_accounts_qs
                if cash_gl_accounts_qs().filter(pk=cash_account_id).exists():
                    payment_method = f'cash_{cash_account_id}'

        try:
            amount = Decimal(request.POST.get('amount'))
            if amount <= 0:
                raise ValueError('Amount must be positive')
            if amount > bill.balance:
                messages.warning(request, f'Amount exceeds balance. Adjusted to {bill.balance}')
                amount = bill.balance
        except (ValueError, InvalidOperation) as exc:
            messages.error(request, f'Invalid amount: {exc}')
            return redirect('purchase:bill_detail', pk=pk)

        try:
            bank_account = resolve_bank_account(payment_method, bank_account_id)
            credit_card = resolve_credit_card(payment_method, credit_card_id)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect('purchase:bill_detail', pk=pk)

        payment_date = parse_payment_date(request.POST.get('payment_date'))
        cheque_date = parse_payment_date(request.POST.get('cheque_date')) if request.POST.get('cheque_date') else None

        payment, error = record_vendor_bill_payment(
            bill,
            amount,
            payment_method,
            bank_account,
            payment_date,
            reference,
            request.user,
            credit_card=credit_card,
            cheque_number=request.POST.get('cheque_number', '').strip(),
            cheque_bank=request.POST.get('cheque_bank', '').strip(),
            cheque_date=cheque_date,
        )
        if error:
            messages.error(request, error)
        else:
            messages.success(
                request,
                f'Payment of AED {payment.amount:,.2f} recorded. Voucher: {payment.payment_number}',
            )

        return redirect('purchase:bill_detail', pk=pk)

    from apps.finance.payment_accounts import bank_accounts_qs, cash_gl_accounts_qs
    bank_accounts = bank_accounts_qs()
    context = {
        'title': f'Make Payment - {bill.bill_number}',
        'bill': bill,
        'bank_accounts': bank_accounts,
        'cash_accounts': cash_gl_accounts_qs(),
        'credit_cards': CreditCard.objects.filter(is_active=True),
        'today': date.today().strftime('%Y-%m-%d'),
    }
    return render(request, 'purchase/bill_make_payment.html', context)


def bill_payment_voucher_pdf(request, bill_pk, payment_pk):
    """Printable payment voucher for a payment made against a vendor bill."""
    from django.template.loader import get_template
    from apps.finance.models import Payment
    from apps.core.pdf_branding import (
        compact_pdf_header_for_bill_payment,
        merge_pdf_branding_with_compact_header,
    )

    bill = get_object_or_404(
        VendorBill.objects.select_related('vendor'),
        pk=bill_pk,
    )
    payment = get_object_or_404(
        Payment.objects.select_related('bank_account', 'journal_entry'),
        pk=payment_pk,
        bill_id=bill.pk,
        payment_type='made',
    )

    if payment.status == 'cancelled':
        messages.error(request, 'This payment was cancelled.')
        return redirect('purchase:bill_detail', pk=bill_pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_detail', pk=bill_pk)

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
            return number_to_words(n // 1000) + ' Thousand' + ('' if n % 1000 == 0 else ' ' + number_to_words(n % 1000))
        if n < 1000000000:
            return number_to_words(n // 1000000) + ' Million' + ('' if n % 1000000 == 0 else ' ' + number_to_words(n % 1000000))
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

    balance_after = bill.total_amount
    for p in Payment.objects.filter(
        bill=bill,
        payment_type='made',
        status='confirmed',
    ).order_by('payment_date', 'pk'):
        balance_after -= p.amount
        if p.pk == payment.pk:
            break

    output_format = request.GET.get('format', 'html')
    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'bill': bill,
            'payment': payment,
            'amount_words': amount_words,
            'balance_after': balance_after,
            'is_pdf': True,
        },
        compact_pdf_header_for_bill_payment(bill, payment),
        for_weasyprint=output_format == 'pdf',
    )

    if output_format == 'pdf':
        try:
            from apps.core.pdf_branding import write_weasyprint_pdf

            template = get_template('purchase/bill_payment_voucher_pdf.html')
            html_string = template.render(context)
            pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
            response = HttpResponse(pdf, content_type='application/pdf')
            safe_ref = payment.payment_number.replace('/', '-')
            response['Content-Disposition'] = f'inline; filename="PaymentVoucher_{safe_ref}.pdf"'
            return response
        except ImportError:
            messages.info(request, 'PDF generation requires WeasyPrint. Showing printable HTML version.')
        except Exception as exc:
            messages.warning(request, f'PDF generation failed ({exc}). Showing printable HTML version.')

    return render(request, 'purchase/bill_payment_voucher_pdf.html', context)


@login_required
@require_POST
def bill_bulk_pay_prepare(request):
    """Post draft bills and return payment summary for the bulk payment modal."""
    from apps.core.audit import audit_bill_post
    from apps.finance.models import BankAccount, CreditCard

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    bill_ids = request.POST.getlist('bill_ids')
    if not bill_ids:
        return JsonResponse({'error': 'Select at least one bill.'}, status=400)

    bills = list(
        VendorBill.objects.filter(pk__in=bill_ids, is_active=True).select_related('vendor')
    )
    if not bills:
        return JsonResponse({'error': 'No valid bills selected.'}, status=400)

    posting_errors = []
    for bill in bills:
        if bill.status != 'draft':
            continue
        try:
            bill.post_to_accounting(user=request.user)
            try:
                audit_bill_post(bill, request.user, request=request)
            except Exception as audit_exc:
                posting_errors.append(f'{bill.bill_number}: posted but audit log failed — {audit_exc}')
        except (ValidationError, Exception) as exc:
            posting_errors.append(f'{bill.bill_number}: {exc}')

    bills = list(
        VendorBill.objects.filter(pk__in=bill_ids, is_active=True).select_related('vendor')
    )

    payable_bills = []
    total_balance = Decimal('0.00')
    for bill in bills:
        bill.refresh_from_db()
        if bill.status == 'draft' or bill.balance <= 0:
            continue
        payable_bills.append({
            'id': bill.pk,
            'bill_number': bill.bill_number,
            'vendor': bill.vendor.name,
            'balance': str(bill.balance),
        })
        total_balance += bill.balance

    if not payable_bills:
        error = 'No bills available for payment.'
        if posting_errors:
            error = posting_errors[0]
        return JsonResponse({'error': error, 'posting_errors': posting_errors}, status=400)

    from apps.finance.payment_accounts import bank_accounts_qs as _bank_qs
    bank_accounts = [
        {
            'id': bank.pk,
            'name': str(bank),
        }
        for bank in _bank_qs()
    ]

    credit_cards = [
        {
            'id': card.pk,
            'name': str(card),
        }
        for card in CreditCard.objects.filter(is_active=True)
    ]

    from apps.finance.payment_accounts import cash_gl_accounts_qs
    cash_accounts = [
        {
            'id': acc.pk,
            'name': f'{acc.code} - {acc.name}',
        }
        for acc in cash_gl_accounts_qs()
    ]

    return JsonResponse({
        'bills': payable_bills,
        'total_balance': str(total_balance),
        'bank_accounts': bank_accounts,
        'cash_accounts': cash_accounts,
        'credit_cards': credit_cards,
        'today': date.today().strftime('%Y-%m-%d'),
        'posting_errors': posting_errors,
    })


@login_required
@require_POST
def bill_bulk_pay(request):
    """Record payments for multiple vendor bills from the list bulk payment modal."""
    from .vendor_bill_payment import (
        record_vendor_bill_payment,
        resolve_bank_account,
        resolve_credit_card,
        parse_payment_date,
    )

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'purchase', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_list')

    bill_ids = request.POST.getlist('bill_ids')
    if not bill_ids:
        messages.error(request, 'Select at least one bill.')
        return redirect('purchase:bill_list')

    payment_method = request.POST.get('payment_method', 'bank')
    reference = request.POST.get('reference', '')

    # Cash → resolve to the specific cash/petty-cash account the user picked.
    if payment_method == 'cash':
        cash_account_id = request.POST.get('cash_account')
        if cash_account_id:
            from apps.finance.payment_accounts import cash_gl_accounts_qs
            if cash_gl_accounts_qs().filter(pk=cash_account_id).exists():
                payment_method = f'cash_{cash_account_id}'

    try:
        bank_account = resolve_bank_account(payment_method, request.POST.get('bank_account'))
        credit_card = resolve_credit_card(payment_method, request.POST.get('credit_card'))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('purchase:bill_list')

    payment_date = parse_payment_date(request.POST.get('payment_date'))

    try:
        total_payment_amount = Decimal(request.POST.get('amount', '0'))
        if total_payment_amount <= 0:
            raise ValueError('Amount must be positive')
    except (ValueError, InvalidOperation) as exc:
        messages.error(request, f'Invalid amount: {exc}')
        return redirect('purchase:bill_list')

    bills = list(
        VendorBill.objects.filter(pk__in=bill_ids, is_active=True)
        .select_related('vendor')
        .order_by('bill_date', 'pk')
    )

    from apps.core.audit import audit_bill_post

    success_count = 0
    errors = []

    for bill in bills:
        if bill.status != 'draft':
            continue
        try:
            bill.post_to_accounting(user=request.user)
            audit_bill_post(bill, request.user, request=request)
        except (ValidationError, Exception) as exc:
            errors.append(f'{bill.bill_number}: could not post — {exc}')

    bills = list(
        VendorBill.objects.filter(pk__in=bill_ids, is_active=True)
        .select_related('vendor')
        .order_by('bill_date', 'pk')
    )

    remaining = total_payment_amount

    for bill in bills:
        if bill.status == 'draft' or bill.balance <= 0:
            continue
        if remaining <= 0:
            break

        pay_amount = min(bill.balance, remaining)
        payment, error = record_vendor_bill_payment(
            bill,
            pay_amount,
            payment_method,
            bank_account,
            payment_date,
            reference,
            request.user,
            credit_card=credit_card,
        )
        if error:
            errors.append(f'{bill.bill_number}: {error}')
        else:
            success_count += 1
            remaining -= pay_amount

    if success_count:
        messages.success(request, f'Payment recorded for {success_count} bill(s).')
    for err in errors:
        messages.error(request, err)
    if not success_count and not errors:
        messages.warning(request, 'No payments were recorded.')

    return redirect('purchase:bill_list')
