"""Person-centric activity timeline for tax invoice detail."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.utils import timezone


@dataclass
class InvoiceActivityItem:
    timestamp: datetime
    user_label: str
    initials: str
    detail: str


def _user_label(user) -> str:
    if not user:
        return 'System'
    return (user.get_full_name() or '').strip() or user.username


def _initials(user) -> str:
    label = _user_label(user)
    parts = [p for p in label.replace('.', ' ').split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    return (label[:2] or 'SY').upper()


def _aed(amount) -> str:
    try:
        value = Decimal(str(amount or 0)).quantize(Decimal('0.01'))
    except Exception:
        value = Decimal('0.00')
    return f'AED {value:,.2f}'


def _join(*parts) -> str:
    return ' · '.join(str(p).strip() for p in parts if p)


def _local(dt):
    if not dt:
        return timezone.now()
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return timezone.localtime(dt)


def build_invoice_activity(invoice) -> list[InvoiceActivityItem]:
    """Who created, submitted, approved, posted, and paid — with document details."""
    items: list[InvoiceActivityItem] = []
    number = invoice.invoice_number or f'Invoice #{invoice.pk}'
    customer = invoice.customer.name if invoice.customer_id else ''
    amount = _aed(invoice.total_amount)

    if invoice.created_at:
        items.append(
            InvoiceActivityItem(
                timestamp=_local(invoice.created_at),
                user_label=_user_label(invoice.created_by),
                initials=_initials(invoice.created_by),
                detail=_join('Invoice created — ' + number, customer, amount),
            )
        )

    if invoice.approval_submitted_at:
        items.append(
            InvoiceActivityItem(
                timestamp=_local(invoice.approval_submitted_at),
                user_label=_user_label(invoice.approval_submitted_by or invoice.created_by),
                initials=_initials(invoice.approval_submitted_by or invoice.created_by),
                detail=_join('Submitted for approval — ' + number, amount),
            )
        )

    from apps.settings_app.models import ApprovalAuditLog

    seen_approve = False
    seen_reject = False
    for log in ApprovalAuditLog.objects.filter(
        module='invoice',
        reference=number,
    ).select_related('approver').order_by('timestamp'):
        if log.action == 'approve':
            seen_approve = True
            items.append(
                InvoiceActivityItem(
                    timestamp=_local(log.timestamp),
                    user_label=_user_label(log.approver),
                    initials=_initials(log.approver),
                    detail=_join('Invoice approved — ' + number, log.comment, amount),
                )
            )
        elif log.action == 'reject':
            seen_reject = True
            reason = log.comment or invoice.approval_rejection_reason
            items.append(
                InvoiceActivityItem(
                    timestamp=_local(log.timestamp),
                    user_label=_user_label(log.approver),
                    initials=_initials(log.approver),
                    detail=_join('Invoice rejected — ' + number, reason),
                )
            )

    if invoice.approval_status == 'approved' and not seen_approve:
        items.append(
            InvoiceActivityItem(
                timestamp=_local(invoice.updated_at or invoice.created_at),
                user_label=_user_label(invoice.updated_by),
                initials=_initials(invoice.updated_by),
                detail=_join('Invoice approved — ' + number, amount),
            )
        )
    if invoice.approval_status == 'rejected' and not seen_reject:
        items.append(
            InvoiceActivityItem(
                timestamp=_local(invoice.updated_at or invoice.created_at),
                user_label=_user_label(invoice.updated_by),
                initials=_initials(invoice.updated_by),
                detail=_join('Invoice rejected — ' + number, invoice.approval_rejection_reason),
            )
        )

    journal = getattr(invoice, 'journal_entry', None)
    if journal:
        items.append(
            InvoiceActivityItem(
                timestamp=_local(invoice.updated_at or invoice.created_at),
                user_label=_user_label(invoice.updated_by or invoice.created_by),
                initials=_initials(invoice.updated_by or invoice.created_by),
                detail=_join(
                    'Posted to accounting — ' + number,
                    f'Journal {journal.entry_number}',
                    amount,
                ),
            )
        )

    from apps.finance.models import Payment

    for payment in (
        Payment.objects.filter(
            invoice=invoice,
            payment_type='received',
            status='confirmed',
        )
        .select_related('created_by', 'journal_entry')
        .order_by('payment_date', 'pk')
    ):
        pay_bits = [
            f'Payment received — {payment.payment_number}',
            _aed(payment.amount),
        ]
        if payment.journal_entry_id:
            pay_bits.append(f'Journal {payment.journal_entry.entry_number}')
        items.append(
            InvoiceActivityItem(
                timestamp=_local(
                    getattr(payment, 'created_at', None)
                    or timezone.make_aware(
                        datetime.combine(payment.payment_date, datetime.min.time())
                    )
                ),
                user_label=_user_label(payment.created_by),
                initials=_initials(payment.created_by),
                detail=_join(*pay_bits),
            )
        )

    items.sort(key=lambda row: row.timestamp, reverse=True)
    return items
