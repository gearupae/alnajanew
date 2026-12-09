"""
Shared helpers for optional per-edit approval (sales estimates).

When Approval Configuration exists for the estimate module, non-approver saves set
edit_approval_status to pending and notify the configured approver.
Superusers and the configured approver clear pending on their own saves.

Project edits apply immediately except status → Completed, which requires approver sign-off.
"""
from django.utils import timezone

from .models import ApprovalConfiguration


def approval_config_active(module: str) -> bool:
    return ApprovalConfiguration.objects.filter(module=module, is_active=True).exists()


def get_configured_module_approver(module: str, amount):
    """Configured approver for module + amount. None if unset (no superuser fallback)."""
    config = ApprovalConfiguration.objects.filter(module=module, is_active=True).first()
    if not config:
        return None
    try:
        amt = float(amount or 0)
    except (TypeError, ValueError):
        amt = 0
    if config.approval_type == 'single':
        return config.default_approver
    level = (
        config.levels.filter(is_active=True)
        .order_by('amount_threshold')
        .filter(amount_threshold__gte=amt)
        .first()
    )
    if not level:
        level = config.levels.filter(is_active=True).order_by('-amount_threshold').first()
    return (level.approver if level else None) or config.default_approver


def user_is_any_module_approver(user, module: str) -> bool:
    if not user or not user.is_authenticated:
        return False
    config = ApprovalConfiguration.objects.filter(module=module, is_active=True).first()
    if not config:
        return False
    if config.default_approver_id == user.pk:
        return True
    return config.levels.filter(is_active=True, approver_id=user.pk).exists()


def _approver_for(module: str, amount):
    try:
        amt = float(amount or 0)
    except (TypeError, ValueError):
        amt = 0
    return ApprovalConfiguration.get_approver_for_amount(module, amt)


def should_skip_pending_for_user(user, module: str, amount) -> bool:
    """Superuser or the module's configured approver does not enqueue a pending review."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    ap = _approver_for(module, amount)
    return ap is not None and ap.pk == user.pk


def apply_after_document_edit(request, *, module: str, obj, amount_accessor):
    """
    Update obj.edit_* fields after a successful edit save (not used on initial create).

    Caller should refresh computed totals on obj before calling (e.g. calculate_totals()).
    """
    if module == 'project':
        return

    if not approval_config_active(module):
        return

    amount = amount_accessor(obj)
    fields = [
        'edit_approval_status',
        'edit_approval_submitted_at',
        'edit_approval_submitted_by',
        'updated_at',
    ]
    if hasattr(obj, 'edit_approval_rejection_reason'):
        fields.append('edit_approval_rejection_reason')
    previous_status = obj.edit_approval_status

    if should_skip_pending_for_user(request.user, module, amount):
        obj.edit_approval_status = 'none'
        obj.edit_approval_submitted_at = None
        obj.edit_approval_submitted_by_id = None
        if hasattr(obj, 'edit_approval_rejection_reason'):
            obj.edit_approval_rejection_reason = ''
        obj.save(update_fields=fields)
        return

    obj.edit_approval_status = 'pending'
    obj.edit_approval_submitted_at = timezone.now()
    obj.edit_approval_submitted_by = request.user
    if hasattr(obj, 'edit_approval_rejection_reason'):
        obj.edit_approval_rejection_reason = ''

    if module == 'estimate' and previous_status == 'rejected':
        from apps.sales.estimate_revision import bump_revision_on_resubmit

        if bump_revision_on_resubmit(obj, via_edit_resubmit=True):
            fields.append('revision_count')

    obj.save(update_fields=fields)
    if module == 'estimate':
        from apps.sales.estimate_approval_notifications import notify_approver_estimate_edit_pending

        notify_approver_estimate_edit_pending(obj)
    else:
        ApprovalConfiguration.notify_approver(obj, module)
