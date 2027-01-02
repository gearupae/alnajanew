"""
Finance Views - UAE VAT & Corporate Tax Compliant
Chart of Accounts, Journal Entries, Payments, Reports
"""
from django.views.decorators.http import require_POST
from django.db import transaction
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.contrib import messages
from django.shortcuts import render, redirect, get_object_or_404
from django.views.generic import ListView, CreateView, UpdateView, DetailView, TemplateView
from django.urls import reverse, reverse_lazy
from django.db.models import Q, Sum, F, Count
from django.db.models.functions import Coalesce
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import JsonResponse, HttpResponse
from datetime import date, timedelta, datetime
from decimal import Decimal
from collections import defaultdict

User = get_user_model()

from .models import (
    Account, AccountType, AccountCategory, FiscalYear, AccountingPeriod, JournalEntry, JournalEntryLine, 
    TaxCode, Payment, PaymentAttachment, BankAccount, ExpenseClaim, ExpenseItem, VATReturn, CorporateTaxComputation,
    Budget, BudgetLine, BankTransfer, BankReconciliation, BankStatement, BankStatementLine,
    ReconciliationItem, OpeningBalanceEntry, OpeningBalanceLine, WriteOff, ExchangeRate,
    AccountMapping, AccountingSettings, GL_REPORT_STATUSES, CreditCard
)
from .forms import (
    AccountForm, FiscalYearForm, AccountingPeriodForm, JournalEntryForm, JournalEntryLineFormSet,
    PaymentForm, TaxCodeForm, BankAccountForm, CreditCardForm, ExpenseClaimForm, ExpenseItemFormSet,
    VATReturnForm, CorporateTaxForm, BudgetForm, BudgetLineFormSet, BankTransferForm,
    BankReconciliationForm, BankStatementForm, BankStatementLineFormSet,
    OpeningBalanceEntryForm, OpeningBalanceLineFormSet, WriteOffForm, ExchangeRateForm
)
from django import forms
from apps.core.mixins import PermissionRequiredMixin, CreatePermissionMixin, UpdatePermissionMixin
from apps.core.utils import PermissionChecker
from apps.finance.coa_utils import resolve_parent_accounts


# ============ CHART OF ACCOUNTS VIEWS ============

class AccountListView(PermissionRequiredMixin, ListView):
    model = Account
    template_name = 'finance/account_list.html'
    context_object_name = 'accounts'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        queryset = Account.objects.filter(is_active=True).select_related('parent')
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(code__icontains=search) | Q(name__icontains=search)
            )
        
        account_type = self.request.GET.get('type')
        if account_type:
            queryset = queryset.filter(account_type=account_type)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Chart of Accounts'
        context['account_types'] = AccountType.choices
        context['form'] = kwargs.get('form') or AccountForm()
        context['show_account_form'] = kwargs.get('show_account_form', False)
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'delete')
        parent_qs = Account.objects.filter(is_active=True).order_by('code')
        context['account_code_options'] = parent_qs
        context['account_parent_options'] = [
            {'id': acc.id, 'label': f'{acc.code} - {acc.name}'}
            for acc in parent_qs
        ]
        
        accounts = list(context['accounts'])
        parent_map = resolve_parent_accounts(accounts)

        # Flag abnormal balances and attach resolved parent for display
        for account in accounts:
            account.abnormal = account.has_abnormal_balance
            account.resolved_parent = parent_map.get(account.id)

        context['accounts'] = accounts
        return context
    
    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('finance:account_list')
        
        form = AccountForm(request.POST)
        if form.is_valid():
            account = form.save(commit=False)
            account.opening_balance = Decimal('0.00')
            account.save()
            messages.success(request, f'Account {account.code} created.')
            return redirect('finance:account_list')
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        self.object_list = self.get_queryset()
        context = self.get_context_data(form=form, show_account_form=True)
        return self.render_to_response(context)


class AccountUpdateView(UpdatePermissionMixin, UpdateView):
    model = Account
    form_class = AccountForm
    template_name = 'finance/account_form.html'
    success_url = reverse_lazy('finance:account_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Account: {self.object.code}'
        parent_qs = Account.objects.filter(is_active=True).order_by('code').exclude(pk=self.object.pk)
        context['account_code_options'] = parent_qs
        context['account_parent_options'] = [
            {'id': acc.id, 'label': f'{acc.code} - {acc.name}'}
            for acc in parent_qs
        ]
        return context
    
    def form_valid(self, form):
        messages.success(self.request, f'Account {form.instance.code} updated.')
        return super().form_valid(form)


@login_required
def account_delete(request, pk):
    """Soft delete - system accounts cannot be deleted."""
    account = get_object_or_404(Account, pk=pk)
    if account.is_system:
        messages.error(request, 'System accounts cannot be deleted.')
        return redirect('finance:account_list')
    
    if request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'delete'):
        account.is_active = False
        account.save()
        messages.success(request, f'Account {account.code} deleted.')
    else:
        messages.error(request, 'Permission denied.')
    return redirect('finance:account_list')


# ============ JOURNAL ENTRY VIEWS ============

class JournalEntryListView(PermissionRequiredMixin, ListView):
    model = JournalEntry
    template_name = 'finance/journal_list.html'
    context_object_name = 'entries'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = JournalEntry.objects.filter(is_active=True)
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(entry_number__icontains=search) | Q(reference__icontains=search)
            )
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Journal Entries'
        context['status_choices'] = JournalEntry.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['today'] = date.today().isoformat()
        return context


def journal_entry_leaf_accounts():
    """Active GL accounts that can receive postings (no active child accounts)."""
    return (
        Account.objects.filter(is_active=True)
        .annotate(active_child_count=Count('children', filter=Q(children__is_active=True)))
        .filter(active_child_count=0)
        .order_by('code')
    )


def journal_party_accounts():
    """AR / AP control account ids (Account Mapping) for the journal form's
    Party column: a customer picker on AR lines, a vendor picker on AP lines."""
    from .party_ledger import control_account_ids

    ar_ids, ap_ids = control_account_ids()
    return {'ar': sorted(ar_ids), 'ap': sorted(ap_ids)}


class JournalEntryCreateView(CreatePermissionMixin, CreateView):
    model = JournalEntry
    form_class = JournalEntryForm
    template_name = 'finance/journal_form.html'
    success_url = reverse_lazy('finance:journal_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Journal Entry'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['lines_formset'] = JournalEntryLineFormSet(self.request.POST)
        else:
            context['lines_formset'] = JournalEntryLineFormSet()
        accounts = journal_entry_leaf_accounts()
        context['accounts'] = accounts
        context['accounts_json'] = [
            {'id': acc.id, 'label': f'{acc.code} - {acc.name}'}
            for acc in accounts
        ]
        context['party_accounts_json'] = journal_party_accounts()
        return context
    
    def form_valid(self, form):
        context = self.get_context_data()
        lines_formset = context['lines_formset']
        
        if lines_formset.is_valid():
            self.object = form.save()
            lines_formset.instance = self.object
            lines_formset.save()
            self.object.calculate_totals()
            
            if not self.object.is_balanced:
                messages.warning(self.request, f'Journal Entry {self.object.entry_number} created but is UNBALANCED. Please correct before posting.')
            else:
                messages.success(self.request, f'Journal Entry {self.object.entry_number} created.')
            return redirect(self.success_url)
        else:
            return self.render_to_response(self.get_context_data(form=form))


class JournalEntryUpdateView(UpdatePermissionMixin, UpdateView):
    model = JournalEntry
    form_class = JournalEntryForm
    template_name = 'finance/journal_form.html'
    success_url = reverse_lazy('finance:journal_list')
    module_name = 'finance'
    
    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        # Use the new is_editable property for SAP/Oracle compliant rules
        if not obj.is_editable:
            reason = obj.edit_restriction_reason or 'This journal entry cannot be edited.'
            messages.error(self.request, reason)
            return None
        return obj
    
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object is None:
            return redirect('finance:journal_list')
        return super().get(request, *args, **kwargs)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Journal Entry: {self.object.entry_number}'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['lines_formset'] = JournalEntryLineFormSet(self.request.POST, instance=self.object)
        else:
            context['lines_formset'] = JournalEntryLineFormSet(instance=self.object)
        accounts = journal_entry_leaf_accounts()
        context['accounts'] = accounts
        context['accounts_json'] = [
            {'id': acc.id, 'label': f'{acc.code} - {acc.name}'}
            for acc in accounts
        ]
        context['party_accounts_json'] = journal_party_accounts()
        return context
    
    def form_valid(self, form):
        context = self.get_context_data()
        lines_formset = context['lines_formset']
        
        if lines_formset.is_valid():
            self.object = form.save()
            lines_formset.save()
            self.object.calculate_totals()
            messages.success(self.request, f'Journal Entry {self.object.entry_number} updated.')
            return redirect(self.success_url)
        else:
            return self.render_to_response(self.get_context_data(form=form))


class JournalEntryDetailView(PermissionRequiredMixin, DetailView):
    model = JournalEntry
    template_name = 'finance/journal_detail.html'
    context_object_name = 'entry'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        from apps.core.audit import get_entity_audit_history
        
        context = super().get_context_data(**kwargs)
        context['title'] = f'Journal Entry: {self.object.entry_number}'
        
        has_edit_permission = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        )
        
        # Use new SAP/Oracle compliant properties
        context['can_edit'] = has_edit_permission and self.object.is_editable
        context['can_delete'] = has_edit_permission and self.object.is_deletable
        context['can_post'] = has_edit_permission and self.object.is_editable and self.object.is_balanced and self.object.line_count >= 2
        reversible = has_edit_permission and self.object.is_reversible
        context['reversal_block'] = self.object.source_reversal_block if reversible else ''
        context['can_reverse'] = reversible and not context['reversal_block']
        
        # Show reason why actions are blocked
        context['edit_restriction_reason'] = self.object.edit_restriction_reason
        context['is_system_generated'] = self.object.is_system_generated
        context['is_locked'] = self.object.is_locked
        
        # Audit History
        context['audit_history'] = get_entity_audit_history('JournalEntry', self.object.pk)

        # AP soft-warning: surfaced by journal_post when force_ap not yet confirmed.
        session_key = f'ap_warning_{self.object.pk}'
        context['ap_warning'] = self.request.session.pop(session_key, None)

        return context


@login_required
def journal_post(request, pk):
    """Post a journal entry - validates balance, min lines, leaf accounts, period."""
    from apps.core.audit import audit_journal_post

    entry = get_object_or_404(JournalEntry, pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:journal_list')

    if entry.status != 'draft':
        messages.error(request, 'Only draft entries can be posted.')
        return redirect('finance:journal_detail', pk=pk)

    # force_ap=1 means the user clicked "Post Anyway" on the AP soft-warning prompt.
    force_ap = request.GET.get('force_ap') == '1' or request.POST.get('force_ap') == '1'

    # Validate before posting — skip AP warning if user already confirmed.
    errors = entry.validate_for_posting(user=request.user, skip_ap_warning=force_ap)
    if errors:
        for error in errors:
            messages.error(request, error)
        return redirect('finance:journal_detail', pk=pk)

    # Check for soft AP warning (only present when force_ap is False).
    ap_warning = getattr(entry, '_ap_warning', None)
    if ap_warning and not force_ap:
        # Surface the warning and show "Post Anyway" / "Cancel" in the template.
        request.session[f'ap_warning_{pk}'] = ap_warning
        return redirect('finance:journal_detail', pk=pk)

    # Clear any stale session warning before posting.
    request.session.pop(f'ap_warning_{pk}', None)

    try:
        entry.post(user=request.user)
        audit_journal_post(entry, request.user, request=request)
        messages.success(request, f'Journal Entry {entry.entry_number} posted successfully.')
    except ValidationError as e:
        for error in e.messages:
            messages.error(request, error)
    except Exception as e:
        messages.error(request, str(e))

    return redirect('finance:journal_detail', pk=pk)


@login_required
def journal_reverse(request, pk):
    """
    Reverse a posted journal entry - creates auto-reversal entry.
    This is the ONLY way to correct posted transactions (SAP/Oracle compliant).
    """
    from apps.core.audit import audit_journal_reverse
    
    entry = get_object_or_404(JournalEntry, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:journal_list')
    
    if not entry.is_reversible:
        if entry.status != 'posted':
            messages.error(request, 'Only posted entries can be reversed.')
        elif entry.period and entry.period.is_locked:
            messages.error(request, f'Cannot reverse - accounting period {entry.period.name} is locked.')
        elif entry.fiscal_year and entry.fiscal_year.is_closed:
            messages.error(request, f'Cannot reverse - fiscal year {entry.fiscal_year.name} is closed.')
        else:
            messages.error(request, 'This journal entry cannot be reversed.')
        return redirect('finance:journal_detail', pk=pk)

    if entry.source_reversal_block:
        messages.error(request, entry.source_reversal_block)
        return redirect('finance:journal_detail', pk=pk)
    
    reason = request.POST.get('reason', 'User requested reversal')
    
    try:
        reversal = entry.reverse(user=request.user, reason=reason)
        # Audit log with IP address
        audit_journal_reverse(entry, reversal, request.user, reason=reason, request=request)
        messages.success(request, f'Journal Entry {entry.entry_number} reversed. Reversal entry: {reversal.entry_number}')
        return redirect('finance:journal_detail', pk=reversal.pk)
    except ValidationError as e:
        for error in e.messages:
            messages.error(request, error)
    except Exception as e:
        messages.error(request, str(e))
    
    return redirect('finance:journal_detail', pk=pk)


@login_required
def journal_delete(request, pk):
    """
    Delete a draft journal entry.
    Only draft (unposted) entries can be deleted.
    Posted entries must be reversed instead.
    """
    entry = get_object_or_404(JournalEntry, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'delete')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:journal_list')
    
    if entry.status != 'draft':
        messages.error(request, 'Only draft entries can be deleted. Posted entries must be reversed.')
        return redirect('finance:journal_detail', pk=pk)
    
    if entry.is_system_generated:
        messages.error(request, 'System-generated entries cannot be deleted. Cancel the source document instead.')
        return redirect('finance:journal_detail', pk=pk)
    
    entry_number = entry.entry_number
    entry.delete()
    messages.success(request, f'Journal Entry {entry_number} deleted successfully.')
    
    return redirect('finance:journal_list')


# ============ PAYMENT VIEWS ============

def _save_payment_attachments(request, payment):
    """Add uploaded files and remove any checked existing attachments."""
    remove_ids = [pk for pk in request.POST.getlist('remove_attachment') if str(pk).isdigit()]
    if remove_ids:
        payment.attachments.filter(pk__in=remove_ids).delete()

    errors = []
    for uploaded in request.FILES.getlist('attachments'):
        att = PaymentAttachment(
            payment=payment,
            file=uploaded,
            filename=getattr(uploaded, 'name', '') or '',
            uploaded_by=request.user if request.user.is_authenticated else None,
        )
        try:
            att.full_clean()
            att.save()
        except ValidationError as exc:
            name = getattr(uploaded, 'name', 'File')
            if hasattr(exc, 'message_dict'):
                msgs = []
                for field_errors in exc.message_dict.values():
                    msgs.extend(field_errors)
                detail = '; '.join(str(m) for m in msgs)
            else:
                detail = '; '.join(str(m) for m in getattr(exc, 'messages', [exc]))
            errors.append(f'{name}: {detail}' if detail else str(name))
    if errors:
        messages.warning(request, 'Some attachments were not saved: ' + ' '.join(errors))


class PaymentListView(PermissionRequiredMixin, ListView):
    model = Payment
    template_name = 'finance/payment_list.html'
    context_object_name = 'payments'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = Payment.objects.filter(is_active=True).select_related(
            'bank_account', 'account', 'cash_account', 'journal_entry'
        ).prefetch_related('attachments')
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(payment_number__icontains=search) |
                Q(party_name__icontains=search) |
                Q(reference__icontains=search)
            )
        
        payment_type = self.request.GET.get('type')
        if payment_type:
            queryset = queryset.filter(payment_type=payment_type)

        # Dedicated customer / vendor (party) name filter.
        party = (self.request.GET.get('party') or '').strip()
        if party:
            queryset = queryset.filter(party_name__icontains=party)

        # Last-entered first (by entry order, not payment date), so a newly
        # recorded payment always appears at the top regardless of its date.
        return queryset.order_by('-created_at', '-id')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Payments'
        context['type_choices'] = Payment.PAYMENT_TYPE_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['can_delete'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'delete')
        context['today'] = date.today().isoformat()
        
        # Summary
        payments = self.get_queryset()
        context['total_received'] = payments.filter(payment_type='received').aggregate(Sum('amount'))['amount__sum'] or 0
        context['total_made'] = payments.filter(payment_type='made').aggregate(Sum('amount'))['amount__sum'] or 0
        return context


class PaymentCreateView(CreatePermissionMixin, CreateView):
    model = Payment
    form_class = PaymentForm
    template_name = 'finance/payment_form.html'
    module_name = 'finance'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Payment'
        context['today'] = date.today().isoformat()
        return context

    def form_valid(self, form):
        from apps.core.audit import audit_payment_create
        response = super().form_valid(form)
        _save_payment_attachments(self.request, self.object)
        try:
            audit_payment_create(self.object, self.request.user, request=self.request)
        except Exception:
            pass
        messages.success(self.request, 'Payment created.')
        return response

    def get_success_url(self):
        return reverse_lazy('finance:payment_detail', kwargs={'pk': self.object.pk})


class PaymentDetailView(PermissionRequiredMixin, DetailView):
    """View payment details with audit history."""
    model = Payment
    template_name = 'finance/payment_detail.html'
    context_object_name = 'payment'
    module_name = 'finance'
    permission_type = 'view'

    def get_queryset(self):
        return Payment.objects.select_related(
            'bank_account', 'account', 'cash_account', 'journal_entry'
        ).prefetch_related('journal_entry__lines__account', 'attachments')
    
    def get_context_data(self, **kwargs):
        from apps.core.audit import get_entity_audit_history
        
        context = super().get_context_data(**kwargs)
        context['title'] = f'Payment: {self.object.payment_number}'
        
        has_permission = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        )
        context['can_edit'] = has_permission and self.object.status == 'draft'
        context['can_cancel'] = has_permission and self.object.status == 'confirmed'
        context['can_post'] = has_permission and self.object.status == 'draft'
        
        # Audit History
        context['audit_history'] = get_entity_audit_history('Payment', self.object.pk)
        
        return context


class PaymentUpdateView(UpdatePermissionMixin, UpdateView):
    model = Payment
    form_class = PaymentForm
    template_name = 'finance/payment_form.html'
    success_url = reverse_lazy('finance:payment_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Payment: {self.object.payment_number}'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        from apps.core.audit import audit_payment_update
        response = super().form_valid(form)
        _save_payment_attachments(self.request, self.object)
        try:
            audit_payment_update(self.object, self.request.user, request=self.request)
        except Exception:
            pass
        messages.success(self.request, f'Payment {form.instance.payment_number} updated.')
        return response


@login_required
@require_POST
def payment_cancel(request, pk):
    """Cancel a payment — reverse GL and roll back linked invoice/bill paid amounts."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:payment_list')

    payment = get_object_or_404(Payment, pk=pk)
    if payment.status == 'cancelled':
        messages.error(request, 'Payment is already cancelled.')
        return redirect('finance:payment_list')

    from django.utils import timezone

    try:
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=pk)
            if payment.status == 'cancelled':
                raise ValidationError('Payment is already cancelled.')

            reversal = None
            if payment.journal_entry and payment.journal_entry.status == 'posted':
                reversal = payment.journal_entry.reverse(
                    user=request.user,
                    reason=f'Payment {payment.payment_number} cancelled',
                )

            amt = (payment.allocated_amount or payment.amount).quantize(Decimal('0.01'))
            invoice = payment.resolve_linked_invoice()
            if invoice:
                invoice = invoice.__class__.objects.select_for_update().get(pk=invoice.pk)
                invoice.paid_amount = max(
                    Decimal('0.00'),
                    (invoice.paid_amount - amt).quantize(Decimal('0.01')),
                )
                if invoice.paid_amount <= 0:
                    invoice.status = 'posted'
                elif invoice.paid_amount >= invoice.total_amount:
                    invoice.status = 'paid'
                else:
                    invoice.status = 'partial'
                invoice.save(update_fields=['paid_amount', 'status'])
            else:
                bill = payment.resolve_linked_bill()
                if bill:
                    bill = bill.__class__.objects.select_for_update().get(pk=bill.pk)
                    bill.paid_amount = max(
                        Decimal('0.00'),
                        (bill.paid_amount - amt).quantize(Decimal('0.01')),
                    )
                    if bill.paid_amount <= 0:
                        bill.status = 'posted'
                    elif bill.paid_amount >= bill.total_amount:
                        bill.status = 'paid'
                    else:
                        bill.status = 'partial'
                    bill.save(update_fields=['paid_amount', 'status'])

            payment.status = 'cancelled'
            payment.cancelled_date = timezone.now()
            payment.cancellation_reason = request.POST.get('reason', 'User requested cancellation')
            if reversal:
                payment.reversal_entry = reversal
            payment.save()
    except ValidationError as e:
        messages.error(request, str(e))
        return redirect('finance:payment_detail', pk=pk)
    except Exception as e:
        messages.error(request, f'Could not cancel payment: {e}')
        return redirect('finance:payment_detail', pk=pk)

    try:
        from apps.core.audit import audit_payment_cancel
        audit_payment_cancel(payment, request.user, reason=payment.cancellation_reason, request=request)
    except Exception:
        pass

    messages.success(request, f'Payment {payment.payment_number} cancelled.')
    return redirect('finance:payment_list')


@login_required
@require_POST
def payment_delete(request, pk):
    """Delete a draft payment (soft delete)."""
    payment = get_object_or_404(Payment, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'delete')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:payment_list')
    
    if payment.status != 'draft':
        messages.error(request, 'Only draft payments can be deleted.')
        return redirect('finance:payment_list')
    
    # Soft delete
    payment.is_active = False
    payment.save()

    try:
        from apps.core.audit import audit_payment_delete
        audit_payment_delete(payment, request.user, request=request)
    except Exception:
        pass

    messages.success(request, f'Payment {payment.payment_number} deleted.')
    return redirect('finance:payment_list')


# ============ TAX CODE VIEWS ============

class TaxCodeListView(PermissionRequiredMixin, ListView):
    model = TaxCode
    template_name = 'finance/taxcode_list.html'
    context_object_name = 'taxcodes'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        return TaxCode.objects.filter(is_active=True)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Tax Codes'
        context['form'] = TaxCodeForm()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        return context
    
    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('finance:taxcode_list')
        
        form = TaxCodeForm(request.POST)
        if form.is_valid():
            taxcode = form.save()
            messages.success(request, f'Tax Code {taxcode.code} created.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        return redirect('finance:taxcode_list')


# ============ FINANCIAL REPORTS ============

@login_required
def trial_balance(request):
    """
    Standard Trial Balance Report (As at Date) - UAE Accounting Standard.
    
    IFRS & UAE Audit Compliant - Shows NET BALANCE as of a specific date.
    Grouped by Account Type and Category for professional presentation.
    
    Grouping Hierarchy:
    1. ASSETS (Current Assets, Non-Current Assets)
    2. LIABILITIES (Current Liabilities)
    3. EQUITY / CAPITAL
    4. INCOME
    5. EXPENSES (Cost of Sales, Operating Expenses)
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Get as-of date (default: today)
    today = date.today()
    as_of_date_str = request.GET.get('as_of_date', today.isoformat())
    export_format = request.GET.get('format', '')
    show_zero_balances = request.GET.get('show_zero', '') == '1'
    
    try:
        as_of_date = datetime.strptime(as_of_date_str, '%Y-%m-%d').date()
    except ValueError:
        as_of_date = today
    
    accounts = Account.objects.filter(is_active=True).order_by('account_type', 'account_category', 'code')
    
    # Group definitions for UAE standard Trial Balance
    GROUP_STRUCTURE = {
        'asset': {
            'name': 'ASSETS',
            'subgroups': {
                'current_assets': {
                    'name': 'Current Assets',
                    'categories': ['cash_bank', 'trade_receivables', 'tax_receivables', 'inventory', 'prepaid', 'other_current_assets'],
                },
                'non_current_assets': {
                    'name': 'Non-Current Assets (Fixed Assets)',
                    'categories': ['fixed_furniture', 'fixed_it', 'fixed_vehicles', 'fixed_other', 'intangible', 'accum_depreciation'],
                },
            }
        },
        'liability': {
            'name': 'LIABILITIES',
            'subgroups': {
                'current_liabilities': {
                    'name': 'Current Liabilities',
                    'categories': ['trade_payables', 'tax_payables', 'accrued_liabilities', 'other_current_liabilities'],
                },
                'non_current_liabilities': {
                    'name': 'Non-Current Liabilities',
                    'categories': ['long_term_liabilities'],
                },
            }
        },
        'equity': {
            'name': 'EQUITY / CAPITAL',
            'subgroups': {
                'capital': {
                    'name': 'Capital & Reserves',
                    'categories': ['capital', 'reserves', 'retained_earnings'],
                },
            }
        },
        'income': {
            'name': 'INCOME',
            'subgroups': {
                'revenue': {
                    'name': 'Revenue',
                    'categories': ['operating_revenue', 'other_income'],
                },
            }
        },
        'expense': {
            'name': 'EXPENSES',
            'subgroups': {
                'cost_of_sales': {
                    'name': 'Cost of Sales',
                    'categories': ['cost_of_sales'],
                },
                'operating_expenses': {
                    'name': 'Operating Expenses',
                    'categories': ['rent_expense', 'salary_expense', 'banking_expense', 'bad_debts', 
                                   'depreciation_expense', 'utilities', 'project_costs', 'marketing', 
                                   'admin_expense', 'other_expense'],
                },
            }
        },
    }
    
    # Process accounts and calculate balances
    grouped_data = {}
    total_debit = Decimal('0.00')
    total_credit = Decimal('0.00')
    flat_data = []  # For Excel export
    
    for account in accounts:
        # Calculate net balance
        # CRITICAL: Include Account.opening_balance in addition to journal entries
        # This ensures opening balances are reflected even if opening journal doesn't exist
        totals = JournalEntryLine.objects.filter(
            account=account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lte=as_of_date
        ).aggregate(
            total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
            total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        
        # Start with account's opening balance
        # Opening balance is stored as a positive value for debit-normal accounts
        # and negative for credit-normal accounts (or use account's debit_increases property)
        account_opening = account.opening_balance or Decimal('0.00')
        
        # Add journal movements to opening balance
        net_balance = account_opening + (totals['total_debit'] - totals['total_credit'])
        
        # Skip zero balance accounts unless requested
        if net_balance == 0 and not show_zero_balances:
            continue
        
        # Check account properties
        is_cash_or_bank = account.is_cash_account or 'cash' in account.name.lower() or 'bank' in account.name.lower()
        is_contra = getattr(account, 'is_contra_account', False) or 'accumulated' in account.name.lower()
        overdraft_allowed = getattr(account, 'overdraft_allowed', False) or 'overdraft' in account.name.lower()
        
        # Determine debit or credit column based on ACCOUNT NATURE
        # For debit-normal accounts (Assets, Expenses): show positive = Debit, negative = Credit
        # For credit-normal accounts (Liabilities, Equity, Income): show positive = Credit, negative = Debit
        
        if account.debit_increases:
            # Asset or Expense account - normally shows Debit balance
            if net_balance >= 0:
                debit_amount = net_balance
                credit_amount = Decimal('0.00')
            else:
                # Negative balance for debit-normal account
                # For Cash/Bank - this is ABNORMAL unless overdraft allowed
                if is_cash_or_bank and not overdraft_allowed:
                    # Show as DEBIT with warning flag (negative cash/overdraft)
                    # This prevents cash from appearing in Credit column
                    debit_amount = net_balance  # Will be negative
                    credit_amount = Decimal('0.00')
                else:
                    # Other assets with credit balance or overdraft accounts
                    debit_amount = Decimal('0.00')
                    credit_amount = abs(net_balance)
        else:
            # Liability, Equity, or Income account - normally shows Credit balance
            if net_balance <= 0:
                debit_amount = Decimal('0.00')
                credit_amount = abs(net_balance)
            else:
                # Positive balance for credit-normal account = abnormal
                debit_amount = net_balance
                credit_amount = Decimal('0.00')
        
        # Check for abnormal balance
        abnormal = False
        negative_cash_warning = False
        
        if is_contra:
            # Contra accounts have opposite normal balance
            if debit_amount > 0:
                abnormal = True
        elif account.debit_increases:
            # Assets/Expenses should have debit balance
            if credit_amount > 0:
                abnormal = True
            # Special check for negative cash (debit_amount < 0)
            if is_cash_or_bank and net_balance < 0:
                negative_cash_warning = True
                if not overdraft_allowed:
                    abnormal = True  # Negative cash without overdraft is abnormal
        else:
            # Liabilities/Equity/Income should have credit balance
            if debit_amount > 0:
                abnormal = True
        
        account_data = {
                'account': account,
            'code': account.code,
            'name': account.name,
            'account_type': account.account_type,
            'account_type_display': account.get_account_type_display(),
            'category': getattr(account, 'account_category', None) or 'other',
            'debit': debit_amount,
            'credit': credit_amount,
            'abnormal': abnormal,
            'is_contra': is_contra,
            'is_cash_or_bank': is_cash_or_bank,
            'negative_cash_warning': negative_cash_warning,
            'overdraft_allowed': overdraft_allowed,
            'net_balance': net_balance,  # Keep raw balance for reference
        }
        
        flat_data.append(account_data)
        total_debit += debit_amount
        total_credit += credit_amount
        
        # Group by account type and category
        acc_type = account.account_type
        acc_category = getattr(account, 'account_category', None)
        
        if acc_type not in grouped_data:
            grouped_data[acc_type] = {
                'name': GROUP_STRUCTURE.get(acc_type, {}).get('name', acc_type.title()),
                'subgroups': {},
                'total_debit': Decimal('0.00'),
                'total_credit': Decimal('0.00'),
            }
        
        # Find the appropriate subgroup
        subgroup_key = None
        if acc_type in GROUP_STRUCTURE:
            for sg_key, sg_data in GROUP_STRUCTURE[acc_type]['subgroups'].items():
                if acc_category in sg_data['categories']:
                    subgroup_key = sg_key
                    break
        
        if not subgroup_key:
            subgroup_key = 'other'
        
        if subgroup_key not in grouped_data[acc_type]['subgroups']:
            sg_name = GROUP_STRUCTURE.get(acc_type, {}).get('subgroups', {}).get(subgroup_key, {}).get('name', 'Other')
            grouped_data[acc_type]['subgroups'][subgroup_key] = {
                'name': sg_name,
                'accounts': [],
                'total_debit': Decimal('0.00'),
                'total_credit': Decimal('0.00'),
            }
        
        grouped_data[acc_type]['subgroups'][subgroup_key]['accounts'].append(account_data)
        grouped_data[acc_type]['subgroups'][subgroup_key]['total_debit'] += debit_amount
        grouped_data[acc_type]['subgroups'][subgroup_key]['total_credit'] += credit_amount
        grouped_data[acc_type]['total_debit'] += debit_amount
        grouped_data[acc_type]['total_credit'] += credit_amount
    
    # Sort groups in proper order
    group_order = ['asset', 'liability', 'equity', 'income', 'expense']
    sorted_groups = []
    for group_type in group_order:
        if group_type in grouped_data:
            sorted_groups.append({
                'type': group_type,
                **grouped_data[group_type]
            })
    
    # Validation: Total Debit MUST equal Total Credit
    is_balanced = total_debit == total_credit
    difference = total_debit - total_credit
    
    if export_format == 'excel':
        from .excel_exports import export_trial_balance
        from apps.settings_app.models import CompanySettings
        company = CompanySettings.get_settings()
        return export_trial_balance(flat_data, as_of_date_str, company.company_name if company else '')
    
    return render(request, 'finance/trial_balance.html', {
        'title': f'Trial Balance (As at {as_of_date_str})',
        'grouped_data': sorted_groups,
        'trial_data': flat_data,  # For backward compatibility
        'total_debit': total_debit,
        'total_credit': total_credit,
        'is_balanced': is_balanced,
        'difference': difference,
        'as_of_date': as_of_date_str,
        'show_zero_balances': show_zero_balances,
    })


@login_required
def trial_balance_with_movements(request):
    """
    Trial Balance with Movements Report.
    
    Shows Opening Balance, Period Movement, and Closing Balance.
    This is a separate report from the standard Trial Balance.
    
    Opening Balance = All posted journals BEFORE start_date
    Period Movement = All posted journals BETWEEN start_date and end_date
    Closing Balance = Opening + Period Movement
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Get date range (default: current fiscal year)
    today = date.today()
    default_start = date(today.year, 1, 1).isoformat()
    default_end = today.isoformat()
    
    start_date_str = request.GET.get('start_date', default_start)
    end_date_str = request.GET.get('end_date', default_end)
    export_format = request.GET.get('format', '')
    
    try:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
    except ValueError:
        start_date = date(today.year, 1, 1)
        end_date = today
    
    accounts = Account.objects.filter(is_active=True).order_by('account_type', 'code')
    
    trial_data = []
    
    # Totals
    total_opening_debit = Decimal('0.00')
    total_opening_credit = Decimal('0.00')
    total_period_debit = Decimal('0.00')
    total_period_credit = Decimal('0.00')
    total_closing_debit = Decimal('0.00')
    total_closing_credit = Decimal('0.00')
    
    for account in accounts:
        # Account's static opening balance (from Account model)
        account_opening = account.opening_balance or Decimal('0.00')
        
        # Opening Balance: Account opening + Sum of all posted journal lines BEFORE start_date
        opening_lines = JournalEntryLine.objects.filter(
            account=account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lt=start_date
        ).aggregate(
            debit=Coalesce(Sum('debit'), Decimal('0.00')),
            credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        opening_debit = opening_lines['debit']
        opening_credit = opening_lines['credit']
        # CRITICAL: Include account opening balance in opening calculation
        opening_balance = account_opening + (opening_debit - opening_credit)
        
        # Period Movement: Sum of all posted journal lines BETWEEN start_date and end_date
        period_lines = JournalEntryLine.objects.filter(
            account=account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date
        ).aggregate(
            debit=Coalesce(Sum('debit'), Decimal('0.00')),
            credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        period_debit = period_lines['debit']
        period_credit = period_lines['credit']
        
        # Closing Balance = Opening + Period Movement
        closing_balance = opening_balance + (period_debit - period_credit)
        
        # Convert balances to debit/credit columns based on account nature
        # Opening columns
        if opening_balance > 0:
            open_dr = opening_balance
            open_cr = Decimal('0.00')
        elif opening_balance < 0:
            open_dr = Decimal('0.00')
            open_cr = abs(opening_balance)
        else:
            open_dr = Decimal('0.00')
            open_cr = Decimal('0.00')
        
        # Closing columns
        if closing_balance > 0:
            close_dr = closing_balance
            close_cr = Decimal('0.00')
        elif closing_balance < 0:
            close_dr = Decimal('0.00')
            close_cr = abs(closing_balance)
        else:
            close_dr = Decimal('0.00')
            close_cr = Decimal('0.00')
        
        # Only include accounts with activity
        has_activity = (open_dr != 0 or open_cr != 0 or 
                       period_debit != 0 or period_credit != 0 or
                       close_dr != 0 or close_cr != 0)
        
        if has_activity:
            # Check for abnormal balance
            abnormal = False
            is_contra_asset = 'accumulated' in account.name.lower() or 'contra' in account.name.lower()
            
            if is_contra_asset:
                if close_dr > 0:
                    abnormal = True
            elif account.debit_increases and close_cr > 0:
                abnormal = True
            elif not account.debit_increases and close_dr > 0:
                abnormal = True
            
            trial_data.append({
                'account': account,
                'code': account.code,
                'name': account.name,
                'account_type': account.get_account_type_display(),
                'opening_debit': open_dr,
                'opening_credit': open_cr,
                'period_debit': period_debit,
                'period_credit': period_credit,
                'closing_debit': close_dr,
                'closing_credit': close_cr,
                'abnormal': abnormal,
            })
            
            total_opening_debit += open_dr
            total_opening_credit += open_cr
            total_period_debit += period_debit
            total_period_credit += period_credit
            total_closing_debit += close_dr
            total_closing_credit += close_cr
    
    # Validation checks
    opening_balanced = total_opening_debit == total_opening_credit
    closing_balanced = total_closing_debit == total_closing_credit
    is_balanced = opening_balanced and closing_balanced
    
    # Excel Export
    if export_format == 'excel':
        from .excel_exports import export_trial_balance_with_movements
        from apps.settings_app.models import CompanySettings
        company = CompanySettings.get_settings()
        return export_trial_balance_with_movements(trial_data, start_date_str, end_date_str, {
            'total_opening_debit': total_opening_debit,
            'total_opening_credit': total_opening_credit,
            'total_period_debit': total_period_debit,
            'total_period_credit': total_period_credit,
            'total_closing_debit': total_closing_debit,
            'total_closing_credit': total_closing_credit,
        }, company.company_name if company else '')
    
    return render(request, 'finance/trial_balance_with_movements.html', {
        'title': 'Trial Balance with Movements',
        'trial_data': trial_data,
        'start_date': start_date_str,
        'end_date': end_date_str,
        'total_opening_debit': total_opening_debit,
        'total_opening_credit': total_opening_credit,
        'total_period_debit': total_period_debit,
        'total_period_credit': total_period_credit,
        'total_closing_debit': total_closing_debit,
        'total_closing_credit': total_closing_credit,
        'opening_balanced': opening_balanced,
        'closing_balanced': closing_balanced,
        'is_balanced': is_balanced,
    })


def _pl_aggregate_direct_balances(account_ids, start_date, end_date, income_side):
    """Per-account P&L activity for the period. income_side: True => credit−debit, False => debit−credit."""
    if not account_ids:
        return {}
    rows = (
        JournalEntryLine.objects.filter(
            account_id__in=account_ids,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        )
        .values('account_id')
        .annotate(total_debit=Sum('debit'), total_credit=Sum('credit'))
    )
    out = {}
    for row in rows:
        d = row['total_debit'] or Decimal('0.00')
        c = row['total_credit'] or Decimal('0.00')
        out[row['account_id']] = (c - d) if income_side else (d - c)
    return out


def _pl_hierarchical_rows(accounts_list, direct_map):
    """
    Parent rows show rollup (own + all descendants). Leaf rows show direct activity only.
    Depth is 0 for roots. Visual indent uses depth in template.
    """
    by_id = {a.id: a for a in accounts_list}
    children = defaultdict(list)
    for a in accounts_list:
        pid = a.parent_id
        if pid and pid in by_id:
            children[pid].append(a)

    def subtree_total(aid):
        total = direct_map.get(aid, Decimal('0.00'))
        for ch in children.get(aid, []):
            total += subtree_total(ch.id)
        return total

    roots = [a for a in accounts_list if a.parent_id is None or a.parent_id not in by_id]
    roots.sort(key=lambda x: (x.code or '', x.id))

    rows = []

    def walk(acc, depth):
        chs = sorted(children.get(acc.id, []), key=lambda x: (x.code or '', x.id))
        if not chs:
            dv = direct_map.get(acc.id, Decimal('0.00'))
            if dv != 0:
                rows.append(
                    {'account': acc, 'amount': dv, 'depth': depth, 'is_rollup': False}
                )
            return
        st = subtree_total(acc.id)
        if st != 0:
            rows.append(
                {'account': acc, 'amount': st, 'depth': depth, 'is_rollup': True}
            )
        for ch in chs:
            walk(ch, depth + 1)

    for r in roots:
        walk(r, 0)
    return rows


@login_required
def profit_loss(request):
    """
    Profit & Loss Statement (Income Statement).
    SINGLE SOURCE OF TRUTH: Reads only from JournalEntryLine for Income and Expense accounts.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Get date range
    end_date = request.GET.get('end_date', date.today().isoformat())
    start_date = request.GET.get('start_date', date(date.today().year, 1, 1).isoformat())

    # Income — aggregate once, then hierarchical display (parent = rollup of self + descendants)
    income_accounts = list(
        Account.objects.filter(
            is_active=True,
            account_type=AccountType.INCOME,
        ).select_related('parent').order_by('code')
    )
    income_direct = _pl_aggregate_direct_balances(
        [a.id for a in income_accounts], start_date, end_date, income_side=True
    )
    total_income = sum((income_direct.get(a.id, Decimal('0.00')) for a in income_accounts), Decimal('0.00'))
    income_data = _pl_hierarchical_rows(income_accounts, income_direct)

    # Expense — same pattern
    expense_accounts = list(
        Account.objects.filter(
            is_active=True,
            account_type=AccountType.EXPENSE,
        ).select_related('parent').order_by('code')
    )
    expense_direct = _pl_aggregate_direct_balances(
        [a.id for a in expense_accounts], start_date, end_date, income_side=False
    )
    total_expenses = sum(
        (expense_direct.get(a.id, Decimal('0.00')) for a in expense_accounts),
        Decimal('0.00'),
    )
    expense_data = _pl_hierarchical_rows(expense_accounts, expense_direct)

    # Calculate profit
    net_profit_before_tax = total_income - total_expenses

    # Corporate tax calculation (9% on profit > AED 375,000)
    tax_threshold = Decimal('375000.00')
    tax_rate = Decimal('0.09')

    if net_profit_before_tax > tax_threshold:
        corporate_tax = (net_profit_before_tax - tax_threshold) * tax_rate
    else:
        corporate_tax = Decimal('0.00')

    net_profit_after_tax = net_profit_before_tax - corporate_tax

    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_profit_loss
        from apps.settings_app.models import CompanySettings

        cs = CompanySettings.get_settings()
        company_name = getattr(cs, 'company_name', '') or ''
        revenue_export = [
            {
                'code': d['account'].code,
                'name': d['account'].name,
                'balance': d['amount'],
                'depth': d['depth'],
                'is_rollup': d['is_rollup'],
            }
            for d in income_data
        ]
        expense_export = [
            {
                'code': d['account'].code,
                'name': d['account'].name,
                'balance': d['amount'],
                'depth': d['depth'],
                'is_rollup': d['is_rollup'],
            }
            for d in expense_data
        ]
        return export_profit_loss(
            revenue_export,
            expense_export,
            start_date,
            end_date,
            company_name=company_name,
            total_revenue=total_income,
            total_expense_amount=total_expenses,
        )

    return render(request, 'finance/profit_loss.html', {
        'title': 'Profit & Loss Statement',
        'income_data': income_data,
        'expense_data': expense_data,
        'total_income': total_income,
        'total_expenses': total_expenses,
        'net_profit_before_tax': net_profit_before_tax,
        'corporate_tax': corporate_tax,
        'net_profit_after_tax': net_profit_after_tax,
        'start_date': start_date,
        'end_date': end_date,
    })


@login_required
def balance_sheet(request):
    """
    Balance Sheet - Assets = Liabilities + Equity.
    SINGLE SOURCE OF TRUTH: Reads only from JournalEntryLine for all account types.
    
    IFRS/GAAP Compliant:
    - Period-wise filtering (from-to dates)
    - Accumulated depreciation respects reporting period
    - Contra-assets properly reduce related asset values
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Period-wise filtering
    start_date = request.GET.get('start_date', date(date.today().year, 1, 1).isoformat())
    end_date = request.GET.get('end_date', date.today().isoformat())
    
    def get_account_balance(account, up_to_date):
        """
        Calculate account balance from journal lines up to a specific date.
        Respects reporting period for accumulated depreciation.
        """
        lines = JournalEntryLine.objects.filter(
            account=account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lte=up_to_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )
        debit = lines['total_debit'] or Decimal('0.00')
        credit = lines['total_credit'] or Decimal('0.00')
        
        # Account type determines balance calculation
        if account.debit_increases and not account.is_contra_account:
            # Normal Assets and Expenses: Debit - Credit
            return account.opening_balance + (debit - credit)
        elif account.is_contra_account:
            # Contra accounts (like Accumulated Depreciation): Credit - Debit (shows as negative/reducing value)
            return account.opening_balance + (credit - debit)
        else:
            # Liabilities, Equity, Income: Credit - Debit
            return account.opening_balance + (credit - debit)
    
    # Get all asset accounts
    asset_accounts = Account.objects.filter(
        is_active=True, 
        account_type=AccountType.ASSET
    ).order_by('code')
    
    # Group assets: Fixed assets with their accumulated depreciation
    # Fixed asset categories that have depreciation
    fixed_asset_categories = ['fixed_furniture', 'fixed_it', 'fixed_vehicles', 'fixed_other']
    
    # Collect fixed assets and accumulated depreciation separately
    fixed_assets_data = {}  # {category: {'assets': [], 'depreciation': [], 'total_cost': 0, 'total_dep': 0, 'net_value': 0}}
    current_assets_data = []
    other_assets_data = []
    
    total_assets = Decimal('0.00')
    total_fixed_assets_cost = Decimal('0.00')
    total_accumulated_depreciation = Decimal('0.00')
    total_net_fixed_assets = Decimal('0.00')
    total_current_assets = Decimal('0.00')
    
    for acc in asset_accounts:
        balance = get_account_balance(acc, end_date)
        if balance == 0:
            continue
            
        # Check if it's accumulated depreciation
        if acc.is_contra_account or acc.account_category == 'accum_depreciation' or 'accumulated depreciation' in acc.name.lower():
            # Find related fixed asset category
            asset_name_lower = acc.name.lower()
            related_category = 'fixed_other'  # default
            
            if 'furniture' in asset_name_lower:
                related_category = 'fixed_furniture'
            elif 'it' in asset_name_lower or 'computer' in asset_name_lower or 'equipment' in asset_name_lower:
                related_category = 'fixed_it'
            elif 'vehicle' in asset_name_lower:
                related_category = 'fixed_vehicles'
            
            if related_category not in fixed_assets_data:
                fixed_assets_data[related_category] = {
                    'category_name': dict(AccountCategory.choices).get(related_category, 'Fixed Assets'),
                    'assets': [],
                    'depreciation': [],
                    'total_cost': Decimal('0.00'),
                    'total_dep': Decimal('0.00'),
                    'net_value': Decimal('0.00')
                }
            
            # Store as positive value for display, but it reduces assets
            fixed_assets_data[related_category]['depreciation'].append({
                'account': acc,
                'amount': abs(balance)
            })
            fixed_assets_data[related_category]['total_dep'] += abs(balance)
            total_accumulated_depreciation += abs(balance)
            
        # Check if it's a fixed asset
        elif acc.account_category in fixed_asset_categories:
            if acc.account_category not in fixed_assets_data:
                fixed_assets_data[acc.account_category] = {
                    'category_name': dict(AccountCategory.choices).get(acc.account_category, 'Fixed Assets'),
                    'assets': [],
                    'depreciation': [],
                    'total_cost': Decimal('0.00'),
                    'total_dep': Decimal('0.00'),
                    'net_value': Decimal('0.00')
                }
            
            fixed_assets_data[acc.account_category]['assets'].append({
                'account': acc,
                'amount': balance
            })
            fixed_assets_data[acc.account_category]['total_cost'] += balance
            total_fixed_assets_cost += balance
            
        # Current assets (Cash, Bank, Receivables, etc.)
        # CRITICAL: Check BOTH account_category AND is_cash_account flag
        # This ensures consistency with Cash Flow Statement
        elif (
            acc.account_category in ['cash_bank', 'trade_receivables', 'tax_receivables', 'inventory', 'prepaid', 'other_current_assets'] or
            acc.is_cash_account or  # Include ALL accounts flagged as cash
            (acc.account_category is None and ('cash' in acc.name.lower() or 'bank' in acc.name.lower()) and 
             'receivable' not in acc.name.lower() and 'pdc' not in acc.name.lower())  # Fallback for uncategorized
        ):
            current_assets_data.append({'account': acc, 'amount': balance})
            total_current_assets += balance
        else:
            # Other assets
            other_assets_data.append({'account': acc, 'amount': balance})
            total_assets += balance
    
    # Calculate net book values for fixed assets
    for category in fixed_assets_data:
        fixed_assets_data[category]['net_value'] = fixed_assets_data[category]['total_cost'] - fixed_assets_data[category]['total_dep']
    
    total_net_fixed_assets = total_fixed_assets_cost - total_accumulated_depreciation
    total_assets = total_current_assets + total_net_fixed_assets + sum(item['amount'] for item in other_assets_data)
    
    # Prepare flat asset_data for backward compatibility with Excel export
    asset_data = []
    for item in current_assets_data:
        asset_data.append(item)
    for category, data in sorted(fixed_assets_data.items()):
        for item in data['assets']:
            asset_data.append(item)
        for dep in data['depreciation']:
            asset_data.append({'account': dep['account'], 'amount': -dep['amount']})  # Show as negative
    for item in other_assets_data:
        asset_data.append(item)
    
    # Liabilities
    liability_accounts = Account.objects.filter(
        is_active=True, 
        account_type=AccountType.LIABILITY
    ).order_by('code')
    
    liability_data = []
    total_liabilities = Decimal('0.00')
    for acc in liability_accounts:
        balance = get_account_balance(acc, end_date)
        if balance != 0:
            liability_data.append({'account': acc, 'amount': balance})
            total_liabilities += balance
    
    # Equity
    equity_accounts = Account.objects.filter(
        is_active=True, 
        account_type=AccountType.EQUITY
    ).order_by('code')
    
    equity_data = []
    total_equity = Decimal('0.00')
    for acc in equity_accounts:
        balance = get_account_balance(acc, end_date)
        if balance != 0:
            equity_data.append({'account': acc, 'amount': balance})
            total_equity += balance
    
    # Calculate retained earnings (current year P&L from journal lines)
    income_accounts = Account.objects.filter(
        is_active=True, account_type=AccountType.INCOME
    )
    expense_accounts = Account.objects.filter(
        is_active=True, account_type=AccountType.EXPENSE
    )
    
    income_lines = JournalEntryLine.objects.filter(
        account__in=income_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__lte=end_date,
    ).aggregate(
        total_debit=Sum('debit'),
        total_credit=Sum('credit')
    )
    income_total = (income_lines['total_credit'] or Decimal('0.00')) - (income_lines['total_debit'] or Decimal('0.00'))
    
    expense_lines = JournalEntryLine.objects.filter(
        account__in=expense_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__lte=end_date,
    ).aggregate(
        total_debit=Sum('debit'),
        total_credit=Sum('credit')
    )
    expense_total = (expense_lines['total_debit'] or Decimal('0.00')) - (expense_lines['total_credit'] or Decimal('0.00'))
    
    current_year_profit = income_total - expense_total
    total_equity += current_year_profit
    
    # Balance check
    total_liabilities_equity = total_liabilities + total_equity
    is_balanced = abs(total_assets - total_liabilities_equity) < Decimal('0.01')  # Allow small rounding difference
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_balance_sheet
        assets_export = [{'code': d['account'].code, 'name': d['account'].name, 'balance': d['amount']} for d in asset_data]
        liabilities_export = [{'code': d['account'].code, 'name': d['account'].name, 'balance': d['amount']} for d in liability_data]
        equity_export = [{'code': d['account'].code, 'name': d['account'].name, 'balance': d['amount']} for d in equity_data]
        if current_year_profit != 0:
            equity_export.append({'code': '', 'name': 'Current Year Profit/Loss', 'balance': current_year_profit})
        return export_balance_sheet(assets_export, liabilities_export, equity_export, end_date, start_date)
    
    return render(request, 'finance/balance_sheet.html', {
        'title': 'Balance Sheet',
        'asset_data': asset_data,
        'liability_data': liability_data,
        'equity_data': equity_data,
        'total_assets': total_assets,
        'total_liabilities': total_liabilities,
        'total_equity': total_equity,
        'current_year_profit': current_year_profit,
        'total_liabilities_equity': total_liabilities_equity,
        'is_balanced': is_balanced,
        'start_date': start_date,
        'end_date': end_date,
        # New structured data for proper presentation
        'current_assets_data': current_assets_data,
        'total_current_assets': total_current_assets,
        'fixed_assets_data': fixed_assets_data,
        'total_fixed_assets_cost': total_fixed_assets_cost,
        'total_accumulated_depreciation': total_accumulated_depreciation,
        'total_net_fixed_assets': total_net_fixed_assets,
        'other_assets_data': other_assets_data,
    })


def _parse_ledger_date(val, default):
    """
    Parse date for GL report. Uses entry_date (journal_entry.date), NOT created_at.
    Handles: YYYY-MM-DD, DD/MM/YYYY, MM/DD/YYYY, DD-MM-YYYY.
    """
    if val is None or str(val).strip() == '':
        return default
    if isinstance(val, date):
        return val if not isinstance(val, datetime) else val.date()
    s = str(val).strip()
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return default


@login_required
def general_ledger(request):
    """
    General Ledger - All transactions for an account.

    REPORT LOGIC:
    - Uses journal_entry.date (entry date), NOT created_at
    - Includes only status='posted', excludes reversed originals
    - Date range: full range (gte/lte), NOT ExtractMonth
    - Opening = account.opening_balance + sum of posted lines before start_date
    - Period lines = posted lines in [start_date, end_date]
    - include_history=1 removes start_date filter so ALL transactions up to
      end_date are visible (opening balance row still shows the account base)
    """
    from django.http import JsonResponse

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    account_id = request.GET.get('account')
    today = date.today()
    default_start = date(today.year, 1, 1)

    raw_start = request.GET.get('start_date', default_start.isoformat())
    raw_end = request.GET.get('end_date', today.isoformat())

    start_date = _parse_ledger_date(raw_start, default_start)
    end_date = _parse_ledger_date(raw_end, today)

    if start_date > end_date:
        start_date, end_date = end_date, start_date

    include_history = request.GET.get('include_history') == '1'

    export_format = request.GET.get('format', '')

    accounts = Account.objects.filter(is_active=True).order_by('code')
    selected_account = None
    transactions = []
    running_balance = Decimal('0.00')
    period_debit = Decimal('0.00')
    period_credit = Decimal('0.00')

    if account_id:
        selected_account = get_object_or_404(Account, pk=account_id)

        base_opening = selected_account.opening_balance or Decimal('0.00')

        base_filter = dict(
            account=selected_account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__reversed_by__isnull=True,
        )

        if include_history:
            # Show all transactions from the beginning up to end_date.
            # Opening balance = just the account's static opening (no pre-period sum).
            running_balance = base_opening
            opening_balance = running_balance

            lines = JournalEntryLine.objects.filter(
                **base_filter,
                journal_entry__date__lte=end_date,
            ).select_related('journal_entry').order_by('journal_entry__date', 'id')
        else:
            # Standard mode: opening = base + pre-period, then period lines
            pre_period = JournalEntryLine.objects.filter(
                **base_filter,
                journal_entry__date__lt=start_date,
            ).aggregate(
                total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
                total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
            )

            if selected_account.debit_increases:
                running_balance = base_opening + (pre_period['total_debit'] - pre_period['total_credit'])
            else:
                running_balance = base_opening + (pre_period['total_credit'] - pre_period['total_debit'])

            opening_balance = running_balance

            lines = JournalEntryLine.objects.filter(
                **base_filter,
                journal_entry__date__gte=start_date,
                journal_entry__date__lte=end_date,
            ).select_related('journal_entry').order_by('journal_entry__date', 'id')

        for line in lines:
            if selected_account.debit_increases:
                running_balance += line.debit - line.credit
            else:
                running_balance += line.credit - line.debit

            period_debit += line.debit
            period_credit += line.credit

            transactions.append({
                'date': line.journal_entry.date,
                'journal_pk': line.journal_entry.pk,
                'journal_id': line.journal_entry.pk,
                'entry_number': line.journal_entry.entry_number,
                'reference': line.journal_entry.reference,
                'source_module': line.journal_entry.source_module,
                'description': line.description or line.journal_entry.description,
                'debit': line.debit,
                'credit': line.credit,
                'balance': running_balance,
            })

    # JSON Export
    if export_format == 'json' and selected_account:
        return JsonResponse({
            'account': {
                'code': selected_account.code,
                'name': selected_account.name,
            },
            'start_date': start_date.isoformat(),
            'end_date': end_date.isoformat(),
            'include_history': include_history,
            'entries': [
                {
                    'date': str(t['date']),
                    'journal_id': t['journal_pk'],
                    'entry_number': t['entry_number'],
                    'source_module': t.get('source_module', 'Manual'),
                    'description': t['description'],
                    'debit': str(t['debit']) if t['debit'] else None,
                    'credit': str(t['credit']) if t['credit'] else None,
                    'balance': str(t['balance']),
                }
                for t in transactions
            ]
        })

    # Excel Export
    if export_format == 'excel' and selected_account:
        from .excel_exports import export_general_ledger
        return export_general_ledger(
            transactions, selected_account.name,
            start_date, end_date,
            opening_balance=opening_balance if 'opening_balance' in locals() else Decimal('0.00'),
            period_debit=period_debit,
            period_credit=period_credit,
            closing_balance=running_balance,
        )

    context_opening_balance = opening_balance if account_id and 'opening_balance' in locals() else Decimal('0.00')

    return render(request, 'finance/general_ledger.html', {
        'title': 'General Ledger',
        'accounts': accounts,
        'selected_account': selected_account,
        'transactions': transactions,
        'opening_balance': context_opening_balance,
        'closing_balance': running_balance,
        'period_debit': period_debit,
        'period_credit': period_credit,
        'start_date': start_date.isoformat() if isinstance(start_date, date) else start_date,
        'end_date': end_date.isoformat() if isinstance(end_date, date) else end_date,
        'include_history': include_history,
    })


@login_required
def vat_report(request):
    """
    UAE VAT Return Report (FTA format).
    
    DATA SOURCE LOGIC (UAE FTA Compliant):
    1. If a VAT Return exists for the period AND status is 'filed' or 'locked':
       → Use values from the VATReturn record (SOURCE OF TRUTH)
       → This ensures consistency with VAT Return History
    2. If no submitted VAT Return exists:
       → Calculate from transactions (draft/preview mode)
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Get date range
    start_date_str = request.GET.get('start_date', date(date.today().year, (date.today().month - 1) // 3 * 3 + 1, 1).isoformat())
    end_date_str = request.GET.get('end_date', date.today().isoformat())
    
    try:
        start_date = date.fromisoformat(start_date_str)
        end_date = date.fromisoformat(end_date_str)
    except ValueError:
        start_date = date(date.today().year, 1, 1)
        end_date = date.today()
    
    # Get all VAT returns for history display
    vat_returns = VATReturn.objects.filter(is_active=True).order_by('-period_start')
    
    # ========================================
    # CHECK FOR SUBMITTED VAT RETURN FOR THIS PERIOD
    # ========================================
    # Look for VAT Return that covers or overlaps the selected period
    submitted_vat_return = VATReturn.objects.filter(
        is_active=True,
        status__in=['filed', 'locked'],  # FTA: successfully submitted
        period_start__lte=end_date,
        period_end__gte=start_date,
    ).first()
    
    # Flag to indicate if we're showing submitted data or calculated data
    is_submitted_data = submitted_vat_return is not None
    is_period_locked = is_submitted_data and submitted_vat_return.status in ['filed', 'locked']
    
    if is_submitted_data:
        # ========================================
        # USE SUBMITTED VAT RETURN AS SOURCE OF TRUTH
        # ========================================
        # Box 1: Standard Rated Supplies
        standard_rated_supplies = submitted_vat_return.standard_rated_supplies
        standard_rated_vat = submitted_vat_return.standard_rated_vat
        
        # Box 2: Zero Rated Supplies
        zero_rated_supplies = submitted_vat_return.zero_rated_supplies
        
        # Box 3: Exempt Supplies
        exempt_supplies = submitted_vat_return.exempt_supplies

        out_of_scope_supplies = Decimal('0.00')

        # Box 9: Standard Rated Expenses
        standard_rated_expenses = submitted_vat_return.standard_rated_expenses
        
        # Box 10: Input VAT (Recoverable)
        current_input_vat = submitted_vat_return.input_vat
        
        # Totals
        current_sales = submitted_vat_return.total_sales
        current_output_vat = submitted_vat_return.output_vat
        current_purchases = submitted_vat_return.total_purchases
        
        # Net VAT (payable/refundable)
        current_net_vat = submitted_vat_return.net_vat
        
        # Adjustments
        adjustments = submitted_vat_return.adjustments
        adjustment_reason = submitted_vat_return.adjustment_reason
        debit_note_audit = []
        credit_note_audit = []
        
    else:
        # ========================================
        # CALCULATE FROM TRANSACTIONS (DRAFT/PREVIEW MODE)
        # ========================================
        
        # Get ALL VAT Payable accounts (Output VAT) - not just first!
        # CRITICAL: Look for accounts with 'vat' and 'output' or 'payable' in name
        vat_payable_accounts = Account.objects.filter(
            account_type=AccountType.LIABILITY, 
            is_active=True,
            name__icontains='vat'
        ).filter(
            Q(name__icontains='output') | Q(name__icontains='payable')
        ).exclude(
            # Exclude settlement accounts (used for VAT return posting)
            name__icontains='settlement'
        )
        
        # Fallback: Look by code pattern (21xx, 22xx for VAT Payable)
        if not vat_payable_accounts.exists():
            vat_payable_accounts = Account.objects.filter(
                Q(code__startswith='21') | Q(code__startswith='22') | Q(code__startswith='2000'), 
                account_type=AccountType.LIABILITY, 
                is_active=True,
                name__icontains='vat'
            )
        
        # Get ALL VAT Recoverable accounts (Input VAT) - not just first!
        # CRITICAL: Look for accounts with 'vat' and 'input' or 'recoverable' in name
        vat_recoverable_accounts = Account.objects.filter(
            account_type=AccountType.ASSET, 
            is_active=True,
            name__icontains='vat'
        ).filter(
            Q(name__icontains='input') | Q(name__icontains='recoverable')
        )
        
        # Fallback: Look by code pattern (12xx, 13xx for Input VAT)
        if not vat_recoverable_accounts.exists():
            vat_recoverable_accounts = Account.objects.filter(
                Q(code__startswith='12') | Q(code__startswith='13') | Q(code__startswith='1000'), 
                account_type=AccountType.ASSET, 
                is_active=True,
                name__icontains='vat'
            )
    
        # Get Sales accounts (Income - typically 4xxx)
        sales_accounts = Account.objects.filter(
            account_type=AccountType.INCOME, is_active=True
        )
    
        # Get Expense accounts (Expense - typically 5xxx)
        expense_accounts = Account.objects.filter(
            account_type=AccountType.EXPENSE, is_active=True
        )
    
        # Calculate Output VAT from ALL VAT Payable accounts
        # Output VAT = Credit entries to VAT Payable (when sales are made)
        output_vat_lines = JournalEntryLine.objects.filter(
            account__in=vat_payable_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).exclude(
            # Exclude VAT Return settlement entries (already counted in submitted returns)
            journal_entry__source_module='vat'
        ).exclude(
            journal_entry__source_module='vat_return'
        ) if vat_payable_accounts.exists() else JournalEntryLine.objects.none()
    
        current_output_vat = output_vat_lines.aggregate(
            total=Sum('credit')
        )['total'] or Decimal('0.00')
        output_vat_debits = output_vat_lines.aggregate(
            total=Sum('debit')
        )['total'] or Decimal('0.00')
        current_output_vat = current_output_vat - output_vat_debits
    
        # Calculate Input VAT from ALL VAT Recoverable accounts
        # Input VAT = Debit entries to VAT Recoverable (when purchases are made)
        input_vat_lines = JournalEntryLine.objects.filter(
            account__in=vat_recoverable_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).exclude(
            journal_entry__source_module='vat'
        ).exclude(
            journal_entry__source_module='vat_return'
        ) if vat_recoverable_accounts.exists() else JournalEntryLine.objects.none()
    
        current_input_vat = input_vat_lines.aggregate(
            total=Sum('debit')
        )['total'] or Decimal('0.00')
        input_vat_credits = input_vat_lines.aggregate(
            total=Sum('credit')
        )['total'] or Decimal('0.00')
        current_input_vat = current_input_vat - input_vat_credits
    
        # Calculate Sales from Income account journal lines (Credits = Sales)
        sales_lines = JournalEntryLine.objects.filter(
            account__in=sales_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        )
    
        current_sales = sales_lines.aggregate(
            total=Sum('credit')
        )['total'] or Decimal('0.00')
    
        # Calculate Purchases from Expense account journal lines (Debits = Expenses)
        expense_lines = JournalEntryLine.objects.filter(
            account__in=expense_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        )
    
        current_purchases = expense_lines.aggregate(
            total=Sum('debit')
        )['total'] or Decimal('0.00')
    
        # FTA-compliant sales breakdown by tax_code.tax_type.
        # GL totals (output/input VAT) are already correct above.
        # Box breakdown MUST come from invoice/bill line items — not GL —
        # because zero-rated and exempt both have VAT=0 but are legally distinct.
        from apps.sales.models import InvoiceItem
        from apps.purchase.models import VendorBillItem

        period_invoice_items = InvoiceItem.objects.filter(
            invoice__status__in=['posted', 'sent', 'paid', 'partial'],
            invoice__invoice_date__gte=start_date,
            invoice__invoice_date__lte=end_date,
        ).select_related('tax_code')

        standard_rated_supplies = period_invoice_items.filter(
            tax_code__tax_type='standard',
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        standard_rated_vat = period_invoice_items.filter(
            tax_code__tax_type='standard',
        ).aggregate(total=Coalesce(Sum('vat_amount'), Decimal('0.00')))['total']

        from apps.sales.credit_note_vat import credit_note_period_adjustments
        cn_supplies_reduction, cn_vat_reduction, credit_note_audit = credit_note_period_adjustments(
            start_date, end_date
        )
        standard_rated_supplies = max(standard_rated_supplies - cn_supplies_reduction, Decimal('0.00'))
        standard_rated_vat = max(standard_rated_vat - cn_vat_reduction, Decimal('0.00'))

        zero_rated_supplies = period_invoice_items.filter(
            tax_code__tax_type='zero',
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        exempt_supplies = period_invoice_items.filter(
            tax_code__tax_type='exempt',
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        out_of_scope_supplies = period_invoice_items.filter(
            tax_code__tax_type='out_of_scope',
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        # Items with no tax_code assigned (treat as out of scope)
        out_of_scope_supplies += period_invoice_items.filter(
            tax_code__isnull=True,
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        # Purchases breakdown (standard rated expenses for Box 9)
        period_bill_items = VendorBillItem.objects.filter(
            bill__status__in=['posted', 'paid', 'partial'],
            bill__bill_date__gte=start_date,
            bill__bill_date__lte=end_date,
        ).select_related('tax_code')

        standard_rated_expenses = period_bill_items.filter(
            tax_code__tax_type='standard',
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        from apps.purchase.debit_note_vat import debit_note_period_adjustments
        dn_expense_reduction, dn_vat_reduction, debit_note_audit = debit_note_period_adjustments(
            start_date, end_date
        )
        standard_rated_expenses = max(standard_rated_expenses - dn_expense_reduction, Decimal('0.00'))

        # Net VAT (GL input VAT already nets debit note VAT reversals)
        current_net_vat = current_output_vat - current_input_vat

        adjustments = Decimal('0.00')
        adjustment_reason = ''
    
    # ========================================
    # EXCEL EXPORT
    # ========================================
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_vat_report
        vat_data = {
            'standard_sales': standard_rated_supplies,
            'output_vat': current_output_vat,
            'zero_rated_sales': zero_rated_supplies,
            'exempt_sales': exempt_supplies,
            'out_of_scope_sales': out_of_scope_supplies,
            'standard_purchases': standard_rated_expenses,
            'input_vat': current_input_vat,
            'net_vat': current_net_vat,
            'adjustments': adjustments if is_submitted_data else Decimal('0.00'),
            'is_submitted': is_submitted_data,
            'vat_return_number': submitted_vat_return.return_number if is_submitted_data else None,
            'vat_return_status': submitted_vat_return.status if is_submitted_data else 'draft',
        }
        return export_vat_report(vat_data, start_date_str, end_date_str)
    
    return render(request, 'finance/vat_report.html', {
        'title': 'VAT Report (FTA)',
        'vat_returns': vat_returns,
        
        # Data source indicator
        'is_submitted_data': is_submitted_data,
        'is_period_locked': is_period_locked,
        'submitted_vat_return': submitted_vat_return,
        
        # Box 1: Standard Rated Supplies (5%)
        'standard_rated_supplies': standard_rated_supplies,
        'standard_rated_vat': standard_rated_vat,
        
        # Box 2: Zero Rated Supplies (0%)
        'zero_rated_supplies': zero_rated_supplies,
        
        # Box 3: Exempt Supplies
        'exempt_supplies': exempt_supplies,
        
        # Out of Scope supplies (not reported to FTA, but tracked)
        'out_of_scope': out_of_scope_supplies if not is_submitted_data else Decimal('0.00'),
        
        # Box 9: Standard Rated Expenses
        'standard_rated_expenses': standard_rated_expenses,
        
        # Box 10: Input VAT (Recoverable)
        'input_vat': current_input_vat,
        
        # Totals
        'total_sales': current_sales,
        'total_output_vat': current_output_vat,
        'total_purchases': current_purchases,
        'total_input_vat': current_input_vat,
        
        # Net VAT (Box 11)
        'net_vat': current_net_vat,
        'is_refund': current_net_vat < 0,
        
        # Adjustments
        'adjustments': adjustments if is_submitted_data else Decimal('0.00'),
        'adjustment_reason': adjustment_reason if is_submitted_data else '',
        
        # Date range
        'start_date': start_date_str,
        'end_date': end_date_str,
        'debit_note_audit': debit_note_audit,
        'credit_note_audit': credit_note_audit,
    })


@login_required
def corporate_tax_report(request):
    """
    UAE Corporate Tax Computation Report.
    SINGLE SOURCE OF TRUTH: Reads only from JournalEntryLine for P&L accounts.
    
    UAE Corporate Tax Law (Federal Decree-Law No. 47 of 2022):
    - Tax Rate: 9% on profit exceeding AED 375,000
    - Accounting Profit → Adjustments → Taxable Income → Tax
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Get fiscal year
    fiscal_year_id = request.GET.get('fiscal_year')
    fiscal_years = FiscalYear.objects.filter(is_active=True).order_by('-start_date')
    
    # Default to current year
    if fiscal_year_id:
        selected_fiscal_year = FiscalYear.objects.filter(pk=fiscal_year_id).first()
    else:
        selected_fiscal_year = fiscal_years.first()
    
    # Get date range from fiscal year
    if selected_fiscal_year:
        start_date = selected_fiscal_year.start_date.isoformat()
        end_date = selected_fiscal_year.end_date.isoformat()
    else:
        start_date = date(date.today().year, 1, 1).isoformat()
        end_date = date.today().isoformat()
    
    # Get existing computations
    tax_computations = CorporateTaxComputation.objects.filter(is_active=True).select_related(
        'fiscal_year', 'journal_entry', 'payment_journal_entry'
    ).order_by('-fiscal_year__start_date')
    
    # Get account classifications once
    income_accounts = Account.objects.filter(is_active=True, account_type=AccountType.INCOME)
    expense_accounts = Account.objects.filter(is_active=True, account_type=AccountType.EXPENSE)
    
    # ========================================
    # AUTO-UPDATE DRAFT COMPUTATIONS FROM GL
    # This ensures History always matches Computation
    # Only draft/final computations are updated (not filed/paid - those are locked snapshots)
    # ========================================
    for comp in tax_computations:
        if comp.status not in ['filed', 'paid']:  # Can update draft/final
            fy_start = comp.fiscal_year.start_date
            fy_end = comp.fiscal_year.end_date
            
            # Calculate from GL
            fy_income = JournalEntryLine.objects.filter(
                account__in=income_accounts,
                journal_entry__status__in=GL_REPORT_STATUSES,
                journal_entry__date__gte=fy_start,
                journal_entry__date__lte=fy_end,
            ).aggregate(
                total_debit=Sum('debit'),
                total_credit=Sum('credit')
            )
            fy_revenue = (fy_income['total_credit'] or Decimal('0.00')) - (fy_income['total_debit'] or Decimal('0.00'))
            
            fy_expense = JournalEntryLine.objects.filter(
                account__in=expense_accounts,
                journal_entry__status__in=GL_REPORT_STATUSES,
                journal_entry__date__gte=fy_start,
                journal_entry__date__lte=fy_end,
            ).aggregate(
                total_debit=Sum('debit'),
                total_credit=Sum('credit')
            )
            fy_expenses = (fy_expense['total_debit'] or Decimal('0.00')) - (fy_expense['total_credit'] or Decimal('0.00'))
            
            # Update if values changed
            if comp.revenue != fy_revenue or comp.expenses != fy_expenses:
                comp.revenue = fy_revenue
                comp.expenses = fy_expenses
                comp.save(update_fields=['revenue', 'expenses'])
                comp.calculate()  # Recalculate derived values
    
    # Refresh the queryset to get updated values
    tax_computations = CorporateTaxComputation.objects.filter(is_active=True).select_related(
        'fiscal_year', 'journal_entry', 'payment_journal_entry'
    ).order_by('-fiscal_year__start_date')
    
    # Calculate current year tax from Journal Lines (SINGLE SOURCE OF TRUTH)
    
    # Revenue from journal lines (Credits to Income accounts)
    income_lines = JournalEntryLine.objects.filter(
        account__in=income_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=start_date,
        journal_entry__date__lte=end_date,
    ).aggregate(
        total_debit=Sum('debit'),
        total_credit=Sum('credit')
    )
    current_revenue = (income_lines['total_credit'] or Decimal('0.00')) - (income_lines['total_debit'] or Decimal('0.00'))
    
    # Expenses from journal lines (Debits to Expense accounts)
    expense_lines = JournalEntryLine.objects.filter(
        account__in=expense_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=start_date,
        journal_entry__date__lte=end_date,
    ).aggregate(
        total_debit=Sum('debit'),
        total_credit=Sum('credit')
    )
    current_expenses = (expense_lines['total_debit'] or Decimal('0.00')) - (expense_lines['total_credit'] or Decimal('0.00'))
    
    # Accounting profit (before adjustments)
    accounting_profit = current_revenue - current_expenses
    
    # UAE Corporate Tax (9% on profit > AED 375,000)
    tax_threshold = Decimal('375000.00')
    tax_rate = Decimal('9.00')
    
    # For quick calculation (without adjustments) - display only
    if accounting_profit > tax_threshold:
        taxable_amount = accounting_profit - tax_threshold
        tax_payable_estimate = (taxable_amount * tax_rate / 100).quantize(Decimal('0.01'))
    else:
        taxable_amount = Decimal('0.00')
        tax_payable_estimate = Decimal('0.00')
    
    # Get existing computation for selected fiscal year
    existing_computation = None
    # Computed values for display (always use current GL values)
    computation_revenue = current_revenue
    computation_expenses = current_expenses
    computation_accounting_profit = accounting_profit
    computation_non_deductible = Decimal('0.00')
    computation_exempt_income = Decimal('0.00')
    computation_other_adjustments = Decimal('0.00')
    computation_taxable_income = Decimal('0.00')
    computation_taxable_above_threshold = Decimal('0.00')
    computation_tax_payable = Decimal('0.00')
    
    if selected_fiscal_year:
        existing_computation = CorporateTaxComputation.objects.filter(
            fiscal_year=selected_fiscal_year, is_active=True
        ).first()
        
        if existing_computation:
            # ========================================
            # RECALCULATE USING CURRENT GL VALUES + STORED ADJUSTMENTS
            # This ensures consistency between GL Summary and Tax Computation
            # ========================================
            computation_non_deductible = existing_computation.non_deductible_expenses
            computation_exempt_income = existing_computation.exempt_income
            computation_other_adjustments = existing_computation.other_adjustments
            
            # Taxable Income = GL Accounting Profit + Adjustments
            total_adjustments = computation_non_deductible - computation_exempt_income + computation_other_adjustments
            computation_taxable_income = accounting_profit + total_adjustments
            
            # Apply threshold
            if computation_taxable_income > tax_threshold:
                computation_taxable_above_threshold = computation_taxable_income - tax_threshold
                computation_tax_payable = (computation_taxable_above_threshold * tax_rate / 100).quantize(Decimal('0.01'))
            else:
                computation_taxable_above_threshold = Decimal('0.00')
                computation_tax_payable = Decimal('0.00')
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel' and selected_fiscal_year:
        from .excel_exports import export_corporate_tax
        tax_data = {
            'fiscal_year': selected_fiscal_year.name,
            'start_date': start_date,
            'end_date': end_date,
            'revenue': current_revenue,
            'expenses': current_expenses,
            'accounting_profit': accounting_profit,
            'tax_threshold': tax_threshold,
            'tax_rate': tax_rate,
            'taxable_amount': taxable_amount,
            'tax_payable': tax_payable_estimate,
            'computation': existing_computation,
        }
        return export_corporate_tax(tax_data)
    
    return render(request, 'finance/corporate_tax_report.html', {
        'title': 'Corporate Tax Report',
        'fiscal_years': fiscal_years,
        'selected_fiscal_year': selected_fiscal_year,
        'tax_computations': tax_computations,
        'existing_computation': existing_computation,
        # GL-derived values (SINGLE SOURCE OF TRUTH)
        'current_revenue': current_revenue,
        'current_expenses': current_expenses,
        'accounting_profit': accounting_profit,
        'tax_threshold': tax_threshold,
        'tax_rate': tax_rate,
        'taxable_amount': taxable_amount,
        'tax_payable_estimate': tax_payable_estimate,
        # Computed values for Tax Computation section (GL + Adjustments)
        'comp_revenue': computation_revenue,
        'comp_expenses': computation_expenses,
        'comp_accounting_profit': computation_accounting_profit,
        'comp_non_deductible': computation_non_deductible,
        'comp_exempt_income': computation_exempt_income,
        'comp_other_adjustments': computation_other_adjustments,
        'comp_taxable_income': computation_taxable_income,
        'comp_taxable_above_threshold': computation_taxable_above_threshold,
        'comp_tax_payable': computation_tax_payable,
        # Date range
        'start_date': start_date,
        'end_date': end_date,
        'can_create': request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create'),
        'can_post': request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit'),
    })


@login_required
def corporate_tax_create(request):
    """
    Create Corporate Tax Computation with adjustments.
    
    IMPORTANT: Revenue/Expenses/Accounting Profit are ALWAYS derived from GL.
    User can only enter adjustments (non-deductible, exempt income, etc.)
    This ensures consistency between GL and Tax Computation.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:corporate_tax_report')
    
    if request.method == 'POST':
        fiscal_year_id = request.POST.get('fiscal_year')
        fiscal_year = get_object_or_404(FiscalYear, pk=fiscal_year_id)
        
        # Check if already exists
        existing = CorporateTaxComputation.objects.filter(fiscal_year=fiscal_year, is_active=True).first()
        if existing:
            messages.error(request, f'Tax computation already exists for {fiscal_year.name}.')
            return redirect('finance:corporate_tax_report')
        
        # ========================================
        # CALCULATE REVENUE/EXPENSES FROM GL (SINGLE SOURCE OF TRUTH)
        # ========================================
        start_date = fiscal_year.start_date
        end_date = fiscal_year.end_date
        
        income_accounts = Account.objects.filter(is_active=True, account_type=AccountType.INCOME)
        expense_accounts = Account.objects.filter(is_active=True, account_type=AccountType.EXPENSE)
        
        # Revenue from journal lines (Credits to Income accounts)
        income_lines = JournalEntryLine.objects.filter(
            account__in=income_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )
        gl_revenue = (income_lines['total_credit'] or Decimal('0.00')) - (income_lines['total_debit'] or Decimal('0.00'))
        
        # Expenses from journal lines (Debits to Expense accounts)
        expense_lines = JournalEntryLine.objects.filter(
            account__in=expense_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )
        gl_expenses = (expense_lines['total_debit'] or Decimal('0.00')) - (expense_lines['total_credit'] or Decimal('0.00'))
        
        # ========================================
        # GET ADJUSTMENTS FROM FORM (User Input)
        # ========================================
        try:
            non_deductible = Decimal(request.POST.get('non_deductible_expenses', '0') or '0')
            exempt_income = Decimal(request.POST.get('exempt_income', '0') or '0')
            other_adjustments = Decimal(request.POST.get('other_adjustments', '0') or '0')
            notes = request.POST.get('notes', '')
        except:
            messages.error(request, 'Invalid adjustment amounts.')
            return redirect('finance:corporate_tax_report')
        
        # Create computation with GL-derived values
        computation = CorporateTaxComputation.objects.create(
            fiscal_year=fiscal_year,
            revenue=gl_revenue,  # From GL - NOT user input
            expenses=gl_expenses,  # From GL - NOT user input
            non_deductible_expenses=non_deductible,
            exempt_income=exempt_income,
            other_adjustments=other_adjustments,
            notes=notes,
            created_by=request.user,
        )
        computation.calculate()
        
        messages.success(request, f'Corporate Tax computation created for {fiscal_year.name}. Tax Payable: AED {computation.tax_payable:,.2f}')
        return redirect('finance:corporate_tax_report')
    
    # GET - redirect to report
    return redirect('finance:corporate_tax_report')


@login_required
def corporate_tax_post_provision(request, pk):
    """
    Post Corporate Tax Provision Journal.
    Dr Corporate Tax Expense (P&L)
    Cr Corporate Tax Payable (Liability)
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:corporate_tax_report')
    
    computation = get_object_or_404(CorporateTaxComputation, pk=pk)
    
    try:
        journal = computation.post_provision(user=request.user)
        messages.success(request, f'Tax provision posted. Journal: {journal.entry_number}')
    except ValidationError as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f'Error posting provision: {e}')
    
    return redirect('finance:corporate_tax_report')


@login_required
def corporate_tax_recalculate(request, pk):
    """
    Recalculate Corporate Tax Computation from current GL values.
    
    This updates the stored Revenue/Expenses/Accounting Profit to match
    the current General Ledger, ensuring consistency between:
    - Tax Summary
    - Tax Computation
    - Tax History
    
    Adjustments (non-deductible, exempt income, other) are preserved.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:corporate_tax_report')
    
    computation = get_object_or_404(CorporateTaxComputation, pk=pk)
    
    # Cannot recalculate filed/paid computations
    if computation.status in ['filed', 'paid']:
        messages.error(request, f'Cannot recalculate - computation is already {computation.status}.')
        return redirect('finance:corporate_tax_report')
    
    try:
        fiscal_year = computation.fiscal_year
        start_date = fiscal_year.start_date
        end_date = fiscal_year.end_date
        
        # ========================================
        # RECALCULATE FROM CURRENT GL
        # ========================================
        income_accounts = Account.objects.filter(is_active=True, account_type=AccountType.INCOME)
        expense_accounts = Account.objects.filter(is_active=True, account_type=AccountType.EXPENSE)
        
        # Revenue from journal lines
        income_lines = JournalEntryLine.objects.filter(
            account__in=income_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )
        gl_revenue = (income_lines['total_credit'] or Decimal('0.00')) - (income_lines['total_debit'] or Decimal('0.00'))
        
        # Expenses from journal lines
        expense_lines = JournalEntryLine.objects.filter(
            account__in=expense_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )
        gl_expenses = (expense_lines['total_debit'] or Decimal('0.00')) - (expense_lines['total_credit'] or Decimal('0.00'))
        
        # Update stored values
        old_revenue = computation.revenue
        old_expenses = computation.expenses
        
        computation.revenue = gl_revenue
        computation.expenses = gl_expenses
        computation.save(update_fields=['revenue', 'expenses'])
        
        # Recalculate derived values
        computation.calculate()
        
        messages.success(
            request, 
            f'Tax computation for {fiscal_year.name} recalculated from current GL. '
            f'Revenue: {old_revenue:,.2f} → {gl_revenue:,.2f}, '
            f'Expenses: {old_expenses:,.2f} → {gl_expenses:,.2f}'
        )
        
    except Exception as e:
        messages.error(request, f'Error recalculating: {e}')
    
    return redirect('finance:corporate_tax_report')


@login_required
def corporate_tax_pay(request, pk):
    """
    Pay Corporate Tax.
    Dr Corporate Tax Payable (clears liability)
    Cr Bank
    """
    computation = get_object_or_404(CorporateTaxComputation, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:corporate_tax_report')
    
    if request.method == 'POST':
        bank_account_id = request.POST.get('bank_account')
        payment_date = request.POST.get('payment_date')
        reference = request.POST.get('reference', '')
        
        bank_account = BankAccount.objects.filter(pk=bank_account_id, is_active=True).first()
        if not bank_account:
            messages.error(request, 'Invalid bank account.')
            return redirect('finance:corporate_tax_report')
        
        from datetime import datetime
        try:
            if payment_date:
                payment_date = datetime.strptime(payment_date, '%Y-%m-%d').date()
            else:
                payment_date = date.today()
        except ValueError:
            payment_date = date.today()
        
        try:
            journal = computation.post_payment(
                bank_account=bank_account,
                payment_date=payment_date,
                reference=reference,
                user=request.user
            )
            messages.success(request, f'Tax payment of AED {computation.paid_amount:,.2f} recorded. Journal: {journal.entry_number}')
        except ValidationError as e:
            messages.error(request, str(e))
        except Exception as e:
            messages.error(request, f'Error processing payment: {e}')
        
        return redirect('finance:corporate_tax_report')
    
    # GET - Show payment form
    from apps.finance.payment_accounts import bank_accounts_qs
    bank_accounts = bank_accounts_qs()
    context = {
        'title': f'Pay Corporate Tax - {computation.fiscal_year.name}',
        'computation': computation,
        'bank_accounts': bank_accounts,
        'today': date.today().strftime('%Y-%m-%d'),
    }
    return render(request, 'finance/corporate_tax_pay.html', context)


@login_required
def journal_register(request):
    """
    Journal Register - Comprehensive read-only control & audit report.
    Lists ALL journal entries from all sources with full filtering capabilities.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Date filters
    start_date = request.GET.get('start_date', date(date.today().year, 1, 1).isoformat())
    end_date = request.GET.get('end_date', date.today().isoformat())
    
    # Base queryset with related data for performance
    entries = JournalEntry.objects.filter(
        is_active=True,
        date__gte=start_date,
        date__lte=end_date,
    ).select_related(
        'fiscal_year', 'period', 'posted_by', 'created_by', 'reversal_of'
    ).prefetch_related('lines', 'lines__account')
    
    # Filter by fiscal year
    fiscal_year_id = request.GET.get('fiscal_year')
    if fiscal_year_id:
        entries = entries.filter(fiscal_year_id=fiscal_year_id)
    
    # Filter by period
    period_id = request.GET.get('period')
    if period_id:
        entries = entries.filter(period_id=period_id)
    
    # Filter by status
    status = request.GET.get('status')
    if status:
        entries = entries.filter(status=status)
    
    # Filter by entry type (source module)
    entry_type = request.GET.get('entry_type')
    if entry_type:
        entries = entries.filter(entry_type=entry_type)
    
    # Filter by source module (using actual source_module field)
    source_module = request.GET.get('source_module')
    if source_module:
        # Direct filter on source_module field
        entries = entries.filter(source_module=source_module)
    
    # Filter by account (journals affecting a specific account)
    account_id = request.GET.get('account')
    if account_id:
        entries = entries.filter(lines__account_id=account_id).distinct()
    
    # Filter by created_by
    created_by = request.GET.get('created_by')
    if created_by:
        entries = entries.filter(created_by_id=created_by)
    
    # Search filter (reference, description, entry number)
    search = request.GET.get('search')
    if search:
        entries = entries.filter(
            Q(entry_number__icontains=search) |
            Q(reference__icontains=search) |
            Q(description__icontains=search)
        )
    
    # Amount range filters
    min_amount = request.GET.get('min_amount')
    if min_amount:
        try:
            entries = entries.filter(total_debit__gte=Decimal(min_amount))
        except:
            pass
    
    max_amount = request.GET.get('max_amount')
    if max_amount:
        try:
            entries = entries.filter(total_debit__lte=Decimal(max_amount))
        except:
            pass
    
    # Reversal only filter
    reversal_only = request.GET.get('reversal_only')
    if reversal_only == '1':
        entries = entries.filter(Q(entry_type='reversal') | Q(reversal_of__isnull=False))
    
    # Sorting
    sort_by = request.GET.get('sort', '-date')
    valid_sorts = ['date', '-date', 'entry_number', '-entry_number', 'total_debit', '-total_debit']
    if sort_by in valid_sorts:
        entries = entries.order_by(sort_by, '-created_at')
    else:
        entries = entries.order_by('-date', '-created_at')
    
    # Pagination
    paginator = Paginator(entries, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Calculate summary statistics
    all_entries = JournalEntry.objects.filter(
        is_active=True,
        date__gte=start_date,
        date__lte=end_date,
    )
    
    summary = {
        'total_entries': entries.count(),
        'total_debit': entries.aggregate(Sum('total_debit'))['total_debit__sum'] or Decimal('0.00'),
        'total_credit': entries.aggregate(Sum('total_credit'))['total_credit__sum'] or Decimal('0.00'),
        'posted_count': entries.filter(status='posted').count(),
        'draft_count': entries.filter(status='draft').count(),
        'reversed_count': entries.filter(status='reversed').count(),
    }
    
    # Prepare filter options
    fiscal_years = FiscalYear.objects.filter(is_active=True).order_by('-start_date')
    periods = AccountingPeriod.objects.filter(is_active=True).select_related('fiscal_year').order_by('-start_date')
    accounts = Account.objects.filter(is_active=True).order_by('code')
    users = User.objects.filter(is_active=True).order_by('first_name', 'last_name')
    
    status_choices = JournalEntry.STATUS_CHOICES
    entry_type_choices = JournalEntry.ENTRY_TYPE_CHOICES
    
    # Source module choices - match JournalEntry.SOURCE_MODULE_CHOICES
    source_module_choices = [
        ('manual', 'Manual Entry'),
        ('sales', 'Sales Invoice'),
        ('purchase', 'Vendor Bill'),
        ('payment', 'Payment'),
        ('bank_transfer', 'Bank Transfer'),
        ('expense_claim', 'Expense Claim'),
        ('payroll', 'Payroll'),
        ('inventory', 'Inventory'),
        ('fixed_asset', 'Fixed Asset'),
        ('project', 'Project'),
        ('pdc', 'PDC Cheque'),
        ('property', 'Property/Rent'),
        ('vat', 'VAT Adjustment'),
        ('corporate_tax', 'Corporate Tax'),
        ('petty_cash', 'Petty Cash'),
        ('opening_balance', 'Opening Balance'),
        ('year_end', 'Year-End Closing'),
    ]
    
    # Determine source module for each entry (for display) - using actual source_module field
    def get_source_info(entry):
        """Get source module info from entry's source_module field."""
        source_classes = {
            'manual': ('Manual Entry', 'bg-secondary'),
            'sales': ('Sales Invoice', 'bg-success'),
            'purchase': ('Vendor Bill', 'bg-primary'),
            'payment': ('Payment', 'bg-info'),
            'bank_transfer': ('Bank Transfer', 'bg-secondary'),
            'expense_claim': ('Expense Claim', 'bg-warning'),
            'payroll': ('Payroll', 'bg-purple'),
            'inventory': ('Inventory', 'bg-teal'),
            'fixed_asset': ('Fixed Asset', 'bg-dark'),
            'project': ('Project', 'bg-orange'),
            'pdc': ('PDC Cheque', 'bg-pink'),
            'property': ('Property/Rent', 'bg-cyan'),
            'vat': ('VAT Adjustment', 'bg-danger'),
            'corporate_tax': ('Corporate Tax', 'bg-dark'),
            'petty_cash': ('Petty Cash', 'bg-warning'),
            'opening_balance': ('Opening Balance', 'bg-info'),
            'year_end': ('Year-End Closing', 'bg-dark'),
        }
        
        source_module = entry.source_module or 'manual'
        label, css_class = source_classes.get(source_module, ('Unknown', 'bg-light'))

        # Override for special entry types
        if entry.entry_type == 'reversal' or entry.reversal_of:
            # A reversal's own source_module is 'reversal'; show what it reverses
            # (e.g. "Expense Claim (Reversal)") by reading the original entry.
            origin_module = source_module
            if entry.reversal_of and entry.reversal_of.source_module:
                origin_module = entry.reversal_of.source_module
            origin_label = source_classes.get(origin_module, (None, ''))[0]
            if not origin_label:
                origin_label = 'Journal'
            return (origin_module, f'{origin_label} (Reversal)', 'bg-warning text-dark')
        if entry.entry_type == 'opening':
            return ('opening_balance', 'Opening Balance', 'bg-info')
        
        return (source_module, label, css_class)
    
    # Add source info to entries
    entries_with_source = []
    for entry in page_obj:
        source_key, source_label, source_class = get_source_info(entry)
        entries_with_source.append({
            'entry': entry,
            'source_key': source_key,
            'source_label': source_label,
            'source_class': source_class,
        })
    
    context = {
        'title': 'Journal Register',
        'entries': entries_with_source,
        'page_obj': page_obj,
        'summary': summary,
        'start_date': start_date,
        'end_date': end_date,
        'fiscal_years': fiscal_years,
        'periods': periods,
        'accounts': accounts,
        'users': users,
        'status_choices': status_choices,
        'entry_type_choices': entry_type_choices,
        'source_module_choices': source_module_choices,
    }
    
    # Export functionality
    export_format = request.GET.get('export')
    if export_format:
        return journal_register_export(request, entries, export_format, start_date, end_date)
    
    return render(request, 'finance/journal_register.html', context)


def journal_register_export(request, entries, export_format, start_date, end_date):
    """Export journal register to various formats."""
    import csv
    from django.http import HttpResponse
    
    if export_format == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="journal_register_{start_date}_to_{end_date}.csv"'
        
        writer = csv.writer(response)
        writer.writerow([
            'Entry Number', 'Date', 'Fiscal Year', 'Period', 'Reference', 
            'Description', 'Total Debit', 'Total Credit', 'Status', 
            'Entry Type', 'Created By', 'Created At', 'Posted By', 'Posted At'
        ])
        
        for entry in entries:
            writer.writerow([
                entry.entry_number,
                entry.date,
                entry.fiscal_year.name if entry.fiscal_year else '',
                entry.period.name if entry.period else '',
                entry.reference,
                entry.description,
                entry.total_debit,
                entry.total_credit,
                entry.get_status_display(),
                entry.get_entry_type_display(),
                entry.created_by.get_full_name() if entry.created_by else '',
                entry.created_at,
                entry.posted_by.get_full_name() if entry.posted_by else '',
                entry.posted_date,
            ])
        
        return response
    
    elif export_format == 'excel':
        try:
            import openpyxl
            from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
            from openpyxl.utils import get_column_letter
            from io import BytesIO
            
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = 'Journal Register'
            
            # Title
            ws.merge_cells('A1:N1')
            ws['A1'] = f'Journal Register: {start_date} to {end_date}'
            ws['A1'].font = Font(bold=True, size=14)
            ws['A1'].alignment = Alignment(horizontal='center')
            
            # Headers
            headers = [
                'Entry Number', 'Date', 'Fiscal Year', 'Period', 'Reference', 
                'Description', 'Total Debit', 'Total Credit', 'Status', 
                'Entry Type', 'Created By', 'Created At', 'Posted By', 'Posted At'
            ]
            
            header_fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
            header_font = Font(bold=True, color='FFFFFF')
            
            for col, header in enumerate(headers, 1):
                cell = ws.cell(row=3, column=col, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center')
            
            # Data
            for row_num, entry in enumerate(entries, 4):
                ws.cell(row=row_num, column=1, value=entry.entry_number)
                ws.cell(row=row_num, column=2, value=entry.date)
                ws.cell(row=row_num, column=3, value=entry.fiscal_year.name if entry.fiscal_year else '')
                ws.cell(row=row_num, column=4, value=entry.period.name if entry.period else '')
                ws.cell(row=row_num, column=5, value=entry.reference)
                ws.cell(row=row_num, column=6, value=entry.description)
                ws.cell(row=row_num, column=7, value=float(entry.total_debit))
                ws.cell(row=row_num, column=8, value=float(entry.total_credit))
                ws.cell(row=row_num, column=9, value=entry.get_status_display())
                ws.cell(row=row_num, column=10, value=entry.get_entry_type_display())
                ws.cell(row=row_num, column=11, value=entry.created_by.get_full_name() if entry.created_by else '')
                ws.cell(row=row_num, column=12, value=entry.created_at.strftime('%Y-%m-%d %H:%M') if entry.created_at else '')
                ws.cell(row=row_num, column=13, value=entry.posted_by.get_full_name() if entry.posted_by else '')
                ws.cell(row=row_num, column=14, value=entry.posted_date.strftime('%Y-%m-%d %H:%M') if entry.posted_date else '')
            
            # Auto-width columns
            for col in range(1, 15):
                ws.column_dimensions[get_column_letter(col)].width = 15
            
            output = BytesIO()
            wb.save(output)
            output.seek(0)
            
            response = HttpResponse(
                output.read(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="journal_register_{start_date}_to_{end_date}.xlsx"'
            return response
            
        except ImportError:
            messages.error(request, 'Excel export requires openpyxl library.')
            return redirect('finance:journal_register')
    
    return redirect('finance:journal_register')


@login_required
def journal_register_detail(request, pk):
    """
    Journal Register Detail - Read-only drill-down view of a journal entry.
    Shows full journal details with audit trail.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:journal_register')
    
    entry = get_object_or_404(
        JournalEntry.objects.select_related(
            'fiscal_year', 'period', 'posted_by', 'created_by', 'reversal_of'
        ).prefetch_related('lines', 'lines__account', 'reversed_by'),
        pk=pk
    )
    
    # Determine source module
    ref = entry.reference.upper() if entry.reference else ''
    
    if entry.entry_type == 'opening':
        source_info = {'module': 'Opening Balance', 'class': 'bg-info'}
    elif entry.entry_type == 'reversal' or entry.reversal_of:
        source_info = {'module': 'Reversal', 'class': 'bg-warning'}
    elif ref.startswith('INV') or ref.startswith('SI/') or 'INVOICE' in ref:
        source_info = {'module': 'Sales Invoice', 'class': 'bg-success'}
    elif ref.startswith('BILL') or 'BILL' in ref:
        source_info = {'module': 'Purchase Bill', 'class': 'bg-primary'}
    elif ref.startswith('PR') or ref.startswith('PM') or 'PAYMENT' in ref:
        source_info = {'module': 'Payment', 'class': 'bg-purple'}
    elif ref.startswith('TRANSFER') or 'TRANSFER' in ref:
        source_info = {'module': 'Bank Transfer', 'class': 'bg-secondary'}
    elif ref.startswith('EXPENSE') or 'EXPENSE' in ref:
        source_info = {'module': 'Expense Claim', 'class': 'bg-orange'}
    elif ref.startswith('VAT') or 'VAT' in ref:
        source_info = {'module': 'VAT Adjustment', 'class': 'bg-danger'}
    elif ref.startswith('ADJ') or entry.entry_type == 'adjustment':
        source_info = {'module': 'Adjustment', 'class': 'bg-dark'}
    else:
        source_info = {'module': 'Manual Journal', 'class': 'bg-light text-dark'}
    
    # Get linked records
    linked_records = []
    
    # Check for linked invoice
    if hasattr(entry, 'invoice') and entry.invoice.exists():
        for inv in entry.invoice.all():
            linked_records.append({
                'type': 'Sales Invoice',
                'number': inv.invoice_number,
                'url': f'/sales/invoices/{inv.pk}/',
            })
    
    # Check for linked payments
    if hasattr(entry, 'payments') and entry.payments.exists():
        for payment in entry.payments.all():
            linked_records.append({
                'type': 'Payment',
                'number': payment.payment_number,
                'url': f'/finance/payments/{payment.pk}/edit/',
            })
    
    # Check for linked bank transfers
    if hasattr(entry, 'bank_transfers') and entry.bank_transfers.exists():
        for transfer in entry.bank_transfers.all():
            linked_records.append({
                'type': 'Bank Transfer',
                'number': transfer.transfer_number,
                'url': f'/finance/bank-transfers/',
            })
    
    # Check for linked expense claims (Purchase module)
    for rel_name in ('purchase_expense_claims', 'expense_claim_payments', 'finance_expense_claims'):
        claims = getattr(entry, rel_name, None)
        if claims is not None and claims.exists():
            for claim in claims.all():
                linked_records.append({
                    'type': 'Expense Claim',
                    'number': claim.claim_number,
                    'url': reverse('purchase:expenseclaim_detail', args=[claim.pk]),
                })
    
    # Check for opening balance entry
    if hasattr(entry, 'opening_balance_entry') and entry.opening_balance_entry.exists():
        for ob in entry.opening_balance_entry.all():
            linked_records.append({
                'type': 'Opening Balance',
                'number': ob.entry_number,
                'url': f'/finance/opening-balances/{ob.pk}/',
            })
    
    # Period lock status
    is_period_locked = entry.period.is_locked if entry.period else False
    
    context = {
        'title': f'Journal Entry: {entry.entry_number}',
        'entry': entry,
        'source_info': source_info,
        'linked_records': linked_records,
        'is_period_locked': is_period_locked,
        'can_edit': (
            entry.status == 'draft' and 
            not is_period_locked and
            (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit'))
        ),
    }
    
    return render(request, 'finance/journal_register_detail.html', context)


# ============ FISCAL YEAR & PERIOD VIEWS ============

class FiscalYearListView(PermissionRequiredMixin, ListView):
    model = FiscalYear
    template_name = 'finance/fiscalyear_list.html'
    context_object_name = 'fiscal_years'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        return FiscalYear.objects.filter(is_active=True)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Fiscal Years'
        context['form'] = FiscalYearForm()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['today'] = date.today().isoformat()
        return context
    
    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('finance:fiscalyear_list')
        
        form = FiscalYearForm(request.POST)
        if form.is_valid():
            fy = form.save()
            messages.success(request, f'Fiscal Year {fy.name} created.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        return redirect('finance:fiscalyear_list')


@login_required
def fiscalyear_close(request, pk):
    """Close a fiscal year."""
    fy = get_object_or_404(FiscalYear, pk=pk)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:fiscalyear_list')
    
    if fy.is_closed:
        messages.error(request, 'Fiscal year is already closed.')
        return redirect('finance:fiscalyear_list')
    
    fy.close(request.user)
    messages.success(request, f'Fiscal Year {fy.name} closed.')
    return redirect('finance:fiscalyear_list')


class AccountingPeriodListView(PermissionRequiredMixin, ListView):
    model = AccountingPeriod
    template_name = 'finance/period_list.html'
    context_object_name = 'periods'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        return AccountingPeriod.objects.filter(is_active=True).select_related('fiscal_year')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Accounting Periods'
        context['form'] = AccountingPeriodForm()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['today'] = date.today().isoformat()
        return context
    
    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('finance:period_list')
        
        form = AccountingPeriodForm(request.POST)
        if form.is_valid():
            period = form.save()
            messages.success(request, f'Period {period.name} created.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        return redirect('finance:period_list')


@login_required
def period_lock(request, pk):
    """Lock/unlock an accounting period."""
    from django.utils import timezone
    period = get_object_or_404(AccountingPeriod, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:period_list')
    
    period.is_locked = not period.is_locked
    if period.is_locked:
        period.locked_date = timezone.now()
        period.locked_by = request.user
    else:
        period.locked_date = None
        period.locked_by = None
    period.save()
    
    status = 'locked' if period.is_locked else 'unlocked'
    messages.success(request, f'Period {period.name} {status}.')
    return redirect('finance:period_list')


# ============ BANK ACCOUNT VIEWS ============

class BankAccountListView(PermissionRequiredMixin, ListView):
    model = BankAccount
    template_name = 'finance/bankaccount_list.html'
    context_object_name = 'bank_accounts'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        return BankAccount.objects.filter(is_active=True).select_related('gl_account')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Bank Accounts'
        context['form'] = BankAccountForm()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        
        # Update balances from GL
        for ba in context['bank_accounts']:
            ba.update_balance()
        
        return context
    
    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('finance:bankaccount_list')
        
        form = BankAccountForm(request.POST)
        if form.is_valid():
            ba = form.save()
            messages.success(request, f'Bank Account {ba.name} created.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        return redirect('finance:bankaccount_list')


class BankAccountUpdateView(UpdatePermissionMixin, UpdateView):
    model = BankAccount
    form_class = BankAccountForm
    template_name = 'finance/bankaccount_form.html'
    success_url = reverse_lazy('finance:bankaccount_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Bank Account: {self.object.name}'
        return context
    
    def form_valid(self, form):
        messages.success(self.request, f'Bank Account {form.instance.name} updated.')
        return super().form_valid(form)


# ============ CREDIT CARD VIEWS ============

class CreditCardListView(PermissionRequiredMixin, ListView):
    model = CreditCard
    template_name = 'finance/creditcard_list.html'
    context_object_name = 'credit_cards'
    module_name = 'finance'
    permission_type = 'view'

    def get_queryset(self):
        return CreditCard.objects.filter(is_active=True).select_related('gl_account')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Credit Cards'
        context['form'] = CreditCardForm()
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')

        # Refresh amount-owed balances from GL
        for card in context['credit_cards']:
            card.update_balance()

        return context

    def post(self, request, *args, **kwargs):
        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('finance:creditcard_list')

        form = CreditCardForm(request.POST)
        if form.is_valid():
            card = form.save()
            messages.success(request, f'Credit Card {card.name} created.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        return redirect('finance:creditcard_list')


class CreditCardUpdateView(UpdatePermissionMixin, UpdateView):
    model = CreditCard
    form_class = CreditCardForm
    template_name = 'finance/creditcard_form.html'
    success_url = reverse_lazy('finance:creditcard_list')
    module_name = 'finance'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Credit Card: {self.object.name}'
        return context

    def form_valid(self, form):
        messages.success(self.request, f'Credit Card {form.instance.name} updated.')
        return super().form_valid(form)


# ============ BANK TRANSFER VIEWS ============

class BankTransferListView(PermissionRequiredMixin, ListView):
    model = BankTransfer
    template_name = 'finance/banktransfer_list.html'
    context_object_name = 'transfers'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        return BankTransfer.objects.filter(is_active=True).select_related('from_bank', 'to_bank')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Bank Transfers'
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['today'] = date.today().isoformat()
        return context


class BankTransferCreateView(CreatePermissionMixin, CreateView):
    model = BankTransfer
    form_class = BankTransferForm
    template_name = 'finance/banktransfer_form.html'
    success_url = reverse_lazy('finance:banktransfer_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Bank Transfer'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        messages.success(self.request, 'Bank Transfer created.')
        return super().form_valid(form)


@login_required
def banktransfer_confirm(request, pk):
    """Confirm a bank transfer and create journal entry."""
    transfer = get_object_or_404(BankTransfer, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:banktransfer_list')
    
    if transfer.status != 'draft':
        messages.error(request, 'Only draft transfers can be confirmed.')
        return redirect('finance:banktransfer_list')
    
    try:
        transfer.confirm(request.user)
        messages.success(request, f'Bank Transfer {transfer.transfer_number} confirmed.')
    except Exception as e:
        messages.error(request, str(e))
    
    return redirect('finance:banktransfer_list')


# ============ EXPENSE CLAIM REDIRECTS (legacy Finance URLs → Purchase) ============

def _resolve_purchase_expenseclaim_pk(legacy_pk):
    """Map a legacy finance claim pk to the purchase module claim pk."""
    from apps.purchase.models import ExpenseClaim as PurchaseExpenseClaim

    if PurchaseExpenseClaim.objects.filter(pk=legacy_pk).exists():
        return legacy_pk

    legacy = ExpenseClaim.objects.filter(pk=legacy_pk).only('claim_number').first()
    if not legacy:
        return None

    mapped = PurchaseExpenseClaim.objects.filter(claim_number=legacy.claim_number).only('pk').first()
    return mapped.pk if mapped else None


@login_required
def expenseclaim_redirect_list(request):
    return redirect('purchase:expenseclaim_list')


@login_required
def expenseclaim_redirect_create(request):
    return redirect('purchase:expenseclaim_create')


@login_required
def expenseclaim_redirect_detail(request, pk):
    purchase_pk = _resolve_purchase_expenseclaim_pk(pk)
    if purchase_pk is None:
        messages.info(request, 'Expense claims are managed under Purchase.')
        return redirect('purchase:expenseclaim_list')
    return redirect('purchase:expenseclaim_detail', pk=purchase_pk)


@login_required
def expenseclaim_redirect_submit(request, pk):
    purchase_pk = _resolve_purchase_expenseclaim_pk(pk)
    if purchase_pk is None:
        messages.info(request, 'Expense claims are managed under Purchase.')
        return redirect('purchase:expenseclaim_list')
    return redirect('purchase:expenseclaim_submit', pk=purchase_pk)


@login_required
def expenseclaim_redirect_approve(request, pk):
    purchase_pk = _resolve_purchase_expenseclaim_pk(pk)
    if purchase_pk is None:
        messages.info(request, 'Expense claims are managed under Purchase.')
        return redirect('purchase:expenseclaim_list')
    return redirect('purchase:expenseclaim_approve', pk=purchase_pk)


# ============ EXPENSE CLAIM VIEWS (deprecated — use Purchase module) ============

class ExpenseClaimListView(PermissionRequiredMixin, ListView):
    model = ExpenseClaim
    template_name = 'finance/expenseclaim_list.html'
    context_object_name = 'claims'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = ExpenseClaim.objects.filter(is_active=True).select_related('employee')
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Expense Claims'
        context['status_choices'] = ExpenseClaim.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['can_approve'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'approve')
        context['today'] = date.today().isoformat()
        return context


class ExpenseClaimCreateView(CreatePermissionMixin, CreateView):
    model = ExpenseClaim
    form_class = ExpenseClaimForm
    template_name = 'finance/expenseclaim_form.html'
    success_url = reverse_lazy('finance:expenseclaim_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Expense Claim'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['items_formset'] = ExpenseItemFormSet(self.request.POST, self.request.FILES)
        else:
            context['items_formset'] = ExpenseItemFormSet()
        return context
    
    def form_valid(self, form):
        context = self.get_context_data()
        items_formset = context['items_formset']
        
        if items_formset.is_valid():
            form.instance.employee = self.request.user
            self.object = form.save()
            items_formset.instance = self.object
            items_formset.save()
            self.object.calculate_totals()
            messages.success(self.request, f'Expense Claim {self.object.claim_number} created.')
            return redirect(self.success_url)
        else:
            return self.render_to_response(self.get_context_data(form=form))


class ExpenseClaimDetailView(PermissionRequiredMixin, DetailView):
    model = ExpenseClaim
    template_name = 'finance/expenseclaim_detail.html'
    context_object_name = 'claim'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Expense Claim: {self.object.claim_number}'
        context['can_approve'] = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'approve')
        ) and self.object.status == 'submitted'
        return context


@login_required
def expenseclaim_submit(request, pk):
    """Submit expense claim for approval."""
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    
    if claim.status != 'draft':
        messages.error(request, 'Only draft claims can be submitted.')
        return redirect('finance:expenseclaim_list')
    
    claim.status = 'submitted'
    claim.save()
    messages.success(request, f'Expense Claim {claim.claim_number} submitted for approval.')
    return redirect('finance:expenseclaim_list')


@login_required
def expenseclaim_approve(request, pk):
    """Approve an expense claim."""
    from django.utils import timezone
    claim = get_object_or_404(ExpenseClaim, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:expenseclaim_list')
    
    if claim.status != 'submitted':
        messages.error(request, 'Only submitted claims can be approved.')
        return redirect('finance:expenseclaim_list')
    
    claim.status = 'approved'
    claim.approved_by = request.user
    claim.approved_date = timezone.now()
    claim.save()
    
    messages.success(request, f'Expense Claim {claim.claim_number} approved.')
    return redirect('finance:expenseclaim_list')


# ============ BUDGET VIEWS ============

class BudgetListView(PermissionRequiredMixin, ListView):
    model = Budget
    template_name = 'finance/budget_list.html'
    context_object_name = 'budgets'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        return Budget.objects.filter(is_active=True).select_related('fiscal_year')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Budgets'
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        return context


class BudgetCreateView(CreatePermissionMixin, CreateView):
    model = Budget
    form_class = BudgetForm
    template_name = 'finance/budget_form.html'
    success_url = reverse_lazy('finance:budget_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Budget'
        if self.request.POST:
            context['lines_formset'] = BudgetLineFormSet(self.request.POST)
        else:
            context['lines_formset'] = BudgetLineFormSet()
        return context
    
    def form_valid(self, form):
        context = self.get_context_data()
        lines_formset = context['lines_formset']
        
        if lines_formset.is_valid():
            self.object = form.save()
            lines_formset.instance = self.object
            lines_formset.save()
            messages.success(self.request, f'Budget {self.object.name} created.')
            return redirect(self.success_url)
        else:
            return self.render_to_response(self.get_context_data(form=form))


class BudgetDetailView(PermissionRequiredMixin, DetailView):
    model = Budget
    template_name = 'finance/budget_detail.html'
    context_object_name = 'budget'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Budget: {self.object.name}'
        context['can_edit'] = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        ) and self.object.status == 'draft'
        return context


# ============ VAT RETURN VIEWS ============

class VATReturnListView(PermissionRequiredMixin, ListView):
    model = VATReturn
    template_name = 'finance/vatreturn_list.html'
    context_object_name = 'vat_returns'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        return VATReturn.objects.filter(is_active=True)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'VAT Returns'
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        return context


class VATReturnCreateView(CreatePermissionMixin, CreateView):
    model = VATReturn
    form_class = VATReturnForm
    template_name = 'finance/vatreturn_form.html'
    success_url = reverse_lazy('finance:vatreturn_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create VAT Return'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        self.object = form.save()
        self.object.calculate()
        messages.success(self.request, f'VAT Return {self.object.return_number} created.')
        return redirect(self.success_url)


class VATReturnUpdateView(UpdatePermissionMixin, UpdateView):
    """Edit VAT Return - only for draft returns"""
    model = VATReturn
    form_class = VATReturnForm
    template_name = 'finance/vatreturn_form.html'
    context_object_name = 'vat_return'
    module_name = 'finance'
    
    def get_queryset(self):
        # Only allow editing draft returns
        return VATReturn.objects.filter(status='draft')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit VAT Return: {self.object.return_number}'
        context['is_edit'] = True
        return context
    
    def form_valid(self, form):
        self.object = form.save()
        self.object.calculate()
        messages.success(self.request, f'VAT Return {self.object.return_number} updated.')
        return redirect('finance:vatreturn_detail', pk=self.object.pk)


class VATReturnDetailView(PermissionRequiredMixin, DetailView):
    model = VATReturn
    template_name = 'finance/vatreturn_detail.html'
    context_object_name = 'vat_return'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'VAT Return: {self.object.return_number}'
        context['can_edit'] = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        ) and self.object.status == 'draft'
        context['can_post'] = context['can_edit'] and self.object.can_post
        context['can_reverse'] = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        ) and self.object.can_reverse
        return context


@login_required
def vatreturn_post(request, pk):
    """
    Post VAT Return - Creates journal entry to clear VAT control accounts.
    
    JOURNAL ENTRY (UAE FTA Compliant):
    Dr Output VAT Control        = Output VAT Amount
    Cr Input VAT Control         = Input VAT Amount
    Cr VAT Payable to FTA        = Net VAT (difference)
    
    This does NOT affect P&L or Corporate Tax calculations.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:vatreturn_list')
    
    vat_return = get_object_or_404(VATReturn, pk=pk)
    
    if not vat_return.can_post:
        messages.error(request, f'VAT Return {vat_return.return_number} cannot be posted. Status must be "draft".')
        return redirect('finance:vatreturn_detail', pk=pk)
    
    if request.method == 'POST':
        try:
            journal = vat_return.post(user=request.user)
            
            # Log audit entry
            from django.contrib.admin.models import LogEntry, CHANGE
            from django.contrib.contenttypes.models import ContentType
            LogEntry.objects.create(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(vat_return).pk,
                object_id=vat_return.pk,
                object_repr=str(vat_return),
                action_flag=CHANGE,
                change_message=f'Posted VAT Return. Journal: {journal.entry_number}. Period: {vat_return.period_start} to {vat_return.period_end}. Net VAT: {vat_return.net_vat}'
            )
            
            messages.success(
                request, 
                f'VAT Return {vat_return.return_number} posted successfully. '
                f'Journal Entry: {journal.entry_number}. '
                f'Net VAT {"Payable" if vat_return.net_vat > 0 else "Refund"}: AED {abs(vat_return.net_vat):,.2f}'
            )
        except Exception as e:
            messages.error(request, f'Error posting VAT Return: {str(e)}')
    
    return redirect('finance:vatreturn_detail', pk=pk)


@login_required
def vatreturn_reverse(request, pk):
    """
    Reverse VAT Return - Creates reversal journal entry.
    
    This:
    1. Creates exact reversal of the posting journal
    2. Unlocks the VAT period
    3. Sets status back to 'draft'
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:vatreturn_list')
    
    vat_return = get_object_or_404(VATReturn, pk=pk)
    
    if not vat_return.can_reverse:
        messages.error(request, f'VAT Return {vat_return.return_number} cannot be reversed. Status must be "filed".')
        return redirect('finance:vatreturn_detail', pk=pk)
    
    if request.method == 'POST':
        try:
            original_journal = vat_return.journal_entry
            reversal = vat_return.reverse(user=request.user)
            
            # Log audit entry
            from django.contrib.admin.models import LogEntry, CHANGE
            from django.contrib.contenttypes.models import ContentType
            LogEntry.objects.create(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(vat_return).pk,
                object_id=vat_return.pk,
                object_repr=str(vat_return),
                action_flag=CHANGE,
                change_message=f'Reversed VAT Return. Original Journal: {original_journal.entry_number}. Reversal Journal: {reversal.entry_number}. Period unlocked.'
            )
            
            messages.success(
                request, 
                f'VAT Return {vat_return.return_number} reversed successfully. '
                f'Reversal Journal: {reversal.entry_number}. '
                f'VAT period {vat_return.period_start} to {vat_return.period_end} is now unlocked.'
            )
        except Exception as e:
            messages.error(request, f'Error reversing VAT Return: {str(e)}')
    
    return redirect('finance:vatreturn_detail', pk=pk)


@login_required
def vatreturn_submit_to_fta(request, pk):
    """
    Submit VAT Return to FTA - Marks as submitted and prevents reversal.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:vatreturn_list')
    
    vat_return = get_object_or_404(VATReturn, pk=pk)
    
    if vat_return.status != 'filed':
        messages.error(request, f'VAT Return must be filed before submitting to FTA.')
        return redirect('finance:vatreturn_detail', pk=pk)
    
    if request.method == 'POST':
        from django.utils import timezone
        
        fta_reference = request.POST.get('fta_reference', '')
        
        vat_return.filed_date = timezone.now()
        vat_return.filed_by = request.user
        vat_return.fta_reference = fta_reference
        vat_return.save(update_fields=['filed_date', 'filed_by', 'fta_reference'])
        
        # Log audit entry
        from django.contrib.admin.models import LogEntry, CHANGE
        from django.contrib.contenttypes.models import ContentType
        LogEntry.objects.create(
            user_id=request.user.pk,
            content_type_id=ContentType.objects.get_for_model(vat_return).pk,
            object_id=vat_return.pk,
            object_repr=str(vat_return),
            action_flag=CHANGE,
            change_message=f'Submitted VAT Return to FTA. Reference: {fta_reference}. Period: {vat_return.period_start} to {vat_return.period_end}'
        )
        
        messages.success(request, f'VAT Return {vat_return.return_number} submitted to FTA.')
    
    return redirect('finance:vatreturn_detail', pk=pk)


@login_required
def vatreturn_create_from_preview(request):
    """
    Auto-create a VATReturn record from live transaction data.
    Reuses the same tax-code-driven calculation as the VAT report preview.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:vat_report')

    if request.method != 'POST':
        return redirect('finance:vat_report')

    from django.db import transaction as db_transaction
    from apps.sales.models import InvoiceItem
    from apps.purchase.models import VendorBillItem

    period_start_str = request.POST.get('period_start', '')
    period_end_str = request.POST.get('period_end', '')
    period_type = request.POST.get('period_type', 'quarterly')

    try:
        period_start = date.fromisoformat(period_start_str)
        period_end = date.fromisoformat(period_end_str)
    except (ValueError, TypeError):
        messages.error(request, 'Invalid period dates.')
        return redirect('finance:vat_report')

    if VATReturn.objects.filter(
        period_start=period_start,
        period_end=period_end,
    ).exclude(status='draft').exists():
        messages.error(request, 'A filed VAT Return already exists for this period.')
        return redirect('finance:vat_report')

    # Remove any existing draft for this exact period (allow re-creation)
    VATReturn.objects.filter(
        period_start=period_start,
        period_end=period_end,
        status='draft',
    ).delete()

    # --- Sales breakdown by tax_code.tax_type ---
    inv_items = InvoiceItem.objects.filter(
        invoice__status__in=['posted', 'sent', 'paid', 'partial'],
        invoice__invoice_date__gte=period_start,
        invoice__invoice_date__lte=period_end,
    ).select_related('tax_code')

    std_supplies = inv_items.filter(
        tax_code__tax_type='standard',
    ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

    std_vat = inv_items.filter(
        tax_code__tax_type='standard',
    ).aggregate(total=Coalesce(Sum('vat_amount'), Decimal('0.00')))['total']

    from apps.sales.credit_note_vat import credit_note_period_adjustments
    cn_supplies_reduction, cn_vat_reduction, _cn_audit = credit_note_period_adjustments(period_start, period_end)
    std_supplies = max(std_supplies - cn_supplies_reduction, Decimal('0.00'))
    std_vat = max(std_vat - cn_vat_reduction, Decimal('0.00'))

    zero_supplies = inv_items.filter(
        tax_code__tax_type='zero',
    ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

    exempt_supplies = inv_items.filter(
        tax_code__tax_type='exempt',
    ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

    # --- Purchases breakdown ---
    bill_items = VendorBillItem.objects.filter(
        bill__status__in=['posted', 'paid', 'partial'],
        bill__bill_date__gte=period_start,
        bill__bill_date__lte=period_end,
    ).select_related('tax_code')

    std_expenses = bill_items.filter(
        tax_code__tax_type='standard',
    ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

    from apps.purchase.debit_note_vat import debit_note_period_adjustments
    dn_expense_reduction, dn_vat_reduction, _dn_audit = debit_note_period_adjustments(period_start, period_end)
    std_expenses = max(std_expenses - dn_expense_reduction, Decimal('0.00'))

    # --- GL-based output/input VAT (authoritative for the journal) ---
    vat_payable_accounts = Account.objects.filter(
        account_type=AccountType.LIABILITY, is_active=True, name__icontains='vat'
    ).filter(Q(name__icontains='output') | Q(name__icontains='payable')).exclude(name__icontains='settlement')

    vat_recoverable_accounts = Account.objects.filter(
        account_type=AccountType.ASSET, is_active=True, name__icontains='vat'
    ).filter(Q(name__icontains='input') | Q(name__icontains='recoverable'))

    gl_output_vat = JournalEntryLine.objects.filter(
        account__in=vat_payable_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=period_start,
        journal_entry__date__lte=period_end,
    ).exclude(
        journal_entry__source_module__in=['vat', 'vat_return']
    ).aggregate(dr=Coalesce(Sum('debit'), Decimal('0.00')), cr=Coalesce(Sum('credit'), Decimal('0.00')))
    gl_output_vat = gl_output_vat['cr'] - gl_output_vat['dr']

    gl_input_vat = JournalEntryLine.objects.filter(
        account__in=vat_recoverable_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=period_start,
        journal_entry__date__lte=period_end,
    ).exclude(
        journal_entry__source_module__in=['vat', 'vat_return']
    ).aggregate(dr=Coalesce(Sum('debit'), Decimal('0.00')), cr=Coalesce(Sum('credit'), Decimal('0.00')))
    gl_input_vat = gl_input_vat['dr'] - gl_input_vat['cr']

    total_sales = std_supplies + zero_supplies + exempt_supplies
    total_purchases = std_expenses
    net_vat = gl_output_vat - gl_input_vat

    # FTA due date: 28th of month following quarter end
    due_date = date(period_end.year, period_end.month, 28) + timedelta(days=31)
    due_date = due_date.replace(day=28)

    with db_transaction.atomic():
        vat_return = VATReturn.objects.create(
            period_type=period_type,
            period_start=period_start,
            period_end=period_end,
            due_date=due_date,
            standard_rated_supplies=std_supplies,
            standard_rated_vat=std_vat,
            zero_rated_supplies=zero_supplies,
            exempt_supplies=exempt_supplies,
            output_vat=gl_output_vat,
            standard_rated_expenses=std_expenses,
            input_vat=gl_input_vat,
            total_sales=total_sales,
            total_purchases=total_purchases,
            net_vat=net_vat,
        )

    messages.success(
        request,
        f'VAT Return {vat_return.return_number} created for '
        f'{period_start.strftime("%d/%m/%Y")} - {period_end.strftime("%d/%m/%Y")}. '
        f'Net VAT: AED {net_vat:,.2f}. Review and Post when ready.'
    )
    return redirect('finance:vatreturn_detail', pk=vat_return.pk)


# ============ TAX RECONCILIATION BRIDGE ============

@login_required
def tax_reconciliation(request):
    """
    Audit-grade Tax Reconciliation Bridge Report (UAE compliant).

    Three reconciliation sections:
    1. Corporate Tax Bridge — GL Accounting Profit -> Taxable Income -> Tax Payable
    2. VAT Revenue Bridge  — GL Revenue vs InvoiceItem box totals
    3. VAT Liability Bridge — GL Output/Input VAT vs filed VATReturn values

    READ-ONLY: never modifies posted journals or filed returns.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    from apps.sales.models import InvoiceItem
    from apps.purchase.models import VendorBillItem
    from apps.purchase.debit_note_vat import debit_note_period_adjustments
    from apps.sales.credit_note_vat import credit_note_period_adjustments

    # ── Inputs ──────────────────────────────────────────────
    fiscal_years = FiscalYear.objects.filter(is_active=True).order_by('-start_date')
    fy_id = request.GET.get('fiscal_year')
    selected_fy = FiscalYear.objects.filter(pk=fy_id).first() if fy_id else fiscal_years.first()

    vat_returns = VATReturn.objects.filter(is_active=True).order_by('-period_start')
    vr_id = request.GET.get('vat_return')
    selected_vr = VATReturn.objects.filter(pk=vr_id).first() if vr_id else vat_returns.first()

    # ── PART 1: Corporate Tax Bridge ────────────────────────
    ct_bridge = None
    if selected_fy:
        fy_start = selected_fy.start_date
        fy_end = selected_fy.end_date

        income_accounts = Account.objects.filter(is_active=True, account_type=AccountType.INCOME)
        expense_accounts = Account.objects.filter(is_active=True, account_type=AccountType.EXPENSE)

        gl_income = JournalEntryLine.objects.filter(
            account__in=income_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=fy_start,
            journal_entry__date__lte=fy_end,
        ).aggregate(dr=Sum('debit'), cr=Sum('credit'))
        gl_revenue = (gl_income['cr'] or Decimal('0.00')) - (gl_income['dr'] or Decimal('0.00'))

        gl_exp = JournalEntryLine.objects.filter(
            account__in=expense_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=fy_start,
            journal_entry__date__lte=fy_end,
        ).aggregate(dr=Sum('debit'), cr=Sum('credit'))
        gl_expenses = (gl_exp['dr'] or Decimal('0.00')) - (gl_exp['cr'] or Decimal('0.00'))

        gl_profit = gl_revenue - gl_expenses

        # Pull stored CT computation
        ct_comp = CorporateTaxComputation.objects.filter(
            fiscal_year=selected_fy, is_active=True
        ).first()

        add_backs = ct_comp.non_deductible_expenses if ct_comp else Decimal('0.00')
        exempt_income = ct_comp.exempt_income if ct_comp else Decimal('0.00')
        other_adj = ct_comp.other_adjustments if ct_comp else Decimal('0.00')

        taxable_income = gl_profit + add_backs - exempt_income + other_adj
        threshold = Decimal('375000.00')
        above_threshold = max(taxable_income - threshold, Decimal('0.00'))
        computed_tax = (above_threshold * Decimal('9') / Decimal('100')).quantize(Decimal('0.01'))

        stored_tax = ct_comp.tax_payable if ct_comp else None
        ct_match = stored_tax is not None and stored_tax == computed_tax

        ct_bridge = {
            'gl_revenue': gl_revenue,
            'gl_expenses': gl_expenses,
            'gl_profit': gl_profit,
            'add_backs': add_backs,
            'exempt_income': exempt_income,
            'other_adj': other_adj,
            'taxable_income': taxable_income,
            'threshold': threshold,
            'above_threshold': above_threshold,
            'computed_tax': computed_tax,
            'stored_tax': stored_tax,
            'ct_match': ct_match,
            'ct_comp': ct_comp,
        }

    # ── PART 2 & 3: VAT Bridges ────────────────────────────
    vat_revenue_bridge = None
    vat_liability_bridge = None
    debit_note_audit = []
    credit_note_audit = []

    if selected_vr:
        ps = selected_vr.period_start
        pe = selected_vr.period_end

        # --- 2A: Revenue Reconciliation ---
        # GL revenue for the period
        income_accounts = Account.objects.filter(is_active=True, account_type=AccountType.INCOME)
        gl_rev_agg = JournalEntryLine.objects.filter(
            account__in=income_accounts,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=ps,
            journal_entry__date__lte=pe,
        ).aggregate(dr=Sum('debit'), cr=Sum('credit'))
        gl_period_revenue = (gl_rev_agg['cr'] or Decimal('0.00')) - (gl_rev_agg['dr'] or Decimal('0.00'))

        # InvoiceItem breakdown by tax_code.tax_type
        # Include all valid invoice statuses — paid/partial invoices still count for VAT
        inv_items = InvoiceItem.objects.filter(
            invoice__status__in=['posted', 'sent', 'paid', 'partial'],
            invoice__invoice_date__gte=ps,
            invoice__invoice_date__lte=pe,
        ).select_related('tax_code')

        box1 = inv_items.filter(tax_code__tax_type='standard').aggregate(
            total=Coalesce(Sum('total'), Decimal('0.00')))['total']
        box3 = inv_items.filter(tax_code__tax_type='zero').aggregate(
            total=Coalesce(Sum('total'), Decimal('0.00')))['total']
        box4 = inv_items.filter(tax_code__tax_type='exempt').aggregate(
            total=Coalesce(Sum('total'), Decimal('0.00')))['total']
        oos = inv_items.filter(
            Q(tax_code__tax_type='out_of_scope') | Q(tax_code__isnull=True)
        ).aggregate(total=Coalesce(Sum('total'), Decimal('0.00')))['total']

        box_total = box1 + box3 + box4 + oos
        rev_diff = gl_period_revenue - box_total
        rev_match = rev_diff == Decimal('0.00')

        vat_revenue_bridge = {
            'gl_revenue': gl_period_revenue,
            'box1': box1,
            'box3': box3,
            'box4': box4,
            'out_of_scope': oos,
            'box_total': box_total,
            'difference': rev_diff,
            'match': rev_match,
        }

        # --- 2B & 2C: VAT Liability Reconciliation ---
        # GL balances for Output VAT and Input VAT accounts
        output_vat_account = AccountMapping.require_account('vat_output')
        input_vat_account = AccountMapping.require_account('vat_input')

        gl_output_balance = Decimal('0.00')
        gl_input_balance = Decimal('0.00')

        if output_vat_account:
            gl_output_balance = output_vat_account.balance
        if input_vat_account:
            gl_input_balance = input_vat_account.balance

        # Filed return values
        vr_output = selected_vr.output_vat
        vr_input = selected_vr.input_vat
        vr_net = selected_vr.net_vat
        is_settled = selected_vr.status in ('filed', 'locked')

        # After settlement journal, Output/Input VAT GL should be 0
        if is_settled:
            output_expected = Decimal('0.00')
            input_expected = Decimal('0.00')
        else:
            output_expected = vr_output
            input_expected = vr_input

        output_diff = gl_output_balance - output_expected
        input_diff = gl_input_balance - input_expected
        output_match = output_diff == Decimal('0.00')
        input_match = input_diff == Decimal('0.00')

        vat_payable_account = AccountMapping.require_account('vat_payable')
        gl_vat_payable = vat_payable_account.balance if vat_payable_account else Decimal('0.00')
        payable_expected = vr_net if is_settled else Decimal('0.00')
        payable_diff = gl_vat_payable - payable_expected
        payable_match = payable_diff == Decimal('0.00')

        vat_liability_bridge = {
            'output_vat_account': output_vat_account,
            'input_vat_account': input_vat_account,
            'vat_payable_account': vat_payable_account,
            'gl_output': gl_output_balance,
            'gl_input': gl_input_balance,
            'gl_vat_payable': gl_vat_payable,
            'vr_output': vr_output,
            'vr_input': vr_input,
            'vr_net': vr_net,
            'is_settled': is_settled,
            'output_expected': output_expected,
            'input_expected': input_expected,
            'payable_expected': payable_expected,
            'output_diff': output_diff,
            'input_diff': input_diff,
            'payable_diff': payable_diff,
            'output_match': output_match,
            'input_match': input_match,
            'payable_match': payable_match,
        }

        _, _, debit_note_audit = debit_note_period_adjustments(ps, pe)
        _, _, credit_note_audit = credit_note_period_adjustments(ps, pe)

    # ── Excel export ────────────────────────────────────────
    if request.GET.get('format') == 'excel':
        from .excel_exports import export_tax_reconciliation
        return export_tax_reconciliation(ct_bridge, vat_revenue_bridge, vat_liability_bridge,
                                         selected_fy, selected_vr)

    return render(request, 'finance/tax_reconciliation.html', {
        'title': 'Tax Reconciliation Bridge',
        'fiscal_years': fiscal_years,
        'selected_fy': selected_fy,
        'vat_returns': vat_returns,
        'selected_vr': selected_vr,
        'ct_bridge': ct_bridge,
        'vat_revenue_bridge': vat_revenue_bridge,
        'vat_liability_bridge': vat_liability_bridge,
        'debit_note_audit': debit_note_audit,
        'credit_note_audit': credit_note_audit,
    })


# ============ ADDITIONAL REPORTS ============

# ============ CASH FLOW CLASSIFICATION HELPERS (IAS 7) ============

# account_category values that map to Investing
_CF_INVESTING_CATEGORIES = frozenset({
    'fixed_furniture', 'fixed_it', 'fixed_vehicles', 'fixed_other',
    'accum_depreciation', 'intangible',
})

# account_category values that map to Financing
_CF_FINANCING_CATEGORIES = frozenset({
    'capital', 'reserves', 'retained_earnings',
    'long_term_liabilities',
})

# Name sub-strings that signal Investing
_CF_INVESTING_KEYWORDS = (
    'fixed asset', 'furniture', 'equipment', 'vehicle', 'machinery',
    'building', 'land', 'intangible', 'capital work', 'cwip',
    'investment', 'property plant', 'accumulated depreciation',
)

# Name sub-strings that signal Financing
_CF_FINANCING_KEYWORDS = (
    'loan', 'borrowing', 'mortgage', 'finance lease',
    'share capital', 'capital account', 'owner equity',
    'drawing', 'dividend', 'partner capital', 'owner contribution',
    'long term', 'long-term', 'term loan',
)


def _classify_account_for_cash_flow(account):
    """
    Classify a GL account for cash flow purposes (IAS 7).

    Priority order:
      1. Explicit ``cash_flow_classification`` on the account (if not 'auto')
      2. ``account_category`` mapping
      3. ``account_type`` (equity → financing; income/expense → operating)
      4. Name-keyword heuristics
      5. Account-code pattern (14xx → investing)
      6. Default → operating
    """
    explicit = getattr(account, 'cash_flow_classification', 'auto') or 'auto'
    if explicit != 'auto':
        return explicit  # 'operating', 'investing', 'financing', or 'excluded'

    cat = getattr(account, 'account_category', '') or ''
    atype = account.account_type
    name_lower = account.name.lower()
    code = account.code

    if cat in _CF_INVESTING_CATEGORIES:
        return 'investing'
    if cat in _CF_FINANCING_CATEGORIES:
        return 'financing'

    if atype == AccountType.EQUITY:
        return 'financing'
    if atype in (AccountType.INCOME, AccountType.EXPENSE):
        return 'operating'

    if any(kw in name_lower for kw in _CF_INVESTING_KEYWORDS):
        return 'investing'
    if any(kw in name_lower for kw in _CF_FINANCING_KEYWORDS):
        return 'financing'

    if atype == AccountType.ASSET and code.startswith('14'):
        return 'investing'

    return 'operating'


def _cash_flow_category_label(classification, account, amount, source_module):
    """Return a human-readable category label for the cash flow line item."""
    name = account.name.lower()
    atype = account.account_type
    is_inflow = amount > 0

    if classification == 'investing':
        if 'accumulated depreciation' in name:
            return 'Disposal of fixed assets'
        if 'intangible' in name:
            return 'Purchase of intangible assets' if not is_inflow else 'Sale of intangible assets'
        if 'investment' in name:
            return 'Investment activity'
        return 'Purchase of fixed assets' if not is_inflow else 'Sale of fixed assets'

    if classification == 'financing':
        if atype == AccountType.EQUITY:
            if 'drawing' in name or 'withdrawal' in name:
                return 'Owner drawings / withdrawals'
            if 'dividend' in name:
                return 'Dividends paid'
            if 'retained' in name:
                return 'Retained earnings adjustment'
            return 'Capital contributed by owners' if is_inflow else 'Capital withdrawn'
        if 'loan' in name or 'borrowing' in name or 'mortgage' in name:
            return 'Proceeds from loans' if is_inflow else 'Loan repayments'
        return 'Other financing activity'

    # Operating
    if atype == AccountType.INCOME:
        return 'Cash received from customers'
    if atype == AccountType.EXPENSE:
        if 'salary' in name or 'wage' in name or 'payroll' in name:
            return 'Cash paid to employees'
        if 'rent' in name:
            return 'Cash paid for rent'
        if 'utility' in name or 'electric' in name or 'internet' in name:
            return 'Cash paid for utilities'
        if 'bank charge' in name:
            return 'Bank charges paid'
        return 'Cash paid for operating expenses'
    if 'receivable' in name or 'debtor' in name:
        return 'Cash received from customers'
    if 'payable' in name or 'creditor' in name or 'accrued' in name:
        if 'vat' in name or 'tax' in name:
            return 'VAT/Tax paid'
        if 'salary' in name or 'employee' in name:
            return 'Cash paid to employees'
        return 'Cash paid to suppliers'
    if 'vat' in name or 'tax' in name:
        return 'VAT/Tax paid' if not is_inflow else 'Tax refund received'
    if 'inventory' in name or 'stock' in name:
        return 'Cash paid for inventory'
    return 'Other operating cash flow'


@login_required
def cash_flow(request):
    """
    Cash Flow Statement - DIRECT METHOD (IFRS/UAE Compliant)

    CRITICAL ACCOUNTING RULES:
    - Shows ONLY actual cash/bank movements
    - EXCLUDES: Ledger balances, AR/AP balances, Depreciation, Provisions, PDC (until cleared)
    - Source: Journal entries that HIT cash/bank accounts from actual transactions

    Classification is determined by the COUNTER-ACCOUNT (the non-cash side):
    A. OPERATING: Revenue, Expense, AR, AP, VAT, working capital
    B. INVESTING: Fixed Assets, Intangibles, Investments, Accum Depreciation
    C. FINANCING: Equity, Loans, Drawings, Dividends, Long-term Liabilities
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    start_date_str = request.GET.get('start_date', date(date.today().year, 1, 1).isoformat())
    end_date_str = request.GET.get('end_date', date.today().isoformat())
    bank_filter = request.GET.get('bank', '')
    
    try:
        start_date = date.fromisoformat(start_date_str)
        end_date = date.fromisoformat(end_date_str)
    except ValueError:
        start_date = date(date.today().year, 1, 1)
        end_date = date.today()
    
    # ========================================
    # IDENTIFY CASH & CASH EQUIVALENTS (IFRS IAS 7 Compliant)
    # 
    # IMPORTANT: For Cash Flow to reconcile with Balance Sheet,
    # we MUST include the same accounts in both.
    # 
    # Cash & Cash Equivalents include:
    # - Cash on hand
    # - Bank current accounts
    # - Bank savings accounts
    # - Fixed Deposits (treated as cash equivalents for consistency)
    # 
    # NOTE: Per strict IFRS, Fixed Deposits with maturity > 3 months
    # should be classified as investments. However, for Balance Sheet
    # reconciliation, we include them here.
    # ========================================
    cash_bank_accounts = Account.objects.filter(
        is_active=True,
        is_cash_account=True
        # REMOVED: is_fixed_deposit=False - Now including FDs for BS reconciliation
    ).order_by('code')
    
    # Fallback if no accounts marked as cash accounts
    if not cash_bank_accounts.exists():
        cash_bank_accounts = Account.objects.filter(
            is_active=True,
            account_type=AccountType.ASSET,
        ).filter(
            Q(name__icontains='bank') |
            Q(name__icontains='cash in hand') |
            Q(name__icontains='petty cash') |
            Q(name__icontains='fixed deposit') |  # INCLUDE FD for BS reconciliation
            Q(account_category='cash_bank')
        ).exclude(
            Q(name__icontains='receivable') |
            Q(name__icontains='pdc')  # Exclude PDC Receivable
        ).order_by('code')
    
    if bank_filter:
        cash_bank_accounts = cash_bank_accounts.filter(pk=bank_filter)
    
    cash_account_ids = list(cash_bank_accounts.values_list('id', flat=True))
    
    # ========================================
    # OPENING CASH BALANCE
    # IFRS FIX: Include ALL Cash & Cash Equivalents (including Fixed Deposits)
    # 
    # IMPORTANT: Opening balance includes:
    # 1. Account's opening_balance field
    # 2. All transactions BEFORE start_date
    # 3. Opening balance entries dated ON start_date (these are positions, not activities)
    # ========================================
    opening_cash = Decimal('0.00')
    opening_cash_detail = []  # For validation
    
    # Opening balance entry identifiers (source modules that represent opening positions)
    OPENING_BALANCE_SOURCES = ['opening_balance', 'system_opening', 'system']
    
    for acc in cash_bank_accounts:
        # IFRS FIX: Include Fixed Deposits for Balance Sheet reconciliation
        # Previously excluded FDs, but this caused mismatch with Balance Sheet
        # Now including all cash_bank_accounts (including FDs) for consistency
            
        acc_opening = acc.opening_balance or Decimal('0.00')
        
        # Add all transactions BEFORE start_date
        pre_period = JournalEntryLine.objects.filter(
            account=acc,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lt=start_date
        ).aggregate(
            total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
            total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        acc_opening += pre_period['total_debit'] - pre_period['total_credit']
        
        # CRITICAL FIX: Also include opening balance entries dated ON start_date
        # These are opening positions, NOT cash flow activities
        opening_entries_on_start = JournalEntryLine.objects.filter(
            account=acc,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date=start_date
        ).filter(
            Q(journal_entry__source_module__in=OPENING_BALANCE_SOURCES) |
            Q(journal_entry__entry_type='opening') |
            Q(journal_entry__entry_type='opening_balance') |  # Added: check for 'opening_balance' type
            Q(journal_entry__description__icontains='opening balance') |  # Added: check description
            Q(journal_entry__reference__icontains='OPENING BALANCE') |
            Q(journal_entry__reference__istartswith='OB-')
        ).aggregate(
            total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
            total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        acc_opening += opening_entries_on_start['total_debit'] - opening_entries_on_start['total_credit']
        
        opening_cash += acc_opening
        opening_cash_detail.append({'account': acc.name, 'balance': acc_opening})
    
    # ========================================
    # CLOSING CASH BALANCE
    # IFRS FIX: Include ALL Cash & Cash Equivalents (including Fixed Deposits)
    # This ensures Cash Flow closing matches Balance Sheet cash total
    # ========================================
    closing_cash = Decimal('0.00')
    closing_cash_detail = []  # For reconciliation validation
    for acc in cash_bank_accounts:
        # IFRS FIX: Include Fixed Deposits for Balance Sheet reconciliation
        # Previously excluded FDs, now including for consistency
            
        acc_balance = acc.opening_balance or Decimal('0.00')
        period_totals = JournalEntryLine.objects.filter(
            account=acc,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lte=end_date
        ).aggregate(
            total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
            total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        acc_balance += period_totals['total_debit'] - period_totals['total_credit']
        closing_cash += acc_balance
        closing_cash_detail.append({'account': acc.name, 'balance': acc_balance})
    
    # ========================================
    # VALID SOURCE MODULES FOR CASH FLOW
    # (Only actual cash movements)
    # ========================================
    VALID_CASH_SOURCES = [
        'payment', 'sales', 'purchase', 'bank_transfer', 'payroll', 
        'expense_claim', 'petty_cash', 'manual', 'pdc',
        'property', 'project', 'inventory', 'fixed_asset',
    ]
    
    # Excluded sources (non-cash entries)
    EXCLUDED_SOURCES = [
        'opening_balance', 'reversal', 'adjustment', 'depreciation',
        'provision', 'accrual', 'corporate_tax', 'vat', 'year_end',
        'system', 'system_opening',  # Add system-generated entries
    ]
    
    # ========================================
    # GET CASH MOVEMENTS (Direct Method)
    # CRITICAL: EXCLUDE ALL OPENING BALANCE ENTRIES
    # Opening balances are POSITIONS, not TRANSACTIONS
    # ========================================
    
    # Get journals that:
    # 1. Have a line hitting cash/bank account
    # 2. Are posted
    # 3. Are within date range
    # 4. Are NOT from excluded sources
    # 5. Are NOT opening balance entries (by reference, type, or description)
    
    cash_journal_lines = JournalEntryLine.objects.filter(
        account_id__in=cash_account_ids,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=start_date,
        journal_entry__date__lte=end_date
    ).exclude(
        journal_entry__source_module__in=EXCLUDED_SOURCES
    ).exclude(
        # Exclude journals that are only accrual/depreciation related
        journal_entry__entry_type__in=['adjusting', 'closing', 'opening', 'opening_balance']  # Include 'opening_balance'
    ).exclude(
        # CRITICAL: Exclude opening balance by reference patterns
        journal_entry__reference__icontains='OPENING BALANCE'
    ).exclude(
        journal_entry__reference__istartswith='OB-'
    ).exclude(
        # Exclude opening balance by description
        journal_entry__description__icontains='Opening Balance'
    ).exclude(
        # Exclude system-generated opening entries
        journal_entry__is_system_generated=True,
        journal_entry__entry_type='opening'
    ).select_related('journal_entry', 'account').order_by('journal_entry__date')
    
    # Process cash movements
    operating_items = []
    investing_items = []
    financing_items = []
    
    operating_total = Decimal('0.00')
    investing_total = Decimal('0.00')
    financing_total = Decimal('0.00')
    
    processed_journals = set()
    
    for cash_line in cash_journal_lines:
        journal = cash_line.journal_entry

        if journal.pk in processed_journals:
            continue
        processed_journals.add(journal.pk)

        # Net cash movement (Debit = Cash In, Credit = Cash Out for asset accounts)
        journal_cash_movement = Decimal('0.00')
        for line in journal.lines.filter(account_id__in=cash_account_ids):
            journal_cash_movement += line.debit - line.credit

        if journal_cash_movement == 0:
            continue

        # Counter-party accounts (non-cash side of the journal)
        counter_lines = list(journal.lines.exclude(account_id__in=cash_account_ids))

        if not counter_lines:
            # All lines hit cash accounts → internal cash transfer
            # Handle Fixed Deposit movements (cash ↔ FD = Investing per IAS 7)
            fd_lines = journal.lines.filter(account__is_fixed_deposit=True)
            non_fd_cash_lines = journal.lines.filter(
                account_id__in=cash_account_ids
            ).exclude(account__is_fixed_deposit=True)

            if fd_lines.exists() and non_fd_cash_lines.exists():
                fd_movement = Decimal('0.00')
                for fd_line in fd_lines:
                    fd_movement += fd_line.credit - fd_line.debit
                if fd_movement != 0:
                    fd_account = fd_lines.first().account
                    item = {
                        'date': journal.date,
                        'reference': journal.reference or journal.entry_number,
                        'description': journal.description or (
                            f"Fixed Deposit {'withdrawal' if fd_movement > 0 else 'placement'}"
                        ),
                        'counter_account': f"{fd_account.code} - {fd_account.name}",
                        'counter_account_type': 'asset',
                        'amount': fd_movement,
                        'journal_id': journal.pk,
                        'source_module': journal.source_module,
                        'is_inflow': fd_movement > 0,
                        'category': (
                            'Fixed deposit withdrawal'
                            if fd_movement > 0
                            else 'Fixed deposit placement'
                        ),
                    }
                    investing_items.append(item)
                    investing_total += fd_movement
            # Skip other cash-to-cash transfers (petty cash replenishment, etc.)
            continue

        # ========================================
        # DOMINANT COUNTER-ACCOUNT SELECTION
        # For multi-line journals (e.g. Dr Asset + Dr VAT / Cr Bank)
        # classify by the line with the LARGEST absolute amount.
        # ========================================
        dominant_line = max(counter_lines, key=lambda cl: abs(cl.debit - cl.credit))
        counter_account = dominant_line.account

        # Skip stale opening-balance entries that slipped past the query filter
        ref_lower = (journal.reference or '').lower()
        desc_lower = (journal.description or '').lower()
        if 'opening' in ref_lower or 'opening' in desc_lower or ref_lower.startswith('ob-'):
            continue

        # Classify the counter-account
        classification = _classify_account_for_cash_flow(counter_account)

        if classification == 'excluded':
            continue

        category = _cash_flow_category_label(
            classification, counter_account, journal_cash_movement, journal.source_module
        )

        item = {
            'date': journal.date,
            'reference': journal.reference or journal.entry_number,
            'description': (
                journal.description
                or dominant_line.description
                or counter_account.name
            ),
            'counter_account': f"{counter_account.code} - {counter_account.name}",
            'counter_account_type': counter_account.account_type,
            'amount': journal_cash_movement,
            'journal_id': journal.pk,
            'source_module': journal.source_module,
            'is_inflow': journal_cash_movement > 0,
            'category': category,
        }

        if classification == 'operating':
            operating_items.append(item)
            operating_total += journal_cash_movement
        elif classification == 'investing':
            investing_items.append(item)
            investing_total += journal_cash_movement
        elif classification == 'financing':
            financing_items.append(item)
            financing_total += journal_cash_movement
    
    # ========================================
    # CALCULATE EXCLUDED ADJUSTMENTS
    # (Reversals, corrections that hit cash but are NOT activities)
    # 
    # IMPORTANT: Exclude opening balance entries as they're included in opening_cash
    # ========================================
    excluded_adjustment_lines = JournalEntryLine.objects.filter(
        account_id__in=cash_account_ids,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=start_date,
        journal_entry__date__lte=end_date
    ).filter(
        Q(journal_entry__source_module__in=EXCLUDED_SOURCES) |
        Q(journal_entry__entry_type__in=['adjusting', 'closing'])
    ).exclude(
        # Don't count opening balance entries (they're part of opening balance, not period activity)
        journal_entry__entry_type='opening'
    ).exclude(
        journal_entry__source_module__in=OPENING_BALANCE_SOURCES
    ).exclude(
        journal_entry__reference__icontains='OPENING BALANCE'
    ).exclude(
        journal_entry__reference__istartswith='OB-'
    ).select_related('journal_entry', 'account')
    
    excluded_adjustments = Decimal('0.00')
    excluded_adjustment_details = []  # For transparency in reporting
    excluded_journals_processed = set()
    for line in excluded_adjustment_lines:
        j = line.journal_entry
        if j.pk not in excluded_journals_processed:
            excluded_journals_processed.add(j.pk)
            journal_adjustment = Decimal('0.00')
            for cash_line in j.lines.filter(account_id__in=cash_account_ids):
                journal_adjustment += cash_line.debit - cash_line.credit
            if journal_adjustment != Decimal('0.00'):
                excluded_adjustments += journal_adjustment
                excluded_adjustment_details.append({
                    'reference': j.reference,
                    'description': j.description,
                    'date': j.date,
                    'amount': journal_adjustment,
                    'source_module': j.source_module,
                })
    
    # ========================================
    # VALIDATION: Opening + Net Change + Adjustments = Closing
    # ========================================
    net_change = operating_total + investing_total + financing_total
    calculated_closing = opening_cash + net_change + excluded_adjustments
    validation_ok = abs(calculated_closing - closing_cash) < Decimal('0.01')
    validation_difference = closing_cash - calculated_closing
    
    # ========================================
    # GROUP BY CATEGORY FOR DISPLAY
    # ========================================
    def group_by_category(items):
        grouped = {}
        for item in items:
            key = item.get('category', 'Other')
            if key not in grouped:
                grouped[key] = {'category': key, 'items': [], 'total': Decimal('0.00')}
            grouped[key]['items'].append(item)
            grouped[key]['total'] += item['amount']
        return grouped
    
    operating_grouped = group_by_category(operating_items)
    investing_grouped = group_by_category(investing_items)
    financing_grouped = group_by_category(financing_items)
    
    # Prepare summary for export
    operating_summary = [
        {'description': data['category'], 'amount': data['total']} 
        for data in operating_grouped.values()
    ]
    investing_summary = [
        {'description': data['category'], 'amount': data['total']} 
        for data in investing_grouped.values()
    ]
    financing_summary = [
        {'description': data['category'], 'amount': data['total']} 
        for data in financing_grouped.values()
    ]
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_cash_flow
        return export_cash_flow(
            operating=operating_summary, 
            investing=investing_summary, 
            financing=financing_summary, 
            start_date=start_date_str, 
            end_date=end_date_str,
            opening_balance=opening_cash,
            closing_balance=closing_cash,
            opening_detail=opening_cash_detail,
            closing_detail=closing_cash_detail,
            excluded_adjustments=excluded_adjustments
        )
    
    # Get all cash accounts for filter dropdown (include Fixed Deposits for consistency)
    all_cash_bank_accounts = Account.objects.filter(
        is_active=True,
    ).filter(
        Q(is_cash_account=True) |
        Q(name__icontains='bank') |
        Q(name__icontains='cash in hand') |
        Q(name__icontains='fixed deposit') |  # INCLUDE Fixed Deposits for BS reconciliation
        Q(account_category='cash_bank')
    ).exclude(
        Q(name__icontains='receivable') |
        Q(name__icontains='pdc')
    ).order_by('code')
    
    return render(request, 'finance/cash_flow.html', {
        'title': 'Cash Flow Statement - Direct Method (IFRS)',
        'opening_cash': opening_cash,
        'closing_cash': closing_cash,
        'calculated_closing': calculated_closing,
        'operating_total': operating_total,
        'investing_total': investing_total,
        'financing_total': financing_total,
        'net_change': net_change,
        'operating_grouped': operating_grouped,
        'investing_grouped': investing_grouped,
        'financing_grouped': financing_grouped,
        'operating_items': operating_items,
        'investing_items': investing_items,
        'financing_items': financing_items,
        'start_date': start_date_str,
        'end_date': end_date_str,
        'bank_filter': bank_filter,
        'cash_bank_accounts': all_cash_bank_accounts,
        'validation_ok': validation_ok,
        'validation_difference': validation_difference,
        # Audit details for reconciliation
        'opening_cash_detail': opening_cash_detail,
        'closing_cash_detail': closing_cash_detail,
        'excluded_adjustments': excluded_adjustments,
        'excluded_adjustment_details': excluded_adjustment_details,
    })


@login_required
def advances_report(request):
    """
    Advances report (Finance → Reports → Advances).

    Two tabs — customer and vendor — listing every recorded advance with the
    amount, date, who recorded it, the project it relates to, and whether it has
    been converted (applied) to an invoice/bill, including links to those
    documents. Unapplied customer advances are the ones that risk double VAT if
    a separate invoice is later raised without applying the advance, so they are
    flagged here.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    from apps.advances.models import CustomerAdvance, VendorAdvance

    tab = request.GET.get('tab', 'customer')
    if tab not in ('customer', 'vendor'):
        tab = 'customer'

    rows = []
    totals = {
        'amount': Decimal('0.00'), 'vat': Decimal('0.00'), 'total': Decimal('0.00'),
        'applied': Decimal('0.00'), 'balance': Decimal('0.00'),
    }

    if tab == 'customer':
        qs = (
            CustomerAdvance.objects.filter(is_active=True)
            .select_related('customer', 'project', 'created_by')
            .prefetch_related('applications__invoice')
            .order_by('-date', '-id')
        )
        for adv in qs:
            links = [
                {
                    'number': app.invoice.invoice_number if app.invoice else '(deleted)',
                    'pk': app.invoice_id,
                    'amount': app.amount_applied,
                    'url_name': 'sales:invoice_detail',
                }
                for app in adv.applications.all() if app.is_active
            ]
            party = getattr(adv.customer, 'display_name', None) or adv.customer.name
            rows.append({
                'number': adv.advance_number,
                'detail_url': reverse('advances:customer_advance_detail', args=[adv.pk]),
                'date': adv.date,
                'party': party,
                'party_url': reverse('advances:customer_advance_tab', args=[adv.customer_id]),
                'project': adv.project,
                'amount': adv.amount,
                'vat': adv.vat_amount,
                'total': adv.total_amount,
                'applied': adv.applied_amount,
                'balance': adv.balance,
                'status': adv.get_status_display(),
                'posted': adv.status == 'posted',
                'reversed': adv.status == 'reversed',
                'reverse_url': reverse('advances:customer_advance_reverse', args=[adv.pk]),
                'created_by': adv.created_by,
                'links': links,
                'converted': adv.applied_amount > 0,
                'fully_applied': adv.balance <= 0 and adv.applied_amount > 0,
            })
            totals['amount'] += adv.amount
            totals['vat'] += adv.vat_amount
            totals['total'] += adv.total_amount
            totals['applied'] += adv.applied_amount
            totals['balance'] += adv.balance
    else:
        qs = (
            VendorAdvance.objects.filter(is_active=True)
            .select_related('vendor', 'created_by')
            .prefetch_related('applications__bill')
            .order_by('-date', '-id')
        )
        for adv in qs:
            links = [
                {
                    'number': app.bill.bill_number if app.bill else '(deleted)',
                    'pk': app.bill_id,
                    'amount': app.amount_applied,
                    'url_name': 'purchase:bill_detail',
                }
                for app in adv.applications.all() if app.is_active
            ]
            rows.append({
                'number': adv.advance_number,
                'detail_url': reverse('advances:vendor_advance_detail', args=[adv.pk]),
                'date': adv.date,
                'party': adv.vendor.name,
                'party_url': reverse('advances:vendor_detail', args=[adv.vendor_id]),
                'project': None,
                'amount': adv.amount,
                'vat': adv.vat_amount,
                'total': adv.total_amount,
                'applied': adv.applied_amount,
                'balance': adv.balance,
                'status': adv.get_status_display(),
                'posted': adv.status == 'posted',
                'reversed': adv.status == 'reversed',
                'reverse_url': reverse('advances:vendor_advance_reverse', args=[adv.pk]),
                'created_by': adv.created_by,
                'links': links,
                'converted': adv.applied_amount > 0,
                'fully_applied': adv.balance <= 0 and adv.applied_amount > 0,
            })
            totals['amount'] += adv.amount
            totals['vat'] += adv.vat_amount
            totals['total'] += adv.total_amount
            totals['applied'] += adv.applied_amount
            totals['balance'] += adv.balance

    context = {
        'title': 'Advances Report',
        'tab': tab,
        'rows': rows,
        'totals': totals,
        'is_customer': tab == 'customer',
    }
    return render(request, 'finance/advances_report.html', context)


@login_required
def ar_aging(request):
    """
    Accounts Receivable Aging Report.
    SINGLE SOURCE OF TRUTH: Reads only from JournalEntryLine (AR account).
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Support date filter
    as_of_date_str = request.GET.get('date', '')
    if as_of_date_str:
        try:
            today = date.fromisoformat(as_of_date_str)
        except ValueError:
            today = date.today()
    else:
        today = date.today()
    
    # AR control account(s) from Account Mapping; legacy 12xx code pattern as fallback
    ar_accounts = AccountMapping.control_accounts(AccountMapping.AR_CONTROL_TYPES)
    if not ar_accounts.exists():
        ar_accounts = Account.objects.filter(
            code__startswith='12', account_type=AccountType.ASSET, is_active=True
        )
    
    if not ar_accounts.exists():
        messages.warning(request, 'Accounts Receivable account not found in Chart of Accounts.')
        return render(request, 'finance/ar_aging.html', {
            'title': 'Accounts Receivable Aging',
            'aging_data': {'current': [], '1_30': [], '31_60': [], '61_90': [], 'over_90': []},
            'totals': {'current': Decimal('0.00'), '1_30': Decimal('0.00'), '31_60': Decimal('0.00'), '61_90': Decimal('0.00'), 'over_90': Decimal('0.00')},
            'grand_total': Decimal('0.00'),
            'as_of_date': today,
        })
    
    ar_lines = JournalEntryLine.objects.filter(
        account__in=ar_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__lte=today,
        debit__gt=0,
    ).select_related('journal_entry').order_by('journal_entry__date')
    
    aging_data = {
        'current': [],
        '1_30': [],
        '31_60': [],
        '61_90': [],
        'over_90': [],
    }
    
    totals = {
        'current': Decimal('0.00'),
        '1_30': Decimal('0.00'),
        '31_60': Decimal('0.00'),
        '61_90': Decimal('0.00'),
        'over_90': Decimal('0.00'),
    }
    
    invoice_balances = {}
    for line in ar_lines:
        ref = line.journal_entry.reference
        if ref not in invoice_balances:
            invoice_balances[ref] = {
                'date': line.journal_entry.date,
                'reference': ref,
                'description': line.description or line.journal_entry.description,
                'debit': Decimal('0.00'),
                'credit': Decimal('0.00'),
            }
        invoice_balances[ref]['debit'] += line.debit
    
    # Match AR credits to invoices: first by reference, then FIFO for unmatched
    ar_credits = JournalEntryLine.objects.filter(
        account__in=ar_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__lte=today,
        credit__gt=0,
    ).select_related('journal_entry')
    
    unmatched_credits = Decimal('0.00')
    for line in ar_credits:
        ref = line.journal_entry.reference
        if ref in invoice_balances:
            invoice_balances[ref]['credit'] += line.credit
        else:
            unmatched_credits += line.credit
    
    # FIFO allocation: apply unmatched credits to oldest outstanding invoices
    if unmatched_credits > 0:
        sorted_refs = sorted(invoice_balances.keys(),
                             key=lambda r: invoice_balances[r]['date'])
        remaining = unmatched_credits
        for ref in sorted_refs:
            if remaining <= 0:
                break
            data = invoice_balances[ref]
            outstanding = data['debit'] - data['credit']
            if outstanding <= 0:
                continue
            apply = min(remaining, outstanding)
            data['credit'] += apply
            remaining -= apply
    
    for ref, data in invoice_balances.items():
        outstanding = data['debit'] - data['credit']
        if outstanding <= 0:
            continue
        
        days_old = (today - data['date']).days
        
        item_data = {
            'reference': ref,
            'description': data['description'],
            'date': data['date'],
            'total': data['debit'],
            'paid': data['credit'],
            'outstanding': outstanding,
            'days_old': days_old,
        }
        
        if days_old <= 30:
            aging_data['current'].append(item_data)
            totals['current'] += outstanding
        elif days_old <= 60:
            aging_data['1_30'].append(item_data)
            totals['1_30'] += outstanding
        elif days_old <= 90:
            aging_data['31_60'].append(item_data)
            totals['31_60'] += outstanding
        elif days_old <= 120:
            aging_data['61_90'].append(item_data)
            totals['61_90'] += outstanding
        else:
            aging_data['over_90'].append(item_data)
            totals['over_90'] += outstanding
    
    grand_total = sum(totals.values())
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_ar_aging
        # Flatten data for export
        customer_data = []
        for bucket, items in aging_data.items():
            for item in items:
                customer_data.append({
                    'name': item['reference'],
                    'current': item['outstanding'] if bucket == 'current' else 0,
                    'days_1_30': item['outstanding'] if bucket == '1_30' else 0,
                    'days_31_60': item['outstanding'] if bucket == '31_60' else 0,
                    'days_61_90': item['outstanding'] if bucket == '61_90' else 0,
                    'days_over_90': item['outstanding'] if bucket == 'over_90' else 0,
                    'total': item['outstanding'],
                })
        return export_ar_aging(customer_data, today.isoformat())
    
    return render(request, 'finance/ar_aging.html', {
        'title': 'Accounts Receivable Aging',
        'aging_data': aging_data,
        'totals': totals,
        'grand_total': grand_total,
        'as_of_date': today,
        'ar_accounts': ar_accounts,
    })


@login_required
def subledger_reconciliation_report(request):
    """AR / AP control accounts vs the customer / vendor sub-ledgers
    (open invoices / bills + party-tagged journal items)."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    from .party_ledger import subledger_reconciliation

    return render(request, 'finance/subledger_reconciliation.html', {
        'title': 'Sub-ledger Reconciliation',
        'rec': subledger_reconciliation(),
    })


@login_required
def ap_aging(request):
    """
    Accounts Payable Aging Report.
    SINGLE SOURCE OF TRUTH: Reads only from JournalEntryLine (AP account).
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Support date filter
    as_of_date_str = request.GET.get('date', '')
    if as_of_date_str:
        try:
            today = date.fromisoformat(as_of_date_str)
        except ValueError:
            today = date.today()
    else:
        today = date.today()
    
    # Trade payables only (exclude GRN Clearing / accrual accounts): mapped AP control
    # account(s), legacy code 2000 as fallback
    ap_accounts = list(AccountMapping.control_accounts(AccountMapping.AP_CONTROL_TYPES).order_by('code'))
    if not ap_accounts:
        ap_accounts = list(Account.objects.filter(
            code='2000', account_type=AccountType.LIABILITY, is_active=True,
        ).order_by('code'))

    if not ap_accounts:
        messages.warning(request, 'Accounts Payable account not found in Chart of Accounts.')
        return render(request, 'finance/ap_aging.html', {
            'title': 'Accounts Payable Aging',
            'aging_data': {'current': [], '1_30': [], '31_60': [], '61_90': [], 'over_90': []},
            'totals': {'current': Decimal('0.00'), '1_30': Decimal('0.00'), '31_60': Decimal('0.00'), '61_90': Decimal('0.00'), 'over_90': Decimal('0.00')},
            'grand_total': Decimal('0.00'),
            'as_of_date': today,
        })

    ap_lines = JournalEntryLine.objects.filter(
        account__in=ap_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        credit__gt=0,
    ).select_related('journal_entry').order_by('journal_entry__date')

    aging_data = {
        'current': [],
        '1_30': [],
        '31_60': [],
        '61_90': [],
        'over_90': [],
    }

    totals = {
        'current': Decimal('0.00'),
        '1_30': Decimal('0.00'),
        '31_60': Decimal('0.00'),
        '61_90': Decimal('0.00'),
        'over_90': Decimal('0.00'),
    }

    bill_balances = {}
    for line in ap_lines:
        ref = line.journal_entry.reference
        if ref not in bill_balances:
            bill_balances[ref] = {
                'date': line.journal_entry.date,
                'reference': ref,
                'description': line.description or line.journal_entry.description,
                'debit': Decimal('0.00'),
                'credit': Decimal('0.00'),
            }
        bill_balances[ref]['credit'] += line.credit

    ap_debits = JournalEntryLine.objects.filter(
        account__in=ap_accounts,
        journal_entry__status__in=GL_REPORT_STATUSES,
        debit__gt=0,
    ).select_related('journal_entry')

    unmatched_debits = Decimal('0.00')
    for line in ap_debits:
        ref = line.journal_entry.reference
        if ref in bill_balances:
            bill_balances[ref]['debit'] += line.debit
        else:
            unmatched_debits += line.debit

    # FIFO allocation: apply unmatched debits (e.g. opening balance clearing,
    # bulk payments) against the oldest outstanding credits first.
    if unmatched_debits > 0:
        sorted_refs = sorted(bill_balances.keys(), key=lambda r: bill_balances[r]['date'])
        remaining = unmatched_debits
        for ref in sorted_refs:
            if remaining <= 0:
                break
            outstanding = bill_balances[ref]['credit'] - bill_balances[ref]['debit']
            if outstanding <= 0:
                continue
            allocation = min(remaining, outstanding)
            bill_balances[ref]['debit'] += allocation
            remaining -= allocation

    for ref, data in bill_balances.items():
        outstanding = data['credit'] - data['debit']
        if outstanding <= Decimal('0.01'):
            continue

        days_old = (today - data['date']).days

        item_data = {
            'reference': ref,
            'description': data['description'],
            'date': data['date'],
            'total': data['credit'],
            'paid': data['debit'],
            'outstanding': outstanding,
            'days_old': days_old,
        }

        if days_old <= 30:
            aging_data['current'].append(item_data)
            totals['current'] += outstanding
        elif days_old <= 60:
            aging_data['1_30'].append(item_data)
            totals['1_30'] += outstanding
        elif days_old <= 90:
            aging_data['31_60'].append(item_data)
            totals['31_60'] += outstanding
        elif days_old <= 120:
            aging_data['61_90'].append(item_data)
            totals['61_90'] += outstanding
        else:
            aging_data['over_90'].append(item_data)
            totals['over_90'] += outstanding

    grand_total = sum(totals.values())
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_ap_aging
        # Flatten data for export
        vendor_data = []
        for bucket, items in aging_data.items():
            for item in items:
                vendor_data.append({
                    'name': item['reference'],
                    'current': item['outstanding'] if bucket == 'current' else 0,
                    'days_1_30': item['outstanding'] if bucket == '1_30' else 0,
                    'days_31_60': item['outstanding'] if bucket == '31_60' else 0,
                    'days_61_90': item['outstanding'] if bucket == '61_90' else 0,
                    'days_over_90': item['outstanding'] if bucket == 'over_90' else 0,
                    'total': item['outstanding'],
                })
        return export_ap_aging(vendor_data, today.isoformat())
    
    return render(request, 'finance/ap_aging.html', {
        'title': 'Accounts Payable Aging',
        'aging_data': aging_data,
        'totals': totals,
        'grand_total': grand_total,
        'as_of_date': today,
        'ap_accounts': ap_accounts,
    })


@login_required
def bankaccount_transactions_export(request, pk):
    """Excel of every transaction in/out of one bank account, with party names."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    from .bank_account_export import export_bank_account_transactions
    bank_account = get_object_or_404(BankAccount.objects.select_related('gl_account'), pk=pk)
    if not bank_account.gl_account_id:
        messages.error(request, 'This bank account has no GL account linked.')
        return redirect('finance:bankaccount_list')
    start_date = request.GET.get('start_date') or None
    end_date = request.GET.get('end_date') or None
    company_name = ''
    try:
        from apps.settings_app.models import CompanySettings
        cs = CompanySettings.objects.first()
        company_name = getattr(cs, 'company_name', '') or ''
    except Exception:
        pass
    return export_bank_account_transactions(bank_account, start_date, end_date, company_name)


@login_required
def bank_ledger(request):
    """Bank Ledger - Transactions for a specific bank account."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    bank_id = request.GET.get('bank')
    start_date = request.GET.get('start_date', date(date.today().year, 1, 1).isoformat())
    end_date = request.GET.get('end_date', date.today().isoformat())
    
    bank_accounts = BankAccount.objects.filter(is_active=True)
    selected_bank = None
    transactions = []
    running_balance = Decimal('0.00')
    
    if bank_id:
        selected_bank = get_object_or_404(BankAccount, pk=bank_id)
        gl_account = selected_bank.gl_account
        running_balance = gl_account.opening_balance
        
        lines = JournalEntryLine.objects.filter(
            account=gl_account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__gte=start_date,
            journal_entry__date__lte=end_date,
        ).select_related('journal_entry').order_by('journal_entry__date', 'id')
        
        for line in lines:
            running_balance += line.debit - line.credit
            
            transactions.append({
                'date': line.journal_entry.date,
                'journal_pk': line.journal_entry.pk,
                'entry_number': line.journal_entry.entry_number,
                'reference': line.journal_entry.reference,
                'description': line.description or line.journal_entry.description,
                'debit': line.debit,
                'credit': line.credit,
                'balance': running_balance,
            })
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel' and selected_bank:
        from .excel_exports import export_bank_ledger
        return export_bank_ledger(transactions, selected_bank.name, start_date, end_date)
    
    return render(request, 'finance/bank_ledger.html', {
        'title': 'Bank Ledger',
        'bank_accounts': bank_accounts,
        'selected_bank': selected_bank,
        'transactions': transactions,
        'opening_balance': selected_bank.gl_account.opening_balance if selected_bank else Decimal('0.00'),
        'closing_balance': running_balance,
        'start_date': start_date,
        'end_date': end_date,
    })


@login_required
def budget_vs_actual(request):
    """
    Budget vs Actual Report.
    Queries actual GL postings within the budget's fiscal year — NOT Account.balance.
    Supports monthly breakdown and YTD filtering.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')

    from django.db.models.functions import ExtractMonth

    MONTH_FIELDS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun',
                     'jul', 'aug', 'sep', 'oct', 'nov', 'dec']
    MONTH_LABELS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                     'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

    budget_id = request.GET.get('budget')
    through_month = request.GET.get('month', '')
    budgets = Budget.objects.filter(is_active=True, status__in=['approved', 'locked'])

    selected_budget = None
    comparison_data = []
    monthly_totals = {'budget': [Decimal('0.00')] * 12,
                      'actual': [Decimal('0.00')] * 12}
    total_budget = Decimal('0.00')
    total_actual = Decimal('0.00')

    if budget_id:
        selected_budget = get_object_or_404(Budget, pk=budget_id)
        fy = selected_budget.fiscal_year

        if through_month and through_month.isdigit():
            through_month = int(through_month)
            if through_month < 1 or through_month > 12:
                through_month = 12
        else:
            through_month = 12

        account_ids = list(
            selected_budget.lines.values_list('account_id', flat=True)
        )

        actuals_by_account = {}
        if account_ids:
            rows = (
                JournalEntryLine.objects.filter(
                    journal_entry__status__in=GL_REPORT_STATUSES,
                    journal_entry__date__gte=fy.start_date,
                    journal_entry__date__lte=fy.end_date,
                    account_id__in=account_ids,
                )
                .values('account_id')
                .annotate(month=ExtractMonth('journal_entry__date'))
                .values('account_id', 'month')
                .annotate(
                    total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
                    total_credit=Coalesce(Sum('credit'), Decimal('0.00')),
                )
            )
            for row in rows:
                acct_id = row['account_id']
                m = row['month']
                net = row['total_debit'] - row['total_credit']
                actuals_by_account.setdefault(acct_id, [Decimal('0.00')] * 12)
                actuals_by_account[acct_id][m - 1] = abs(net)

        for line in selected_budget.lines.all().select_related('account'):
            account = line.account
            budget_months = [getattr(line, f) for f in MONTH_FIELDS]
            actual_months = actuals_by_account.get(account.pk, [Decimal('0.00')] * 12)

            ytd_budget = sum(budget_months[:through_month])
            ytd_actual = sum(actual_months[:through_month])
            ytd_variance = ytd_budget - ytd_actual
            ytd_var_pct = (ytd_variance / ytd_budget * 100) if ytd_budget else Decimal('0.00')

            months = []
            for i in range(12):
                b = budget_months[i]
                a = actual_months[i]
                v = b - a
                months.append({'budget': b, 'actual': a, 'variance': v})
                monthly_totals['budget'][i] += b
                monthly_totals['actual'][i] += a

            comparison_data.append({
                'account': account,
                'months': months,
                'ytd_budget': ytd_budget,
                'ytd_actual': ytd_actual,
                'ytd_variance': ytd_variance,
                'ytd_var_pct': ytd_var_pct,
                'annual_budget': line.amount,
                'is_over': ytd_actual > ytd_budget,
            })

            total_budget += ytd_budget
            total_actual += ytd_actual

    total_variance = total_budget - total_actual

    export_format = request.GET.get('format', '')
    if export_format == 'excel' and selected_budget:
        from .excel_exports import export_budget_vs_actual
        export_data = [{
            'account': f"{d['account'].code} - {d['account'].name}",
            'budget': d['ytd_budget'],
            'actual': d['ytd_actual'],
            'variance': d['ytd_variance'],
            'variance_pct': float(d['ytd_var_pct']),
        } for d in comparison_data]
        return export_budget_vs_actual(export_data, selected_budget.name, selected_budget.fiscal_year.name)

    return render(request, 'finance/budget_vs_actual.html', {
        'title': 'Budget vs Actual',
        'budgets': budgets,
        'selected_budget': selected_budget,
        'comparison_data': comparison_data,
        'month_labels': MONTH_LABELS,
        'through_month': through_month if selected_budget else 12,
        'month_range': range(1, 13),
        'monthly_totals': list(zip(
            monthly_totals['budget'], monthly_totals['actual']
        )) if selected_budget else [],
        'total_budget': total_budget,
        'total_actual': total_actual,
        'total_variance': total_variance,
    })


@login_required
@require_POST
def payment_post(request, pk):
    """
    Post a payment and create journal entry.

    Direct payments (party_id=0): Dr/Cr bank or cash vs chosen GL account.
    Document-linked payments: AR/AP clearing (unchanged).
    """
    payment = get_object_or_404(Payment, pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:payment_list')

    if payment.status != 'draft':
        messages.error(request, 'Only draft payments can be posted.')
        return redirect('finance:payment_detail', pk=pk)

    if payment.is_direct_payment:
        return _post_direct_payment(request, payment)
    return _post_document_linked_payment(request, payment)


def _post_direct_payment(request, payment):
    """Post direct/on-account finance payment to bank/cash and chosen GL account."""
    gl_account = payment.account
    if not gl_account:
        gl_account = AccountMapping.get_account_or_default('suspense', '1900')
    if not gl_account:
        messages.error(
            request,
            'Cannot post: Post to Account is missing and no suspense account (1900) is configured.',
        )
        return redirect('finance:payment_detail', pk=payment.pk)

    funds_account = payment.get_funds_gl_account()
    if not funds_account:
        if payment.payment_method == 'cash':
            messages.error(request, 'Cash account is required to post payment.')
        else:
            messages.error(request, 'Bank account is required to post payment.')
        return redirect('finance:payment_detail', pk=payment.pk)

    narration = f"{payment.get_payment_type_display()} - {payment.party_name} - {payment.reference}"

    journal = JournalEntry.objects.create(
        date=payment.payment_date,
        reference=payment.payment_number,
        description=narration,
        entry_type='standard',
        source_module='finance_payment',
    )

    if payment.payment_type == 'received':
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_account,
            description=narration,
            debit=payment.amount,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=gl_account,
            description=narration,
            credit=payment.amount,
        )
    else:
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=gl_account,
            description=narration,
            debit=payment.amount,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_account,
            description=narration,
            credit=payment.amount,
        )

    return _finalize_payment_post(request, payment, journal)


def _post_document_linked_payment(request, payment):
    """Post document-linked payment using AR/AP clearing accounts."""
    funds_account = payment.get_funds_gl_account()
    if not funds_account and payment.bank_account:
        funds_account = payment.bank_account.gl_account
    if not funds_account:
        if payment.payment_method == 'cash':
            funds_account = Account.objects.filter(
                is_active=True, is_cash_account=True
            ).first()
        elif payment.bank_account:
            funds_account = payment.bank_account.gl_account

    if not funds_account:
        messages.error(request, 'Bank or cash account is required to post payment.')
        return redirect('finance:payment_detail', pk=payment.pk)

    journal = JournalEntry.objects.create(
        date=payment.payment_date,
        reference=payment.payment_number,
        description=f"{payment.get_payment_type_display()}: {payment.party_name}",
        entry_type='standard',
        source_module='payment',
    )

    # Honour the "Post to Account" the user chose on the finance payment form.
    # Every finance-module payment selects one (the form requires it), so the
    # journal must post against that account — e.g. 1210 Advances to Suppliers,
    # Other Income, Rent — instead of a hardcoded AR/AP clearing account.
    # Fall back to the AR/AP clearing mapping only for account-less payments,
    # i.e. document-settlement payments created by other modules.
    counter_account = payment.account

    if payment.payment_type == 'received':
        if counter_account is None:
            counter_account = AccountMapping.require_account('customer_receipt_ar_clear')
            if not counter_account:
                journal.delete()
                messages.error(
                    request,
                    'Cannot post: Accounts Receivable account not configured. '
                    'Set up "customer_receipt_ar_clear" in Account Mapping.',
                )
                return redirect('finance:payment_detail', pk=payment.pk)
            if counter_account.account_type == AccountType.INCOME:
                journal.delete()
                messages.error(
                    request,
                    'Cannot post: AR clearing account is mapped to a Revenue account. '
                    'Payments must credit Accounts Receivable, not Revenue.',
                )
                return redirect('finance:payment_detail', pk=payment.pk)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_account,
            description=f"Payment from {payment.party_name}",
            debit=payment.amount,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=counter_account,
            description=f"{counter_account.code} - {payment.party_name}",
            credit=payment.amount,
        )
    else:
        if counter_account is None:
            counter_account = AccountMapping.require_account('vendor_payment_ap_clear')
        if not counter_account:
            journal.delete()
            messages.error(
                request,
                'Cannot post: no Post to Account selected and Accounts Payable '
                '("vendor_payment_ap_clear") is not configured in Account Mapping.',
            )
            return redirect('finance:payment_detail', pk=payment.pk)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=counter_account,
            description=f"Payment to {payment.party_name}",
            debit=payment.amount,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_account,
            description=f"Payment to {payment.party_name}",
            credit=payment.amount,
        )

    return _finalize_payment_post(request, payment, journal)


def _finalize_payment_post(request, payment, journal):
    journal.calculate_totals()

    try:
        journal.post(request.user)
        payment.journal_entry = journal
        payment.status = 'confirmed'
        payment.save()

        # Sync the document sub-ledger with the GL: posting a document-linked
        # payment clears AR/AP in the journal, so the invoice/bill paid_amount
        # and status must advance too (mirror image of payment_cancel's rollback).
        amt = (payment.allocated_amount or payment.amount or Decimal('0.00')).quantize(Decimal('0.01'))
        if amt > 0:
            invoice = payment.resolve_linked_invoice()
            if invoice:
                invoice.paid_amount = (invoice.paid_amount + amt).quantize(Decimal('0.01'))
                if invoice.paid_amount >= invoice.total_amount:
                    invoice.status = 'paid'
                else:
                    invoice.status = 'partial'
                invoice.save(update_fields=['paid_amount', 'status'])
            else:
                bill = payment.resolve_linked_bill()
                if bill:
                    bill.paid_amount = (bill.paid_amount + amt).quantize(Decimal('0.01'))
                    if bill.paid_amount >= bill.total_amount:
                        bill.status = 'paid'
                    else:
                        bill.status = 'partial'
                    bill.save(update_fields=['paid_amount', 'status'])

        from apps.core.audit import audit_payment_post
        audit_payment_post(payment, request.user, request=request)

        messages.success(request, f'Payment {payment.payment_number} posted successfully.')
    except Exception as e:
        journal.delete()
        messages.error(request, f'Failed to post payment: {e}')

    return redirect('finance:payment_detail', pk=payment.pk)


# ============ BANK STATEMENT VIEWS ============

class BankStatementListView(PermissionRequiredMixin, ListView):
    model = BankStatement
    template_name = 'finance/bankstatement_list.html'
    context_object_name = 'statements'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        from .models import BankStatement
        queryset = BankStatement.objects.filter(is_active=True).select_related('bank_account')
        
        bank_id = self.request.GET.get('bank')
        if bank_id:
            queryset = queryset.filter(bank_account_id=bank_id)
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Bank Statements'
        context['bank_accounts'] = BankAccount.objects.filter(is_active=True)
        context['status_choices'] = BankStatement.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        return context


class BankStatementCreateView(CreatePermissionMixin, CreateView):
    model = BankStatement
    template_name = 'finance/bankstatement_form.html'
    success_url = reverse_lazy('finance:bankstatement_list')
    module_name = 'finance'
    fields = ['bank_account', 'statement_start_date', 'statement_end_date', 
              'opening_balance', 'closing_balance', 'notes']
    
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields['bank_account'].widget.attrs['class'] = 'form-select'
        form.fields['bank_account'].queryset = BankAccount.objects.filter(is_active=True)
        for field_name in ['statement_start_date', 'statement_end_date']:
            form.fields[field_name].widget = forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
        for field_name in ['opening_balance', 'closing_balance']:
            form.fields[field_name].widget.attrs['class'] = 'form-control'
        form.fields['notes'].widget = forms.Textarea(attrs={'rows': 2, 'class': 'form-control'})
        return form
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Bank Statement'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        messages.success(self.request, 'Bank Statement created successfully.')
        return super().form_valid(form)


@login_required
def bankstatement_template_download(request):
    """Download Excel template for bank statement import."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Bank Statement Lines"
    
    # Headers
    headers = [
        'Transaction Date (YYYY-MM-DD) *',
        'Description *',
        'Reference',
        'Debit Amount (Money Out)',
        'Credit Amount (Money In)',
        'Balance',
        'Value Date (YYYY-MM-DD)'
    ]
    
    # Style for headers
    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', wrap_text=True)
        cell.border = thin_border
        ws.column_dimensions[get_column_letter(col)].width = 22
    
    # Add sample data
    sample_data = [
        ['2026-01-05', 'Client Payment - INV-1001', 'TRF1001', '', '10500.00', '110500.00', '2026-01-05'],
        ['2026-01-07', 'Office Rent - January', 'CHQ789456', '6000.00', '', '104500.00', '2026-01-07'],
        ['2026-01-10', 'DEWA Utilities', 'DEWA012', '1200.00', '', '103300.00', '2026-01-10'],
        ['2026-01-12', 'Salary Transfer - January', 'SALJAN', '18000.00', '', '85300.00', '2026-01-12'],
        ['2026-01-15', 'Vendor Payment - Cloud Services', 'TRF2002', '3150.00', '', '82150.00', '2026-01-15'],
    ]
    
    for row_num, row_data in enumerate(sample_data, 2):
        for col_num, value in enumerate(row_data, 1):
            cell = ws.cell(row=row_num, column=col_num, value=value)
            cell.border = thin_border
            if col_num in [4, 5, 6]:  # Amount columns
                cell.alignment = Alignment(horizontal='right')
    
    # Add instructions sheet
    ws2 = wb.create_sheet(title="Instructions")
    instructions = [
        ["Bank Statement Import Instructions"],
        [""],
        ["Required Fields (marked with *):"],
        ["- Transaction Date: Date in YYYY-MM-DD format (e.g., 2026-01-15)"],
        ["- Description: Transaction description from bank statement"],
        [""],
        ["Optional Fields:"],
        ["- Reference: Bank reference or cheque number"],
        ["- Debit Amount: Money going out (leave blank if credit)"],
        ["- Credit Amount: Money coming in (leave blank if debit)"],
        ["- Balance: Running balance after transaction"],
        ["- Value Date: Value date if different from transaction date"],
        [""],
        ["Notes:"],
        ["- Either Debit or Credit must have a value, not both"],
        ["- Delete sample rows before importing your actual data"],
        ["- Maximum 1000 rows per import"],
    ]
    
    for row_num, row_data in enumerate(instructions, 1):
        cell = ws2.cell(row=row_num, column=1, value=row_data[0] if row_data else "")
        if row_num == 1:
            cell.font = Font(bold=True, size=14)
        if "Required" in str(row_data) or "Optional" in str(row_data) or "Notes" in str(row_data):
            cell.font = Font(bold=True)
    
    ws2.column_dimensions['A'].width = 70
    
    # Create response
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename=bank_statement_template.xlsx'
    wb.save(response)
    return response


@login_required
def bankstatement_import(request, pk):
    """Import bank statement lines from Excel file."""
    from openpyxl import load_workbook
    from decimal import Decimal, InvalidOperation
    
    statement = get_object_or_404(BankStatement, pk=pk)

    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot import lines into a reconciled or locked statement.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if request.method != 'POST':
        return redirect('finance:bankstatement_detail', pk=pk)
    
    excel_file = request.FILES.get('excel_file')
    if not excel_file:
        messages.error(request, 'Please select an Excel file to import.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    # Validate file extension
    if not excel_file.name.endswith(('.xlsx', '.xls')):
        messages.error(request, 'Please upload a valid Excel file (.xlsx or .xls).')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    try:
        wb = load_workbook(excel_file, data_only=True)
        ws = wb.active
        
        imported_count = 0
        skipped_dupes = 0
        errors = []
        
        from django.db.models import Max as _Max
        max_line = statement.lines.aggregate(max_line=_Max('line_number'))['max_line'] or 0
        
        for row_num, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if not row or not any(row):
                continue
            
            try:
                transaction_date = row[0]
                description = row[1]
                reference = row[2] or ''
                debit = row[3]
                credit = row[4]
                balance = row[5] if len(row) > 5 else None
                value_date = row[6] if len(row) > 6 else None
                
                if not transaction_date:
                    errors.append(f"Row {row_num}: Transaction Date is required")
                    continue
                if not description:
                    errors.append(f"Row {row_num}: Description is required")
                    continue
                
                if isinstance(transaction_date, str):
                    from datetime import datetime
                    transaction_date = datetime.strptime(transaction_date, '%Y-%m-%d').date()
                elif hasattr(transaction_date, 'date'):
                    transaction_date = transaction_date.date()
                
                if value_date:
                    if isinstance(value_date, str):
                        from datetime import datetime
                        value_date = datetime.strptime(value_date, '%Y-%m-%d').date()
                    elif hasattr(value_date, 'date'):
                        value_date = value_date.date()
                
                debit_amount = Decimal(str(debit or 0).replace(',', ''))
                credit_amount = Decimal(str(credit or 0).replace(',', ''))
                balance_amount = Decimal(str(balance or 0).replace(',', '')) if balance else Decimal('0.00')

                if debit_amount < 0 or credit_amount < 0:
                    errors.append(f"Row {row_num}: Negative amounts not allowed")
                    continue
                
                if debit_amount == 0 and credit_amount == 0:
                    errors.append(f"Row {row_num}: Either Debit or Credit amount is required")
                    continue

                if transaction_date < statement.statement_start_date or transaction_date > statement.statement_end_date:
                    errors.append(
                        f"Row {row_num}: Date {transaction_date} outside statement period "
                        f"({statement.statement_start_date} to {statement.statement_end_date})"
                    )
                    continue

                desc_str = str(description)[:500]
                if BankStatementLine.objects.filter(
                    statement=statement,
                    transaction_date=transaction_date,
                    description=desc_str,
                    debit=debit_amount,
                    credit=credit_amount,
                ).exists():
                    skipped_dupes += 1
                    continue
                
                max_line += 1
                BankStatementLine.objects.create(
                    statement=statement,
                    line_number=max_line,
                    transaction_date=transaction_date,
                    value_date=value_date,
                    description=desc_str,
                    reference=str(reference)[:200],
                    debit=debit_amount,
                    credit=credit_amount,
                    balance=balance_amount,
                    reconciliation_status='unmatched'
                )
                imported_count += 1
                
            except (ValueError, InvalidOperation) as e:
                errors.append(f"Row {row_num}: Invalid data format - {str(e)}")
            except Exception as e:
                errors.append(f"Row {row_num}: {str(e)}")
        
        statement.calculate_totals()
        
        if imported_count > 0:
            messages.success(request, f'Successfully imported {imported_count} transaction(s).')
        if skipped_dupes > 0:
            messages.info(request, f'{skipped_dupes} duplicate line(s) skipped.')
        if errors:
            error_msg = f'{len(errors)} error(s) during import. First 5: ' + '; '.join(errors[:5])
            messages.warning(request, error_msg)
        if imported_count == 0 and not errors and skipped_dupes == 0:
            messages.warning(request, 'No data found in the Excel file. Make sure to use the template format.')
            
    except Exception as e:
        messages.error(request, f'Error reading Excel file: {str(e)}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


class BankStatementDetailView(PermissionRequiredMixin, DetailView):
    """Bank Statement detail - Main reconciliation interface."""
    model = BankStatement
    template_name = 'finance/bankstatement_detail.html'
    context_object_name = 'statement'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        from apps.core.audit import get_entity_audit_history
        
        context = super().get_context_data(**kwargs)
        stmt = self.object
        context['title'] = f'Bank Statement: {stmt.statement_number}'
        
        lines = stmt.lines.all().select_related(
            'matched_payment', 'matched_journal_line', 'adjustment_journal'
        )
        context['lines'] = lines

        matched_lines = [l for l in lines if l.reconciliation_status == 'matched']
        unmatched_lines = [l for l in lines if l.reconciliation_status == 'unmatched']
        low_confidence = [l for l in matched_lines if l.match_confidence < 100 and l.match_confidence > 0]
        context['summary'] = {
            'total_lines': len(lines),
            'matched_count': len(matched_lines),
            'unmatched_count': len(unmatched_lines),
            'low_confidence_count': len(low_confidence),
            'total_stmt_debit': sum(l.debit for l in lines),
            'total_stmt_credit': sum(l.credit for l in lines),
            'matched_debit': sum(l.debit for l in matched_lines),
            'matched_credit': sum(l.credit for l in matched_lines),
            'unmatched_debit': sum(l.debit for l in unmatched_lines),
            'unmatched_credit': sum(l.credit for l in unmatched_lines),
        }
        
        context['unmatched_payments'] = Payment.objects.filter(
            bank_account=stmt.bank_account,
            status='confirmed',
        ).exclude(
            id__in=BankStatementLine.objects.filter(
                matched_payment__isnull=False
            ).values_list('matched_payment_id', flat=True)
        )
        
        context['unmatched_journals'] = JournalEntryLine.objects.filter(
            account=stmt.bank_account.gl_account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            is_bank_reconciled=False,
        ).exclude(
            id__in=BankStatementLine.objects.filter(
                matched_journal_line__isnull=False
            ).values_list('matched_journal_line_id', flat=True)
        ).select_related('journal_entry')
        
        context['expense_accounts'] = Account.objects.filter(
            is_active=True, account_type__in=['expense', 'income']
        ).order_by('account_type', 'code')
        
        context['can_edit'] = (
            self.request.user.is_superuser or 
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        ) and stmt.status not in ['reconciled', 'locked']
        
        context['can_finalize'] = context['can_edit'] and stmt.unmatched_count == 0
        
        context['audit_history'] = get_entity_audit_history('BankReconciliation', stmt.pk)
        
        return context


@login_required
def bankstatement_import(request, pk):
    """Import bank statement lines from CSV."""
    import csv
    from io import TextIOWrapper
    from .models import BankStatement, BankStatementLine
    
    statement = get_object_or_404(BankStatement, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot import to reconciled/locked statements.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if request.method == 'POST':
        csv_file = request.FILES.get('csv_file')
        if not csv_file:
            messages.error(request, 'Please upload a CSV file.')
            return redirect('finance:bankstatement_detail', pk=pk)
        
        try:
            # Clear existing lines
            statement.lines.all().delete()
            
            # Parse CSV
            decoded_file = TextIOWrapper(csv_file.file, encoding='utf-8-sig')
            reader = csv.DictReader(decoded_file)
            
            line_number = 1
            for row in reader:
                # Expected columns: Date, Description, Reference, Debit, Credit, Balance
                BankStatementLine.objects.create(
                    statement=statement,
                    line_number=line_number,
                    transaction_date=row.get('Date', row.get('date', date.today())),
                    description=row.get('Description', row.get('description', '')),
                    reference=row.get('Reference', row.get('reference', '')),
                    debit=Decimal(row.get('Debit', row.get('debit', '0')) or '0'),
                    credit=Decimal(row.get('Credit', row.get('credit', '0')) or '0'),
                    balance=Decimal(row.get('Balance', row.get('balance', '0')) or '0'),
                )
                line_number += 1
            
            statement.calculate_totals()
            statement.status = 'in_progress'
            statement.save()
            
            messages.success(request, f'{line_number - 1} lines imported successfully.')
        except Exception as e:
            messages.error(request, f'Import failed: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_add_line(request, pk):
    """Manually add a line to bank statement."""
    from .models import BankStatement, BankStatementLine
    
    statement = get_object_or_404(BankStatement, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot add lines to reconciled/locked statements.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if request.method == 'POST':
        try:
            last_line = statement.lines.order_by('-line_number').first()
            next_line_number = (last_line.line_number + 1) if last_line else 1
            
            debit = Decimal(request.POST.get('debit', '0') or '0')
            credit = Decimal(request.POST.get('credit', '0') or '0')
            
            BankStatementLine.objects.create(
                statement=statement,
                line_number=next_line_number,
                transaction_date=request.POST.get('transaction_date'),
                description=request.POST.get('description', ''),
                reference=request.POST.get('reference', ''),
                debit=debit,
                credit=credit,
            )
            
            statement.calculate_totals()
            if statement.status == 'draft':
                statement.status = 'in_progress'
                statement.save()
            
            messages.success(request, 'Line added successfully.')
        except Exception as e:
            messages.error(request, f'Failed to add line: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_auto_match(request, pk):
    """Auto-match statement lines with accounting records."""
    from .models import BankStatement
    
    statement = get_object_or_404(BankStatement, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot modify reconciled/locked statements.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    date_tolerance = int(request.GET.get('tolerance', 3))
    matched_count = statement.auto_match(date_tolerance=date_tolerance)
    
    if matched_count > 0:
        messages.success(request, f'{matched_count} lines matched automatically.')
    else:
        messages.info(request, 'No automatic matches found.')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_manual_match(request, pk, line_id):
    """Manually match a statement line with a payment or journal entry."""
    from .models import BankStatement, BankStatementLine
    
    statement = get_object_or_404(BankStatement, pk=pk)
    line = get_object_or_404(BankStatementLine, pk=line_id, statement=statement)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot modify reconciled/locked statements.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if request.method == 'POST':
        match_type = request.POST.get('match_type')
        
        try:
            if match_type == 'payment':
                payment_id = request.POST.get('payment_id')
                payment = get_object_or_404(Payment, pk=payment_id)
                line.match_with_payment(payment, request.user)
                messages.success(request, f'Line matched with payment {payment.payment_number}.')
            
            elif match_type == 'journal':
                journal_line_id = request.POST.get('journal_line_id')
                journal_line = get_object_or_404(JournalEntryLine, pk=journal_line_id)
                line.match_with_journal(journal_line, request.user)
                messages.success(request, f'Line matched with journal {journal_line.journal_entry.entry_number}.')
            
        except Exception as e:
            messages.error(request, f'Matching failed: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_unmatch(request, pk, line_id):
    """Unmatch a statement line."""
    from .models import BankStatement, BankStatementLine
    
    statement = get_object_or_404(BankStatement, pk=pk)
    line = get_object_or_404(BankStatementLine, pk=line_id, statement=statement)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot modify reconciled/locked statements.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    try:
        line.unmatch()
        messages.success(request, 'Line unmatched successfully.')
    except Exception as e:
        messages.error(request, f'Unmatch failed: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_adjustment(request, pk, line_id):
    """Create adjustment entry for unmatched bank item."""
    from .models import BankStatement, BankStatementLine
    
    statement = get_object_or_404(BankStatement, pk=pk)
    line = get_object_or_404(BankStatementLine, pk=line_id, statement=statement)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if statement.status in ['reconciled', 'locked']:
        messages.error(request, 'Cannot modify reconciled/locked statements.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    if request.method == 'POST':
        adjustment_type = request.POST.get('adjustment_type')
        expense_account_id = request.POST.get('expense_account_id')
        
        try:
            expense_account = get_object_or_404(Account, pk=expense_account_id)
            journal = line.create_adjustment(adjustment_type, expense_account, request.user)
            messages.success(request, f'Adjustment journal {journal.entry_number} created.')
        except Exception as e:
            messages.error(request, f'Adjustment failed: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_finalize(request, pk):
    """Finalize bank statement reconciliation."""
    from .models import BankStatement
    
    statement = get_object_or_404(BankStatement, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    try:
        statement.finalize(request.user)
        messages.success(request, f'Statement {statement.statement_number} reconciled successfully.')
    except ValidationError as e:
        for error in e.messages:
            messages.error(request, error)
    except Exception as e:
        messages.error(request, f'Finalization failed: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


@login_required
def bankstatement_lock(request, pk):
    """Lock a reconciled bank statement."""
    from .models import BankStatement
    
    statement = get_object_or_404(BankStatement, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankstatement_detail', pk=pk)
    
    try:
        statement.lock(request.user)
        messages.success(request, f'Statement {statement.statement_number} locked.')
    except Exception as e:
        messages.error(request, f'Lock failed: {e}')
    
    return redirect('finance:bankstatement_detail', pk=pk)


# ============ BANK RECONCILIATION VIEWS ============

class BankReconciliationListView(PermissionRequiredMixin, ListView):
    model = BankReconciliation
    template_name = 'finance/bankreconciliation_list.html'
    context_object_name = 'reconciliations'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = BankReconciliation.objects.filter(is_active=True).select_related('bank_account', 'bank_statement')
        
        bank_id = self.request.GET.get('bank')
        if bank_id:
            queryset = queryset.filter(bank_account_id=bank_id)
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Bank Reconciliations'
        context['bank_accounts'] = BankAccount.objects.filter(is_active=True)
        context['status_choices'] = BankReconciliation.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        context['can_approve'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'finance', 'approve')
        return context


class BankReconciliationCreateView(CreatePermissionMixin, CreateView):
    model = BankReconciliation
    template_name = 'finance/bankreconciliation_form.html'
    success_url = reverse_lazy('finance:bankreconciliation_list')
    module_name = 'finance'
    fields = ['bank_account', 'bank_statement', 'reconciliation_date', 'period_start', 'period_end',
              'statement_opening_balance', 'statement_closing_balance', 'notes']
    
    def get_form(self, form_class=None):
        from .models import BankStatement
        form = super().get_form(form_class)
        for field_name in ['bank_account', 'bank_statement']:
            form.fields[field_name].widget.attrs['class'] = 'form-select'
        form.fields['bank_account'].queryset = BankAccount.objects.filter(is_active=True)
        form.fields['bank_statement'].queryset = BankStatement.objects.filter(
            is_active=True, status__in=['draft', 'in_progress', 'reconciled']
        )
        form.fields['bank_statement'].required = False
        for field_name in ['reconciliation_date', 'period_start', 'period_end']:
            form.fields[field_name].widget = forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
        for field_name in ['statement_opening_balance', 'statement_closing_balance']:
            form.fields[field_name].widget.attrs['class'] = 'form-control'
        form.fields['notes'].widget = forms.Textarea(attrs={'rows': 2, 'class': 'form-control'})
        return form
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Bank Reconciliation'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        self.object = form.save()
        if self.object.bank_statement:
            self.object.calculate_from_statement()
        else:
            self.object.calculate()
        messages.success(self.request, 'Bank Reconciliation created successfully.')
        return redirect(self.success_url)


class BankReconciliationDetailView(PermissionRequiredMixin, DetailView):
    model = BankReconciliation
    template_name = 'finance/bankreconciliation_detail.html'
    context_object_name = 'reconciliation'
    module_name = 'finance'
    permission_type = 'view'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        recon = self.object
        recon.calculate()

        context['title'] = f'Reconciliation: {recon.reconciliation_number}'
        context['items'] = recon.items.all()

        gl_lines = recon.get_gl_lines()
        cleared_ids = set(recon.cleared_lines.values_list('id', flat=True))
        annotated_lines = []
        for line in gl_lines:
            annotated_lines.append({
                'id': line.id,
                'date': line.journal_entry.date,
                'entry_number': line.journal_entry.entry_number,
                'description': line.description or line.journal_entry.description,
                'debit': line.debit,
                'credit': line.credit,
                'cleared': line.id in cleared_ids,
                'reconciled_elsewhere': line.is_bank_reconciled and line.id not in cleared_ids,
            })
        context['gl_lines'] = annotated_lines

        can_edit = (
            self.request.user.is_superuser or
            PermissionChecker.has_permission(self.request.user, 'finance', 'edit')
        ) and recon.status in ('draft', 'in_progress')
        context['can_edit'] = can_edit
        context['can_complete'] = can_edit and recon.is_reconciled
        context['can_approve'] = (
            self.request.user.is_superuser or
            PermissionChecker.has_permission(self.request.user, 'finance', 'approve')
        ) and recon.status == 'completed'

        return context


@login_required
def bankreconciliation_toggle_clear(request, pk):
    """AJAX endpoint: toggle a journal line's cleared status in a reconciliation."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    recon = get_object_or_404(BankReconciliation, pk=pk)
    if recon.status not in ('draft', 'in_progress'):
        return JsonResponse({'error': 'Reconciliation is locked.'}, status=400)

    import json
    body = json.loads(request.body)
    line_id = body.get('line_id')
    action = body.get('action')  # 'clear' or 'unclear'

    line = get_object_or_404(JournalEntryLine, pk=line_id)

    try:
        if action == 'clear':
            recon.clear_line(line)
        elif action == 'unclear':
            recon.unclear_line(line)
        else:
            return JsonResponse({'error': 'Invalid action'}, status=400)
    except ValidationError as e:
        return JsonResponse({'error': str(e.message)}, status=400)

    recon.calculate()

    return JsonResponse({
        'ok': True,
        'gl_closing_balance': str(recon.gl_closing_balance),
        'outstanding_deposits': str(recon.outstanding_deposits),
        'outstanding_checks': str(recon.outstanding_checks),
        'reconciled_balance': str(recon.reconciled_balance),
        'difference': str(recon.difference),
        'is_reconciled': recon.is_reconciled,
    })


@login_required
def bankreconciliation_complete(request, pk):
    """Complete a bank reconciliation — enforces difference == 0."""
    reconciliation = get_object_or_404(BankReconciliation, pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankreconciliation_detail', pk=pk)

    try:
        reconciliation.complete(request.user)
        messages.success(request, f'Reconciliation {reconciliation.reconciliation_number} completed.')
    except ValidationError as e:
        for error in (e.messages if hasattr(e, 'messages') else [str(e)]):
            messages.error(request, error)

    return redirect('finance:bankreconciliation_detail', pk=pk)


@login_required
def bankreconciliation_approve(request, pk):
    """Approve a completed bank reconciliation — locks cleared lines permanently."""
    reconciliation = get_object_or_404(BankReconciliation, pk=pk)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:bankreconciliation_detail', pk=pk)

    try:
        reconciliation.approve(request.user)
        messages.success(request, f'Reconciliation {reconciliation.reconciliation_number} approved.')
    except ValidationError as e:
        for error in (e.messages if hasattr(e, 'messages') else [str(e)]):
            messages.error(request, error)

    return redirect('finance:bankreconciliation_detail', pk=pk)


# ============ RECONCILIATION REPORTS ============

@login_required
def reconciliation_statement_report(request):
    """Bank Reconciliation Statement Report."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    bank_id = request.GET.get('bank')
    as_of_date = request.GET.get('date', date.today().isoformat())
    
    bank_accounts = BankAccount.objects.filter(is_active=True)
    selected_bank = None
    statement_data = None
    
    if bank_id:
        selected_bank = get_object_or_404(BankAccount, pk=bank_id)
        
        # Get GL balance
        gl_account = selected_bank.gl_account
        gl_lines = JournalEntryLine.objects.filter(
            account=gl_account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lte=as_of_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )
        
        gl_balance = gl_account.opening_balance + (gl_lines['total_debit'] or Decimal('0.00')) - (gl_lines['total_credit'] or Decimal('0.00'))
        
        # Get latest bank statement
        from .models import BankStatement
        latest_statement = BankStatement.objects.filter(
            bank_account=selected_bank,
            statement_end_date__lte=as_of_date,
            status__in=['reconciled', 'locked']
        ).order_by('-statement_end_date').first()
        
        bank_balance = latest_statement.closing_balance if latest_statement else selected_bank.bank_statement_balance
        
        # Outstanding items (deposits in transit, outstanding checks)
        outstanding_deposits = Payment.objects.filter(
            bank_account=selected_bank,
            payment_type='received',
            status='confirmed',
            payment_date__lte=as_of_date,
        ).exclude(
            id__in=BankStatementLine.objects.filter(
                matched_payment__isnull=False,
                statement__status__in=['reconciled', 'locked']
            ).values_list('matched_payment_id', flat=True)
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        
        outstanding_checks = Payment.objects.filter(
            bank_account=selected_bank,
            payment_type='made',
            status='confirmed',
            payment_date__lte=as_of_date,
        ).exclude(
            id__in=BankStatementLine.objects.filter(
                matched_payment__isnull=False,
                statement__status__in=['reconciled', 'locked']
            ).values_list('matched_payment_id', flat=True)
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        
        adjusted_bank_balance = bank_balance + outstanding_deposits - outstanding_checks
        difference = gl_balance - adjusted_bank_balance
        
        statement_data = {
            'gl_balance': gl_balance,
            'bank_balance': bank_balance,
            'outstanding_deposits': outstanding_deposits,
            'outstanding_checks': outstanding_checks,
            'adjusted_bank_balance': adjusted_bank_balance,
            'difference': difference,
            'is_reconciled': abs(difference) < Decimal('0.01'),
        }
    
    return render(request, 'finance/reconciliation_statement_report.html', {
        'title': 'Bank Reconciliation Statement',
        'bank_accounts': bank_accounts,
        'selected_bank': selected_bank,
        'statement_data': statement_data,
        'as_of_date': as_of_date,
    })


@login_required
def unreconciled_transactions_report(request):
    """Unreconciled Transactions Report."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    bank_id = request.GET.get('bank')
    bank_accounts = BankAccount.objects.filter(is_active=True)
    selected_bank = None
    unreconciled_data = None
    
    if bank_id:
        selected_bank = get_object_or_404(BankAccount, pk=bank_id)
        
        # Unreconciled payments
        unreconciled_received = Payment.objects.filter(
            bank_account=selected_bank,
            payment_type='received',
            status='confirmed',
        ).exclude(
            id__in=BankStatementLine.objects.filter(
                matched_payment__isnull=False
            ).values_list('matched_payment_id', flat=True)
        )
        
        unreconciled_made = Payment.objects.filter(
            bank_account=selected_bank,
            payment_type='made',
            status='confirmed',
        ).exclude(
            id__in=BankStatementLine.objects.filter(
                matched_payment__isnull=False
            ).values_list('matched_payment_id', flat=True)
        )
        
        # Unreconciled bank statement lines
        from .models import BankStatement
        unreconciled_statement_lines = BankStatementLine.objects.filter(
            statement__bank_account=selected_bank,
            reconciliation_status='unmatched',
        ).select_related('statement')
        
        unreconciled_data = {
            'received': unreconciled_received,
            'made': unreconciled_made,
            'statement_lines': unreconciled_statement_lines,
            'total_received': unreconciled_received.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'),
            'total_made': unreconciled_made.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'),
        }
    
    return render(request, 'finance/unreconciled_transactions_report.html', {
        'title': 'Unreconciled Transactions',
        'bank_accounts': bank_accounts,
        'selected_bank': selected_bank,
        'unreconciled_data': unreconciled_data,
    })


@login_required
def reconciliation_adjustments_report(request):
    """Reconciliation Adjustments Report."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    start_date = request.GET.get('start_date', date(date.today().year, 1, 1).isoformat())
    end_date = request.GET.get('end_date', date.today().isoformat())
    bank_id = request.GET.get('bank')
    
    bank_accounts = BankAccount.objects.filter(is_active=True)
    
    # Get adjustment journal entries (tagged via reference starting with ADJ-)
    adjustments = JournalEntry.objects.filter(
        reference__startswith='ADJ-',
        status='posted',
        date__gte=start_date,
        date__lte=end_date,
    ).order_by('-date')
    
    if bank_id:
        selected_bank = get_object_or_404(BankAccount, pk=bank_id)
        adjustments = adjustments.filter(
            lines__account=selected_bank.gl_account
        ).distinct()
    else:
        selected_bank = None
    
    return render(request, 'finance/reconciliation_adjustments_report.html', {
        'title': 'Reconciliation Adjustments',
        'bank_accounts': bank_accounts,
        'selected_bank': selected_bank,
        'adjustments': adjustments,
        'start_date': start_date,
        'end_date': end_date,
    })


@login_required
def cleared_vs_uncleared_report(request):
    """Cleared vs Uncleared Transactions Report."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    bank_id = request.GET.get('bank')
    bank_accounts = BankAccount.objects.filter(is_active=True)
    selected_bank = None
    report_data = None
    
    if bank_id:
        selected_bank = get_object_or_404(BankAccount, pk=bank_id)
        
        # Cleared (reconciled) payments
        cleared_payments = Payment.objects.filter(
            bank_account=selected_bank,
            status='reconciled',
        )
        
        # Uncleared (confirmed but not reconciled) payments
        uncleared_payments = Payment.objects.filter(
            bank_account=selected_bank,
            status='confirmed',
        )
        
        report_data = {
            'cleared': cleared_payments,
            'uncleared': uncleared_payments,
            'cleared_total': cleared_payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'),
            'uncleared_total': uncleared_payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00'),
        }
    
    return render(request, 'finance/cleared_vs_uncleared_report.html', {
        'title': 'Cleared vs Uncleared Transactions',
        'bank_accounts': bank_accounts,
        'selected_bank': selected_bank,
        'report_data': report_data,
    })


@login_required
def bank_vs_gl_report(request):
    """Bank Ledger vs GL Ledger Difference Report."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    as_of_date = request.GET.get('date', date.today().isoformat())
    
    bank_accounts = BankAccount.objects.filter(is_active=True)
    comparison_data = []
    
    for bank in bank_accounts:
        gl_account = bank.gl_account
        gl_lines = JournalEntryLine.objects.filter(
            account=gl_account,
            journal_entry__status__in=GL_REPORT_STATUSES,
            journal_entry__date__lte=as_of_date,
        ).aggregate(
            total_debit=Sum('debit'),
            total_credit=Sum('credit')
        )

        gl_balance = gl_account.opening_balance + (gl_lines['total_debit'] or Decimal('0.00')) - (gl_lines['total_credit'] or Decimal('0.00'))

        from .models import BankStatement
        latest_statement = BankStatement.objects.filter(
            bank_account=bank,
            status__in=['reconciled', 'locked']
        ).order_by('-statement_end_date').first()

        bank_balance = latest_statement.closing_balance if latest_statement else bank.bank_statement_balance

        difference = gl_balance - bank_balance

        latest_recon = BankReconciliation.objects.filter(
            bank_account=bank,
            status__in=['completed', 'approved'],
        ).order_by('-reconciliation_date').first()

        if latest_recon:
            recon_status = 'reconciled'
            last_reconciled = latest_recon.reconciliation_date
        elif abs(difference) < Decimal('0.01'):
            recon_status = 'not_reconciled'
            last_reconciled = None
        else:
            recon_status = 'difference'
            last_reconciled = None

        comparison_data.append({
            'bank': bank,
            'gl_balance': gl_balance,
            'bank_balance': bank_balance,
            'difference': difference,
            'recon_status': recon_status,
            'last_reconciled': last_reconciled,
        })
    
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_bank_vs_gl
        return export_bank_vs_gl(comparison_data, as_of_date)

    return render(request, 'finance/bank_vs_gl_report.html', {
        'title': 'Bank vs GL Ledger Comparison',
        'comparison_data': comparison_data,
        'as_of_date': as_of_date,
    })


# ============ OPENING BALANCE VIEWS ============

class OpeningBalanceListView(PermissionRequiredMixin, ListView):
    """List of all opening balance entries."""
    model = OpeningBalanceEntry
    template_name = 'finance/openingbalance_list.html'
    context_object_name = 'entries'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        queryset = OpeningBalanceEntry.objects.filter(is_active=True).select_related(
            'fiscal_year', 'journal_entry', 'posted_by'
        )
        
        entry_type = self.request.GET.get('type')
        if entry_type:
            queryset = queryset.filter(entry_type=entry_type)
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        return queryset.order_by('-entry_date', '-created_at')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Opening Balances'
        context['entry_types'] = OpeningBalanceEntry.ENTRY_TYPE_CHOICES
        
        # Get system-generated opening balance journal entry
        system_opening_journal = JournalEntry.objects.filter(
            entry_type='opening',
            is_system_generated=True,
            status='posted'
        ).prefetch_related('lines', 'lines__account').first()
        
        context['system_opening_journal'] = system_opening_journal
        
        # Determine if opening balances are locked (fiscal year closed)
        # Default: editable (not locked)
        is_fy_closed = False
        fiscal_year = None
        
        if system_opening_journal:
            fiscal_year = system_opening_journal.fiscal_year
            
            # If fiscal_year is not linked, find it based on journal date
            if not fiscal_year:
                fiscal_year = FiscalYear.objects.filter(
                    start_date__lte=system_opening_journal.date,
                    end_date__gte=system_opening_journal.date,
                    is_active=True
                ).first()
                
                # Link it to the journal for future reference
                if fiscal_year:
                    system_opening_journal.fiscal_year = fiscal_year
                    system_opening_journal.save(update_fields=['fiscal_year'])
            
            # Only locked if fiscal year is explicitly closed
            if fiscal_year:
                is_fy_closed = fiscal_year.is_closed
        
        context['is_fy_closed'] = is_fy_closed
        context['fiscal_year'] = fiscal_year
        
        if system_opening_journal:
            # Get opening balance lines grouped by account type
            lines = system_opening_journal.lines.all().select_related('account')
            
            # Aggregate by account type
            assets = []
            liabilities = []
            equity = []
            total_debit = Decimal('0.00')
            total_credit = Decimal('0.00')
            
            for line in lines:
                account = line.account
                line_data = {
                    'code': account.code,
                    'name': account.name,
                    'debit': line.debit,
                    'credit': line.credit,
                    'type': account.account_type,
                }
                
                total_debit += line.debit
                total_credit += line.credit
                
                if account.account_type == 'asset':
                    assets.append(line_data)
                elif account.account_type == 'liability':
                    liabilities.append(line_data)
                elif account.account_type == 'equity':
                    equity.append(line_data)
            
            context['opening_assets'] = assets
            context['opening_liabilities'] = liabilities
            context['opening_equity'] = equity
            context['opening_total_debit'] = total_debit
            context['opening_total_credit'] = total_credit
            context['is_balanced'] = total_debit == total_credit
        
        return context


class OpeningBalanceCreateView(CreatePermissionMixin, CreateView):
    """Create new opening balance entry."""
    model = OpeningBalanceEntry
    form_class = OpeningBalanceEntryForm
    template_name = 'finance/openingbalance_form.html'
    success_url = reverse_lazy('finance:openingbalance_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Opening Balance Entry'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['formset'] = OpeningBalanceLineFormSet(self.request.POST)
        else:
            context['formset'] = OpeningBalanceLineFormSet()
        return context
    
    def form_valid(self, form):
        context = self.get_context_data()
        formset = context['formset']
        
        if formset.is_valid():
            self.object = form.save(commit=False)
            self.object.created_by = self.request.user
            self.object.save()
            
            formset.instance = self.object
            formset.save()
            
            self.object.calculate_totals()
            
            messages.success(self.request, f'Opening Balance Entry {self.object.entry_number} created successfully.')
            return redirect(self.success_url)
        else:
            return self.render_to_response(self.get_context_data(form=form))


class OpeningBalanceDetailView(PermissionRequiredMixin, DetailView):
    """View opening balance entry details."""
    model = OpeningBalanceEntry
    template_name = 'finance/openingbalance_detail.html'
    context_object_name = 'entry'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Opening Balance: {self.object.entry_number}'
        context['lines'] = self.object.lines.all().select_related('account', 'customer', 'vendor', 'bank_account')
        return context


class OpeningBalanceUpdateView(UpdatePermissionMixin, UpdateView):
    """Update opening balance entry."""
    model = OpeningBalanceEntry
    form_class = OpeningBalanceEntryForm
    template_name = 'finance/openingbalance_form.html'
    success_url = reverse_lazy('finance:openingbalance_list')
    module_name = 'finance'
    
    def get_queryset(self):
        return OpeningBalanceEntry.objects.filter(status='draft')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Opening Balance: {self.object.entry_number}'
        context['today'] = date.today().isoformat()
        if self.request.POST:
            context['formset'] = OpeningBalanceLineFormSet(self.request.POST, instance=self.object)
        else:
            context['formset'] = OpeningBalanceLineFormSet(instance=self.object)
        return context
    
    def form_valid(self, form):
        context = self.get_context_data()
        formset = context['formset']
        
        if formset.is_valid():
            self.object = form.save(commit=False)
            self.object.updated_by = self.request.user
            self.object.save()
            
            formset.save()
            self.object.calculate_totals()
            
            messages.success(self.request, f'Opening Balance Entry {self.object.entry_number} updated successfully.')
            return redirect('finance:openingbalance_detail', pk=self.object.pk)
        else:
            return self.render_to_response(self.get_context_data(form=form))


@login_required
def openingbalance_post(request, pk):
    """Post an opening balance entry."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:openingbalance_list')
    
    entry = get_object_or_404(OpeningBalanceEntry, pk=pk)
    
    if request.method == 'POST':
        try:
            journal = entry.post(request.user)
            messages.success(request, f'Opening Balance Entry {entry.entry_number} posted successfully. Journal Entry: {journal.entry_number}')
        except ValidationError as e:
            messages.error(request, str(e))
    
    return redirect('finance:openingbalance_detail', pk=pk)


@login_required
def openingbalance_reverse(request, pk):
    """Reverse a posted opening balance entry."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:openingbalance_list')
    
    entry = get_object_or_404(OpeningBalanceEntry, pk=pk)
    
    if request.method == 'POST':
        try:
            entry.reverse(request.user)
            messages.success(request, f'Opening Balance Entry {entry.entry_number} reversed successfully.')
        except ValidationError as e:
            messages.error(request, str(e))
    
    return redirect('finance:openingbalance_detail', pk=pk)


# ============ SYSTEM OPENING BALANCE EDIT ============

@login_required
def system_opening_balance_edit(request):
    """
    Edit system-generated opening balances.
    
    ACCOUNTING RULES:
    - Editable BEFORE fiscal year is closed
    - Restricted AFTER fiscal year is closed
    - If account has other transactions, cannot change the account
    - All changes are logged in audit trail
    
    LOCK LOGIC (CORRECT):
    - ALLOW edit if fiscal_year.is_closed == False
    - DENY edit ONLY if fiscal_year.is_closed == True
    - If fiscal_year is None, determine by journal date
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:openingbalance_list')
    
    # Get the system opening balance journal entry
    journal = JournalEntry.objects.filter(
        entry_type='opening',
        is_system_generated=True
    ).prefetch_related('lines', 'lines__account').first()
    
    if not journal:
        messages.error(request, 'No system opening balance entry found.')
        return redirect('finance:openingbalance_list')
    
    # Determine fiscal year
    fiscal_year = journal.fiscal_year
    
    # If fiscal_year is not linked, find and link it based on journal date
    if not fiscal_year:
        # Find fiscal year that contains the journal date
        fiscal_year = FiscalYear.objects.filter(
            start_date__lte=journal.date,
            end_date__gte=journal.date,
            is_active=True
        ).first()
        
        # If found, link it to the journal
        if fiscal_year:
            journal.fiscal_year = fiscal_year
            journal.save(update_fields=['fiscal_year'])
    
    # Check if fiscal year is closed - ONLY deny if explicitly closed
    if fiscal_year and fiscal_year.is_closed:
        messages.error(request, f'Cannot edit opening balances - Fiscal Year {fiscal_year.name} is closed.')
        return redirect('finance:openingbalance_list')
    
    # If no fiscal year at all (shouldn't happen in production), allow editing
    # This is a fallback - opening balances should always be linked to a fiscal year
    
    # Get lines - ALL lines are editable when fiscal year is OPEN
    # Presence of subsequent transactions does NOT block opening balance edits
    # (This is standard accounting behavior - opening balances are the foundation)
    lines_data = []
    for line in journal.lines.all().select_related('account'):
        # Check if this account has other transactions (for informational purposes only)
        other_transactions = JournalEntryLine.objects.filter(
            account=line.account,
            journal_entry__status__in=GL_REPORT_STATUSES
        ).exclude(
            journal_entry=journal
        ).exists()
        
        lines_data.append({
            'id': line.id,
            'account': line.account,
            'description': line.description,
            'debit': line.debit,
            'credit': line.credit,
            'has_transactions': other_transactions,  # Informational only
            'editable': True,  # ALWAYS editable when FY is open
        })
    
    if request.method == 'POST':
        # Process the form
        try:
            from apps.core.audit import log_finance_audit
            
            changes_made = []
            total_debit = Decimal('0.00')
            total_credit = Decimal('0.00')
            
            for line_data in lines_data:
                line_id = line_data['id']
                line = JournalEntryLine.objects.get(pk=line_id)
                
                # Get new values from form
                new_debit = request.POST.get(f'debit_{line_id}', '0')
                new_credit = request.POST.get(f'credit_{line_id}', '0')
                
                try:
                    new_debit = Decimal(new_debit) if new_debit else Decimal('0.00')
                    new_credit = Decimal(new_credit) if new_credit else Decimal('0.00')
                except:
                    new_debit = Decimal('0.00')
                    new_credit = Decimal('0.00')
                
                # Track changes - opening balances are ALWAYS editable when FY is open
                # Presence of subsequent transactions does NOT block edits
                if line.debit != new_debit or line.credit != new_credit:
                    # Log the change
                    change_record = {
                        'account': line.account.code,
                        'account_name': line.account.name,
                        'old_debit': float(line.debit),
                        'old_credit': float(line.credit),
                        'new_debit': float(new_debit),
                        'new_credit': float(new_credit),
                        'has_subsequent_transactions': line_data['has_transactions'],
                    }
                    changes_made.append(change_record)
                    
                    # Update the line
                    line.debit = new_debit
                    line.credit = new_credit
                    line.save()
                
                total_debit += new_debit
                total_credit += new_credit
            
            # Validate balance
            if total_debit != total_credit:
                messages.error(request, f'Opening balance is not balanced. Debit: {total_debit}, Credit: {total_credit}')
                return redirect('finance:system_opening_balance_edit')
            
            # Update journal totals
            journal.total_debit = total_debit
            journal.total_credit = total_credit
            journal.save(update_fields=['total_debit', 'total_credit'])
            
            # RECALCULATE ACCOUNT BALANCES
            # Opening balance changes affect all subsequent balances
            if changes_made:
                recalculated_accounts = []
                for change in changes_made:
                    account_code = change['account']
                    try:
                        account = Account.objects.get(code=account_code)
                        # Recalculate the account's current balance
                        # Balance = Opening Balance (from this journal) + All subsequent transactions
                        account_lines = JournalEntryLine.objects.filter(
                            account=account,
                            journal_entry__status__in=GL_REPORT_STATUSES
                        ).aggregate(
                            total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
                            total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
                        )
                        
                        # Calculate new balance based on account type
                        if account.debit_increases:
                            new_balance = account_lines['total_debit'] - account_lines['total_credit']
                        else:
                            new_balance = account_lines['total_credit'] - account_lines['total_debit']
                        
                        # Update account balance
                        account.balance = new_balance
                        account.save(update_fields=['balance'])
                        recalculated_accounts.append(account_code)
                    except Account.DoesNotExist:
                        pass
                
                # Log audit with recalculation info
                log_finance_audit(
                    user=request.user,
                    action='update',
                    entity_type='OpeningBalance',
                    entity_id=journal.pk,
                    request=request,
                    details={
                        'journal_number': journal.entry_number,
                        'changes': changes_made,
                        'total_debit': float(total_debit),
                        'total_credit': float(total_credit),
                        'recalculated_accounts': recalculated_accounts,
                        'note': 'Downstream balances recalculated automatically',
                    }
                )
                messages.success(
                    request, 
                    f'Opening balances updated successfully. {len(changes_made)} line(s) changed. '
                    f'Account balances recalculated.'
                )
            else:
                messages.info(request, 'No changes were made.')
            
            return redirect('finance:openingbalance_list')
            
        except Exception as e:
            messages.error(request, f'Error updating opening balances: {str(e)}')
            return redirect('finance:system_opening_balance_edit')
    
    # Group lines by account type for display
    assets = [l for l in lines_data if l['account'].account_type == 'asset']
    liabilities = [l for l in lines_data if l['account'].account_type == 'liability']
    equity = [l for l in lines_data if l['account'].account_type == 'equity']
    
    # Calculate totals
    total_debit = sum(l['debit'] for l in lines_data)
    total_credit = sum(l['credit'] for l in lines_data)
    
    # Get all accounts for adding new lines
    available_accounts = Account.objects.filter(
        is_active=True,
        account_type__in=['asset', 'liability', 'equity']
    ).exclude(
        id__in=[l['account'].id for l in lines_data]
    ).order_by('account_type', 'code')
    
    context = {
        'title': 'Edit System Opening Balances',
        'journal': journal,
        'assets': assets,
        'liabilities': liabilities,
        'equity': equity,
        'total_debit': total_debit,
        'total_credit': total_credit,
        'is_balanced': total_debit == total_credit,
        'available_accounts': available_accounts,
        'fiscal_year_closed': fiscal_year.is_closed if fiscal_year else False,
    }
    
    return render(request, 'finance/system_opening_balance_edit.html', context)


@login_required
def system_opening_balance_add_line(request):
    """Add a new line to system opening balance."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        return JsonResponse({'success': False, 'error': 'Permission denied'})
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'})
    
    journal = JournalEntry.objects.filter(
        entry_type='opening',
        is_system_generated=True
    ).first()
    
    if not journal:
        return JsonResponse({'success': False, 'error': 'No opening balance journal found'})
    
    # Check fiscal year
    if journal.fiscal_year and journal.fiscal_year.is_closed:
        return JsonResponse({'success': False, 'error': 'Fiscal year is closed'})
    
    account_id = request.POST.get('account_id')
    debit = request.POST.get('debit', '0')
    credit = request.POST.get('credit', '0')
    
    try:
        account = Account.objects.get(pk=account_id, is_active=True)
        debit = Decimal(debit) if debit else Decimal('0.00')
        credit = Decimal(credit) if credit else Decimal('0.00')
        
        # Check if account already exists in opening balance
        if journal.lines.filter(account=account).exists():
            return JsonResponse({'success': False, 'error': 'Account already exists in opening balances'})
        
        # Create new line
        line = JournalEntryLine.objects.create(
            journal_entry=journal,
            account=account,
            description=f'Opening Balance for {account.name}',
            debit=debit,
            credit=credit,
        )
        
        # Update journal totals
        journal.calculate_totals()
        
        # Log audit
        from apps.core.audit import log_finance_audit
        log_finance_audit(
            user=request.user,
            action='create',
            entity_type='OpeningBalanceLine',
            entity_id=line.pk,
            request=request,
            details={
                'journal_number': journal.entry_number,
                'account': account.code,
                'account_name': account.name,
                'debit': float(debit),
                'credit': float(credit),
            }
        )
        
        return JsonResponse({
            'success': True,
            'line_id': line.pk,
            'message': f'Opening balance for {account.code} added successfully'
        })
        
    except Account.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Account not found'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
def system_opening_balance_delete_line(request, line_id):
    """Delete a line from system opening balance.
    
    ACCOUNTING RULES:
    - Allow delete when fiscal year is OPEN
    - Block delete ONLY when fiscal year is CLOSED
    - Recalculate account balances after deletion
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        return JsonResponse({'success': False, 'error': 'Permission denied'})
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'})
    
    try:
        line = JournalEntryLine.objects.select_related('journal_entry', 'account').get(pk=line_id)
        journal = line.journal_entry
        account = line.account
        
        # Check if it's the opening balance journal
        if journal.entry_type != 'opening' or not journal.is_system_generated:
            return JsonResponse({'success': False, 'error': 'Not an opening balance entry'})
        
        # Check fiscal year - ONLY block if closed
        if journal.fiscal_year and journal.fiscal_year.is_closed:
            return JsonResponse({'success': False, 'error': 'Fiscal year is closed'})
        
        # Check if account has other transactions (informational for audit)
        has_transactions = JournalEntryLine.objects.filter(
            account=account,
            journal_entry__status__in=GL_REPORT_STATUSES
        ).exclude(journal_entry=journal).exists()
        
        # Log before deletion
        from apps.core.audit import log_finance_audit
        log_finance_audit(
            user=request.user,
            action='delete',
            entity_type='OpeningBalanceLine',
            entity_id=line.pk,
            request=request,
            details={
                'journal_number': journal.entry_number,
                'account': account.code,
                'account_name': account.name,
                'debit': float(line.debit),
                'credit': float(line.credit),
                'had_transactions': has_transactions,
                'note': 'Opening balance line deleted - balances recalculated' if has_transactions else 'Opening balance line deleted',
            }
        )
        
        # Delete the line
        line.delete()
        
        # Recalculate account balance
        account_lines = JournalEntryLine.objects.filter(
            account=account,
            journal_entry__status__in=GL_REPORT_STATUSES
        ).aggregate(
            total_debit=Coalesce(Sum('debit'), Decimal('0.00')),
            total_credit=Coalesce(Sum('credit'), Decimal('0.00'))
        )
        
        if account.debit_increases:
            new_balance = account_lines['total_debit'] - account_lines['total_credit']
        else:
            new_balance = account_lines['total_credit'] - account_lines['total_debit']
        
        account.balance = new_balance
        account.save(update_fields=['balance'])
        
        # Update journal totals
        journal.calculate_totals()
        
        return JsonResponse({'success': True, 'message': 'Line deleted successfully'})
        
    except JournalEntryLine.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Line not found'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
def seed_fy2025_opening_balance(request):
    """
    Web-accessible endpoint to seed FY 2025 opening balance.
    Superuser only. Runs the same logic as the management command.
    GET shows confirmation page, POST executes.
    """
    if not request.user.is_superuser:
        messages.error(request, 'Only superusers can seed opening balances.')
        return redirect('finance:openingbalance_list')
    
    if request.method == 'POST':
        from django.db import transaction as db_transaction
        
        try:
            with db_transaction.atomic():
                # Step 1: Get or create FY 2025
                fy, fy_created = FiscalYear.objects.get_or_create(
                    start_date=date(2025, 1, 1),
                    defaults={
                        'name': 'FY 2025',
                        'end_date': date(2025, 12, 31),
                        'is_active': True,
                        'is_closed': False,
                    }
                )
                if not fy_created:
                    # Also try by name
                    fy2 = FiscalYear.objects.filter(name__icontains='2025', is_active=True).first()
                    if fy2:
                        fy = fy2
                
                # Step 2: Check for existing entry
                existing = OpeningBalanceEntry.objects.filter(
                    fiscal_year=fy, entry_type='gl'
                ).first()
                if existing:
                    messages.warning(request, f'Opening balance entry already exists: {existing.entry_number}')
                    return redirect('finance:openingbalance_detail', pk=existing.pk)
                
                # Step 3: Account definitions
                account_defs = [
                    {'code': '1101', 'name': 'Cash on Hand', 'type': AccountType.ASSET,
                     'is_cash': True, 'is_fd': False},
                    {'code': '1102', 'name': 'Bank - ADCB Current Account', 'type': AccountType.ASSET,
                     'is_cash': True, 'is_fd': False},
                    {'code': '1103', 'name': 'Bank - ADCB Fixed Deposit', 'type': AccountType.ASSET,
                     'is_cash': False, 'is_fd': True},
                    {'code': '3201', 'name': 'Retained Earnings', 'type': AccountType.EQUITY,
                     'is_cash': False, 'is_fd': False},
                ]
                
                accounts = {}
                for ad in account_defs:
                    acc = Account.objects.filter(code=ad['code'], is_active=True).first()
                    if acc:
                        # Update name if different
                        if acc.name != ad['name']:
                            acc.name = ad['name']
                            acc.account_type = ad['type']
                            acc.is_cash_account = ad['is_cash']
                            acc.is_fixed_deposit = ad['is_fd']
                            acc.save()
                    else:
                        acc = Account.objects.create(
                            code=ad['code'], name=ad['name'],
                            account_type=ad['type'],
                            is_cash_account=ad['is_cash'],
                            is_fixed_deposit=ad['is_fd'],
                            is_system=True,
                        )
                    accounts[ad['code']] = acc
                
                # Step 4: Bank accounts
                bank_defs = [
                    {'name': 'ADCB Bank - Current Account', 'acct_num': 'ADCB-CURR-001',
                     'bank': 'Abu Dhabi Commercial Bank', 'gl': '1102'},
                    {'name': 'ADCB Bank - Fixed Deposit', 'acct_num': 'ADCB-FD-001',
                     'bank': 'Abu Dhabi Commercial Bank', 'gl': '1103'},
                ]
                bank_accounts = {}
                for bd in bank_defs:
                    ba = BankAccount.objects.filter(name=bd['name'], is_active=True).first()
                    if not ba:
                        ba = BankAccount.objects.create(
                            name=bd['name'], account_number=bd['acct_num'],
                            bank_name=bd['bank'], gl_account=accounts[bd['gl']],
                            currency='AED',
                        )
                    bank_accounts[bd['name']] = ba
                
                # Step 5: Create the opening balance entry
                entry = OpeningBalanceEntry(
                    entry_type='gl', fiscal_year=fy,
                    entry_date=date(2025, 1, 1),
                    description='Opening Balance Entry - Beginning of Fiscal Year 2025',
                    notes=(
                        'FY 2025 Opening Balances:\n'
                        '- Cash on Hand: 37,000 AED (Main Safe: 6,000 + Petty Cash: 4,000 + General Cash: 27,000)\n'
                        '- ADCB Current Account: 50,000 AED\n'
                        '- ADCB Fixed Deposit: 48,000 AED\n'
                        '- Retained Earnings: 135,000 AED (Credit - accumulated profits from FY 2024)\n'
                        '\nTotal Cash & Bank: 135,000 AED\n'
                        'Entry Date: 01/01/2025 | Reference Date: 31/12/2024'
                    ),
                )
                entry.save()
                
                # Step 6: Create lines
                lines_data = [
                    {'code': '1101', 'bank': None, 'ref': 'OB-2025-001',
                     'debit': Decimal('37000.00'), 'credit': Decimal('0.00'),
                     'desc': 'Opening Balance - Cash on Hand (Main Safe: 6,000 + Petty Cash: 4,000 + General Cash: 27,000)'},
                    {'code': '1102', 'bank': 'ADCB Bank - Current Account', 'ref': 'STMT-DEC-2024',
                     'debit': Decimal('50000.00'), 'credit': Decimal('0.00'),
                     'desc': 'Opening Balance - ADCB Current Account'},
                    {'code': '1103', 'bank': 'ADCB Bank - Fixed Deposit', 'ref': 'FD-CERT-2024',
                     'debit': Decimal('48000.00'), 'credit': Decimal('0.00'),
                     'desc': 'Opening Balance - ADCB Fixed Deposit'},
                    {'code': '3201', 'bank': None, 'ref': 'YE-2024',
                     'debit': Decimal('0.00'), 'credit': Decimal('135000.00'),
                     'desc': 'Opening Balance - Retained Earnings (Accumulated profits from FY 2024)'},
                ]
                
                for ld in lines_data:
                    OpeningBalanceLine.objects.create(
                        opening_balance_entry=entry,
                        account=accounts[ld['code']],
                        description=ld['desc'],
                        bank_account=bank_accounts.get(ld['bank']),
                        debit=ld['debit'], credit=ld['credit'],
                        reference_number=ld['ref'],
                        reference_date=date(2024, 12, 31),
                    )
                
                entry.calculate_totals()
                
                messages.success(
                    request,
                    f'✅ FY 2025 Opening Balance created successfully! '
                    f'Entry: {entry.entry_number} | '
                    f'Dr: AED {entry.total_debit:,.2f} = Cr: AED {entry.total_credit:,.2f}'
                )
                return redirect('finance:openingbalance_detail', pk=entry.pk)
        
        except Exception as e:
            messages.error(request, f'Error creating opening balance: {str(e)}')
            return redirect('finance:openingbalance_list')
    
    # GET - show confirmation
    existing = None
    fy = FiscalYear.objects.filter(
        Q(start_date__year=2025) | Q(name__icontains='2025'),
        is_active=True
    ).first()
    if fy:
        existing = OpeningBalanceEntry.objects.filter(
            fiscal_year=fy, entry_type='gl'
        ).first()
    
    context = {
        'title': 'Seed FY 2025 Opening Balance',
        'existing': existing,
        'lines': [
            {'account': '1101 - Cash on Hand', 'debit': '37,000.00', 'credit': '0.00', 'ref': 'OB-2025-001'},
            {'account': '1102 - Bank - ADCB Current Account', 'debit': '50,000.00', 'credit': '0.00', 'ref': 'STMT-DEC-2024'},
            {'account': '1103 - Bank - ADCB Fixed Deposit', 'debit': '48,000.00', 'credit': '0.00', 'ref': 'FD-CERT-2024'},
            {'account': '3201 - Retained Earnings', 'debit': '0.00', 'credit': '135,000.00', 'ref': 'YE-2024'},
        ],
    }
    return render(request, 'finance/seed_fy2025_opening_balance.html', context)


# ============ WRITE-OFF VIEWS ============

class WriteOffListView(PermissionRequiredMixin, ListView):
    """List of all write-off entries."""
    model = WriteOff
    template_name = 'finance/writeoff_list.html'
    context_object_name = 'writeoffs'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        queryset = WriteOff.objects.filter(is_active=True).select_related(
            'source_account', 'expense_account', 'customer', 'vendor', 'journal_entry'
        )
        
        writeoff_type = self.request.GET.get('type')
        if writeoff_type:
            queryset = queryset.filter(writeoff_type=writeoff_type)
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        return queryset.order_by('-writeoff_date', '-created_at')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Write-Offs & Adjustments'
        context['writeoff_types'] = WriteOff.WRITEOFF_TYPE_CHOICES
        return context


class WriteOffCreateView(CreatePermissionMixin, CreateView):
    """Create new write-off entry."""
    model = WriteOff
    form_class = WriteOffForm
    template_name = 'finance/writeoff_form.html'
    success_url = reverse_lazy('finance:writeoff_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Write-Off / Adjustment'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        self.object = form.save(commit=False)
        self.object.created_by = self.request.user
        self.object.save()
        
        messages.success(self.request, f'Write-Off {self.object.writeoff_number} created successfully.')
        return redirect('finance:writeoff_detail', pk=self.object.pk)


class WriteOffDetailView(PermissionRequiredMixin, DetailView):
    """View write-off entry details."""
    model = WriteOff
    template_name = 'finance/writeoff_detail.html'
    context_object_name = 'writeoff'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Write-Off: {self.object.writeoff_number}'
        return context


class WriteOffUpdateView(UpdatePermissionMixin, UpdateView):
    """Update write-off entry."""
    model = WriteOff
    form_class = WriteOffForm
    template_name = 'finance/writeoff_form.html'
    module_name = 'finance'
    
    def get_queryset(self):
        return WriteOff.objects.filter(status='draft')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Write-Off: {self.object.writeoff_number}'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        self.object = form.save(commit=False)
        self.object.updated_by = self.request.user
        self.object.save()
        
        messages.success(self.request, f'Write-Off {self.object.writeoff_number} updated successfully.')
        return redirect('finance:writeoff_detail', pk=self.object.pk)


@login_required
def writeoff_approve(request, pk):
    """Approve a write-off entry."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'approve')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:writeoff_list')
    
    writeoff = get_object_or_404(WriteOff, pk=pk)
    
    if request.method == 'POST':
        try:
            writeoff.approve(request.user)
            messages.success(request, f'Write-Off {writeoff.writeoff_number} approved successfully.')
        except ValidationError as e:
            messages.error(request, str(e))
    
    return redirect('finance:writeoff_detail', pk=pk)


@login_required
def writeoff_post(request, pk):
    """Post a write-off entry."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:writeoff_list')
    
    writeoff = get_object_or_404(WriteOff, pk=pk)
    
    if request.method == 'POST':
        try:
            journal = writeoff.post(request.user)
            messages.success(request, f'Write-Off {writeoff.writeoff_number} posted successfully. Journal Entry: {journal.entry_number}')
        except ValidationError as e:
            messages.error(request, str(e))
    
    return redirect('finance:writeoff_detail', pk=pk)


@login_required
def writeoff_reverse(request, pk):
    """Reverse a posted write-off entry."""
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('finance:writeoff_list')
    
    writeoff = get_object_or_404(WriteOff, pk=pk)
    
    if request.method == 'POST':
        try:
            writeoff.reverse(request.user)
            messages.success(request, f'Write-Off {writeoff.writeoff_number} reversed successfully.')
        except ValidationError as e:
            messages.error(request, str(e))
    
    return redirect('finance:writeoff_detail', pk=pk)


# ============ EXCHANGE RATE VIEWS ============

class ExchangeRateListView(PermissionRequiredMixin, ListView):
    """List of all exchange rates with inline creation form."""
    model = ExchangeRate
    template_name = 'finance/exchangerate_list.html'
    context_object_name = 'rates'
    module_name = 'finance'
    permission_type = 'view'
    
    def get_queryset(self):
        queryset = ExchangeRate.objects.filter(is_active=True)
        
        currency = self.request.GET.get('currency')
        if currency:
            queryset = queryset.filter(currency_code=currency.upper())
        
        return queryset.order_by('-rate_date', 'currency_code')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Exchange Rates'
        # Get unique currencies
        context['currencies'] = ExchangeRate.objects.filter(is_active=True).values_list(
            'currency_code', flat=True
        ).distinct().order_by('currency_code')
        # Add form for inline creation
        context['form'] = ExchangeRateForm()
        context['today'] = date.today().isoformat()
        return context
    
    def post(self, request, *args, **kwargs):
        """Handle inline form submission."""
        if not PermissionChecker.has_permission(request.user, 'finance', 'create'):
            messages.error(request, 'Permission denied.')
            return redirect('finance:exchangerate_list')
        
        form = ExchangeRateForm(request.POST)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.created_by = request.user
            obj.save()
            messages.success(request, f'Exchange Rate for {obj.currency_code} added successfully.')
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
        
        return redirect('finance:exchangerate_list')


class ExchangeRateCreateView(CreatePermissionMixin, CreateView):
    """Create new exchange rate - kept for backwards compatibility."""
    model = ExchangeRate
    form_class = ExchangeRateForm
    template_name = 'finance/exchangerate_form.html'
    success_url = reverse_lazy('finance:exchangerate_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Add Exchange Rate'
        context['today'] = date.today().isoformat()
        return context
    
    def form_valid(self, form):
        self.object = form.save(commit=False)
        self.object.created_by = self.request.user
        self.object.save()
        
        messages.success(self.request, f'Exchange Rate for {self.object.currency_code} added successfully.')
        return redirect(self.success_url)


class ExchangeRateUpdateView(UpdatePermissionMixin, UpdateView):
    """Update exchange rate."""
    model = ExchangeRate
    form_class = ExchangeRateForm
    template_name = 'finance/exchangerate_form.html'
    success_url = reverse_lazy('finance:exchangerate_list')
    module_name = 'finance'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Exchange Rate: {self.object.currency_code}'
        return context


# ============ VAT AUDIT REPORT ============

@login_required
def vat_audit_report(request):
    """
    VAT Audit Report - Line-level VAT details for FTA audit.
    Shows every transaction mapped to VAT box.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    # Date range
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    if not start_date or not end_date:
        # Default to current month
        today = date.today()
        start_date = today.replace(day=1).isoformat()
        end_date = today.isoformat()
    
    # Get all VAT-related journal lines
    vat_tax_codes = TaxCode.objects.filter(is_active=True)
    vat_accounts = []
    for tc in vat_tax_codes:
        if tc.sales_account:
            vat_accounts.append(tc.sales_account.id)
        if tc.purchase_account:
            vat_accounts.append(tc.purchase_account.id)
    
    vat_accounts = list(set(vat_accounts))
    
    # Get all journal entries with VAT impact
    journal_lines = JournalEntryLine.objects.filter(
        journal_entry__status__in=GL_REPORT_STATUSES,
        journal_entry__date__gte=start_date,
        journal_entry__date__lte=end_date,
    ).select_related('journal_entry', 'account').order_by('journal_entry__date', 'journal_entry__entry_number')
    
    # Group by VAT box
    vat_data = {
        'box1a': [],  # Standard rated supplies - Emirates
        'box1b': [],  # Standard rated supplies - GCC
        'box2': [],   # Tax refunds
        'box3': [],   # Zero-rated supplies
        'box4': [],   # Exempt supplies
        'box5': [],   # Total value of outputs
        'box6': [],   # Standard rated expenses
        'box7': [],   # Supplies subject to reverse charge
        'box8': [],   # Total value of inputs
        'box9': [],   # Output VAT due
        'box10': [],  # Input VAT recoverable
    }
    
    all_transactions = []
    
    for line in journal_lines:
        # Determine VAT box based on account
        vat_box = 'N/A'
        if line.account.account_type == 'income':
            # Output - Sales
            vat_box = 'Box 1a - Standard Supplies'
            vat_data['box1a'].append(line)
        elif line.account.account_type == 'expense':
            # Input - Expenses
            vat_box = 'Box 6 - Standard Expenses'
            vat_data['box6'].append(line)
        elif line.account.id in vat_accounts:
            # VAT accounts
            if line.credit > 0:
                vat_box = 'Box 9 - Output VAT'
                vat_data['box9'].append(line)
            else:
                vat_box = 'Box 10 - Input VAT'
                vat_data['box10'].append(line)
        
        all_transactions.append({
            'date': line.journal_entry.date,
            'entry_number': line.journal_entry.entry_number,
            'reference': line.journal_entry.reference,
            'description': line.description or line.journal_entry.description,
            'account': line.account,
            'debit': line.debit,
            'credit': line.credit,
            'vat_box': vat_box,
        })
    
    # Calculate totals by box
    box_totals = {}
    for box_name, lines in vat_data.items():
        total_debit = sum(l.debit for l in lines)
        total_credit = sum(l.credit for l in lines)
        box_totals[box_name] = {
            'count': len(lines),
            'debit': total_debit,
            'credit': total_credit,
            'net': total_debit - total_credit,
        }
    
    # Excel Export
    export_format = request.GET.get('format', '')
    if export_format == 'excel':
        from .excel_exports import export_vat_audit
        return export_vat_audit(start_date, end_date, all_transactions, box_totals)
    
    return render(request, 'finance/vat_audit_report.html', {
        'title': 'VAT Audit Report',
        'start_date': start_date,
        'end_date': end_date,
        'transactions': all_transactions,
        'box_totals': box_totals,
        'total_transactions': len(all_transactions),
    })


# ============ ACCOUNT MAPPING VIEWS ============
# SAP/Oracle-style Account Determination / Posting Profiles

ACCOUNT_MAPPING_MODULE_SECTIONS = [
    ('sales', 'Sales'),
    ('purchase', 'Purchase'),
    ('expense_claim', 'Expense Claims'),
    ('payroll', 'Payroll'),
    ('banking', 'Banking'),
    ('inventory', 'Inventory'),
    ('fixed_assets', 'Fixed Assets'),
    ('projects', 'Projects'),
    ('property', 'Property / PDC'),
    ('uae_tax', 'UAE Tax (VAT & Corporate Tax)'),
    ('advances', 'Advances'),
    ('general', 'General'),
]

ACCOUNT_MAPPING_MODULE_TYPE_MAP = {
    'sales': [
        'sales_invoice_receivable', 'sales_invoice_revenue',
        'sales_invoice_vat', 'sales_invoice_discount',
        'customer_receipt', 'customer_receipt_ar_clear',
        'sales_return',
    ],
    'purchase': [
        'vendor_bill_payable', 'vendor_bill_expense',
        'vendor_bill_vat', 'vendor_payment',
        'vendor_payment_ap_clear', 'purchase_return',
    ],
    'expense_claim': [
        'expense_claim_expense', 'expense_claim_vat',
        'expense_claim_payable', 'expense_claim_payment',
        'expense_claim_clear',
    ],
    'payroll': [
        'payroll_salary_expense', 'payroll_salary_payable',
        'payroll_gratuity_expense', 'payroll_gratuity_payable',
        'payroll_pension_expense', 'payroll_pension_payable',
        'payroll_wps_deduction', 'payroll_payment',
        'payroll_payment_clear', 'payroll_employee_advance',
        'payroll_advance_repayment_cash',
    ],
    'banking': [
        'bank_charges', 'bank_interest_income',
        'bank_interest_expense', 'bank_transfer',
    ],
    'inventory': [
        'inventory_asset', 'inventory_cogs',
        'inventory_grn_clearing', 'inventory_variance',
        'inventory_damage_expense', 'inventory_revaluation',
    ],
    'fixed_assets': [
        'fixed_asset', 'fixed_asset_clearing',
        'depreciation_expense', 'accumulated_depreciation',
        'gain_on_disposal', 'loss_on_disposal',
        'disposal_proceeds',
    ],
    'projects': [
        'project_expense', 'project_revenue',
        'project_expense_clearing', 'project_wip',
    ],
    'property': [
        'pdc_control', 'cheques_in_hand',
        'pdc_bounce_charges', 'pdc_bounce_income',
        'trade_debtors_property', 'rental_income',
        'rental_income_commercial', 'security_deposit_liability',
        'security_deposit_forfeit', 'maintenance_income',
        'service_charge_income',
    ],
    'uae_tax': [
        'vat_output', 'vat_input', 'vat_payable',
        'corporate_tax_expense', 'corporate_tax_payable',
    ],
    'advances': [
        'customer_advance_liability', 'vendor_advance_asset',
        'vendor_security_deposit', 'security_cheques_payable',
    ],
    'general': [
        'fx_gain', 'fx_loss', 'retained_earnings',
        'opening_balance_equity', 'suspense', 'rounding',
        'intercompany_receivable', 'intercompany_payable',
    ],
}


@login_required
def account_mapping_list(request):
    """
    Account Mapping / Account Determination - Central configuration.
    One-time setup for all transaction types.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    can_edit = request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')

    type_labels = dict(AccountMapping.TRANSACTION_TYPE_CHOICES)
    configured_types = {
        m.transaction_type: m
        for m in AccountMapping.objects.select_related('account').all()
    }

    mapping_sections = []
    for module_code, module_name in ACCOUNT_MAPPING_MODULE_SECTIONS:
        type_codes = ACCOUNT_MAPPING_MODULE_TYPE_MAP.get(module_code, [])
        module_data = []
        for type_code in type_codes:
            mapping = configured_types.get(type_code)
            module_data.append({
                'transaction_type': type_code,
                'label': type_labels.get(type_code, type_code.replace('_', ' ').title()),
                'mapping': mapping,
                'account': mapping.account if mapping else None,
            })

        mapped_count = sum(1 for item in module_data if item['mapping'])
        mapping_sections.append({
            'code': module_code,
            'name': module_name,
            'items': module_data,
            'mapped_count': mapped_count,
            'total_count': len(module_data),
            'is_configured': AccountMapping.is_fully_configured(module_code),
        })
    
    # Get all active accounts for the dropdown
    accounts = Account.objects.filter(is_active=True).order_by('code')

    missing_core = AccountMapping.validate_core_mappings()
    missing_core_labels = [
        label
        for code, label in AccountMapping.CORE_REQUIRED_MAPPINGS
        if code in missing_core
    ]
    
    return render(request, 'finance/account_mapping_list.html', {
        'title': 'Account Mapping',
        'mapping_sections': mapping_sections,
        'accounts': accounts,
        'can_edit': can_edit,
        'missing_core_mappings': missing_core,
        'missing_core_labels': missing_core_labels,
        'core_mappings_complete': not missing_core,
    })


@login_required
def account_mapping_save(request):
    """
    Save account mapping via AJAX or form POST.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        return JsonResponse({'success': False, 'error': 'Permission denied.'})
    
    if request.method == 'POST':
        transaction_type = request.POST.get('transaction_type')
        account_id = request.POST.get('account_id')
        
        if not transaction_type:
            return JsonResponse({'success': False, 'error': 'Transaction type required.'})
        
        # Determine module from transaction type
        module = 'general'
        for mod_code, _ in AccountMapping.MODULE_CHOICES:
            if transaction_type.startswith(mod_code):
                module = mod_code
                break
        
        # Handle special cases
        if transaction_type.startswith('bank_'):
            module = 'banking'
        elif transaction_type in ['fx_gain', 'fx_loss', 'retained_earnings', 'opening_balance_equity', 'suspense', 'rounding']:
            module = 'general'
        
        if account_id:
            try:
                account = Account.objects.get(pk=account_id, is_active=True)
                mapping, created = AccountMapping.objects.update_or_create(
                    transaction_type=transaction_type,
                    defaults={
                        'module': module,
                        'account': account,
                    }
                )
                return JsonResponse({
                    'success': True, 
                    'message': f'Mapping saved: {account.code} - {account.name}',
                    'account_code': account.code,
                    'account_name': account.name,
                })
            except Account.DoesNotExist:
                return JsonResponse({'success': False, 'error': 'Account not found.'})
        else:
            # Remove mapping if account_id is empty
            AccountMapping.objects.filter(transaction_type=transaction_type).delete()
            return JsonResponse({'success': True, 'message': 'Mapping removed.'})
    
    return JsonResponse({'success': False, 'error': 'Invalid request method.'})


@login_required
def accounting_settings(request):
    """
    View and edit global accounting settings.
    Controls auto-posting behavior per module.
    """
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'finance', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('dashboard')
    
    settings_obj = AccountingSettings.get_settings()
    
    if request.method == 'POST':
        # Update settings
        settings_obj.auto_post_sales_invoice = request.POST.get('auto_post_sales_invoice') == 'on'
        settings_obj.auto_post_vendor_bill = request.POST.get('auto_post_vendor_bill') == 'on'
        settings_obj.auto_post_expense_claim = request.POST.get('auto_post_expense_claim') == 'on'
        settings_obj.auto_post_payroll = request.POST.get('auto_post_payroll') == 'on'
        settings_obj.auto_post_payment = request.POST.get('auto_post_payment') == 'on'
        settings_obj.auto_post_bank_transfer = request.POST.get('auto_post_bank_transfer') == 'on'
        settings_obj.require_approval_before_posting = request.POST.get('require_approval_before_posting') == 'on'
        settings_obj.allow_posting_to_closed_period = request.POST.get('allow_posting_to_closed_period') == 'on'
        settings_obj.round_to_fils = request.POST.get('round_to_fils') == 'on'
        
        # VAT rate
        try:
            vat_rate = Decimal(request.POST.get('default_vat_rate', '5.00'))
            settings_obj.default_vat_rate = vat_rate
        except:
            pass
        
        settings_obj.vat_registration_number = request.POST.get('vat_registration_number', '')
        settings_obj.default_prices_include_vat = request.POST.get('default_prices_include_vat') == 'on'
        
        settings_obj.save()
        messages.success(request, 'Accounting settings updated successfully.')
        return redirect('finance:accounting_settings')
    
    return render(request, 'finance/accounting_settings.html', {
        'title': 'Accounting Settings',
        'settings': settings_obj,
    })
