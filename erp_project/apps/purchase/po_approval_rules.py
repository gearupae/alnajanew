"""Purchase order approval routing from Settings → Approval Configuration."""
from __future__ import annotations

from apps.core.utils import PermissionChecker
from apps.settings_app.document_edit_approval import (
    approval_config_active,
    get_configured_module_approver,
    user_is_any_module_approver,
)


MODULE = 'purchase_order'


def po_approval_enabled() -> bool:
    return approval_config_active(MODULE)


def po_requires_approval(po) -> bool:
    """Draft POs always go through send-for-approval before confirm/send."""
    return True


def get_configured_po_approver(po):
    return get_configured_module_approver(MODULE, po.total_amount or 0)


def user_is_po_approver(user) -> bool:
    return user_is_any_module_approver(user, MODULE)


def user_can_act_on_purchase_order(user, po) -> bool:
    if not user or not user.is_authenticated:
        return False
    if po.status != 'draft' or po.approval_status != 'pending':
        return False
    approver = get_configured_po_approver(po)
    if approver is not None:
        return approver.pk == user.pk
    return user.is_superuser


def user_can_edit_purchase_order(user, po) -> bool:
    if not user or not user.is_authenticated:
        return False
    if not (user.is_superuser or PermissionChecker.has_permission(user, 'purchase', 'edit')):
        return False
    if po.status == 'draft' and po.approval_status == 'pending':
        return False
    return True


def user_can_submit_purchase_order(user, po) -> bool:
    if not po_requires_approval(po):
        return False
    if po.status != 'draft':
        return False
    if po.approval_status not in ('none', 'rejected'):
        return False
    if not (user.is_superuser or PermissionChecker.has_permission(user, 'purchase', 'edit')):
        return False
    return po.items.exists()


def user_can_confirm_purchase_order(user, po) -> bool:
    if not user or not user.is_authenticated:
        return False
    if po.status != 'draft':
        return False
    if not po.items.exists():
        return False
    if not (user.is_superuser or PermissionChecker.has_permission(user, 'purchase', 'edit')):
        return False
    if not po_requires_approval(po):
        return True
    return po.approval_status == 'approved'


def po_may_send_to_vendor(po) -> bool:
    if po.status == 'cancelled':
        return False
    if not po_requires_approval(po):
        return True
    if po.status != 'draft':
        return True
    return po.approval_status == 'approved'


def po_pdf_available(po) -> bool:
    """PO PDF may be viewed, downloaded or emailed only when the PO is approved.

    Strict rule: approval_status must be 'approved' (and the PO not cancelled),
    whatever the PO's workflow status. Until then the PDF button shows greyed out.
    """
    return po.status != 'cancelled' and po.approval_status == 'approved'


def pending_purchase_orders_for_user(user):
    if not user or not user.is_authenticated:
        return []
    from apps.purchase.models import PurchaseOrder

    qs = (
        PurchaseOrder.objects.filter(is_active=True, status='draft', approval_status='pending')
        .select_related('vendor', 'approval_submitted_by')
        .order_by('-approval_submitted_at', '-pk')
    )
    return [po for po in qs if user_can_act_on_purchase_order(user, po)]
