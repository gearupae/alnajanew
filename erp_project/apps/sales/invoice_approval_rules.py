"""Tax invoice approval routing from Settings → Approval Configuration."""
from __future__ import annotations

from apps.core.utils import PermissionChecker
from apps.settings_app.document_edit_approval import (
    approval_config_active,
    get_configured_module_approver,
    user_is_any_module_approver,
)


MODULE = 'invoice'


def invoice_approval_enabled() -> bool:
    return approval_config_active(MODULE)


def invoice_requires_approval(invoice) -> bool:
    if getattr(invoice, 'source', None) == 'pos':
        return False
    return invoice_approval_enabled()


def get_configured_invoice_approver(invoice):
    return get_configured_module_approver(MODULE, invoice.total_amount or 0)


def user_is_invoice_approver(user) -> bool:
    return user_is_any_module_approver(user, MODULE)


def user_can_act_on_invoice(user, invoice) -> bool:
    """True when user may approve or reject this pending tax invoice."""
    if not user or not user.is_authenticated:
        return False
    if invoice.approval_status != 'pending':
        return False
    if invoice.status not in ('draft', 'pending_approval'):
        return False
    approver = get_configured_invoice_approver(invoice)
    if approver is not None:
        return approver.pk == user.pk
    return user.is_superuser


def user_can_edit_invoice(user, invoice) -> bool:
    if not user or not user.is_authenticated:
        return False
    if invoice.status not in ('draft', 'rejected'):
        return False
    if not (user.is_superuser or PermissionChecker.has_permission(user, 'sales', 'edit')):
        return False
    return invoice.approval_status != 'pending'


def user_can_submit_invoice(user, invoice) -> bool:
    if not invoice_requires_approval(invoice):
        return False
    if not user_can_edit_invoice(user, invoice):
        return False
    if invoice.approval_status not in ('none', 'rejected'):
        return False
    return (invoice.total_amount or 0) > 0


def user_can_post_invoice(user, invoice) -> bool:
    if not user or not user.is_authenticated:
        return False
    if (invoice.total_amount or 0) <= 0:
        return False
    if not (user.is_superuser or PermissionChecker.has_permission(user, 'sales', 'edit')):
        return False
    if not invoice_requires_approval(invoice):
        return invoice.status == 'draft'
    return invoice.status == 'approved' and invoice.approval_status == 'approved'


def pending_invoices_for_user(user):
    if not user or not user.is_authenticated:
        return []
    from apps.sales.models import Invoice

    qs = (
        Invoice.objects.filter(
            is_active=True,
            approval_status='pending',
            status__in=['draft', 'pending_approval'],
        )
        .select_related('customer', 'approval_submitted_by')
        .order_by('-approval_submitted_at', '-pk')
    )
    return [inv for inv in qs if user_can_act_on_invoice(user, inv)]
