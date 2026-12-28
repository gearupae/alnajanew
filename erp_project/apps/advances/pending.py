"""
Apply customer/vendor advances chosen on the invoice / bill *create* screen.

Flow (auto-apply when posted):
  1. On create, the user ticks available advances and an amount to use. We store
     these as *pending* application rows (journal_entry still NULL) linked to the
     draft invoice / bill. Nothing hits the ledger yet.
  2. When the invoice / bill is posted to accounting, apply_pending_* runs each
     pending application. CustomerAdvanceApplication.apply() reverses the advance's
     proportional output VAT (Dr VAT Payable) so VAT is never charged twice — the
     advance already declared it when the money came in (FTA cash-received rule).
     Vendor advances carry no VAT.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from .models import (
    CustomerAdvance,
    CustomerAdvanceApplication,
    VendorAdvance,
    VendorAdvanceApplication,
)

Q2 = Decimal('0.01')


def _dec(raw):
    try:
        return Decimal(str(raw)).quantize(Q2)
    except (InvalidOperation, ValueError, TypeError):
        return None


def available_customer_advances(customer):
    """Posted customer advances for this customer with an unapplied balance."""
    out = []
    if not customer:
        return out
    qs = CustomerAdvance.objects.filter(
        customer=customer, status='posted', is_active=True,
    ).order_by('date', 'pk')
    for adv in qs:
        net = adv.balance
        if net <= 0:
            continue
        vat, _gross = adv.split_applied(net)
        out.append({
            'id': adv.pk,
            'number': adv.advance_number,
            'date': adv.date.isoformat() if adv.date else '',
            'method': adv.get_payment_method_display() if hasattr(adv, 'get_payment_method_display') else '',
            'cheque_number': getattr(adv, 'cheque_number', '') or '',
            'net_balance': f'{net:.2f}',
            'vat_balance': f'{vat:.2f}',
            'gross_balance': f'{(net + vat):.2f}',
        })
    return out


def available_vendor_advances(vendor):
    """Posted vendor advances for this vendor with an unapplied balance (no VAT)."""
    out = []
    if not vendor:
        return out
    qs = VendorAdvance.objects.filter(
        vendor=vendor, status='posted', is_active=True,
    ).order_by('date', 'pk')
    for adv in qs:
        bal = adv.balance
        if bal <= 0:
            continue
        out.append({
            'id': adv.pk,
            'number': adv.advance_number,
            'date': adv.date.isoformat() if adv.date else '',
            'method': adv.get_payment_method_display() if hasattr(adv, 'get_payment_method_display') else '',
            'cheque_number': getattr(adv, 'cheque_number', '') or '',
            'balance': f'{bal:.2f}',
        })
    return out


def _requested(request):
    """[(advance_id:int, net_amount:Decimal or None)] from POSTed apply fields."""
    items = []
    for raw_id in request.POST.getlist('apply_advance_ids'):
        if not str(raw_id).isdigit():
            continue
        amt = _dec(request.POST.get(f'advance_amount_{raw_id}'))
        items.append((int(raw_id), amt))
    return items


def create_pending_customer_applications(invoice, request):
    """Create unapplied CustomerAdvanceApplication rows from the create form.
    Returns a list of human-readable warnings (bad/oversized selections skipped)."""
    warnings = []
    if not invoice or not invoice.customer_id:
        return warnings
    inv_total = (invoice.total_amount or Decimal('0.00')).quantize(Q2)
    committed_gross = Decimal('0.00')
    for adv_id, net in _requested(request):
        adv = CustomerAdvance.objects.filter(
            pk=adv_id, customer_id=invoice.customer_id, status='posted', is_active=True,
        ).first()
        if not adv:
            warnings.append('An advance was skipped (not found, wrong customer, or not posted).')
            continue
        bal = adv.balance
        if net is None or net <= 0:
            net = bal
        if net > bal:
            warnings.append(f'{adv.advance_number}: amount capped to balance AED {bal:,.2f}.')
            net = bal
        fit = adv.max_net_for_gross(inv_total - committed_gross)
        if fit <= 0:
            warnings.append(
                f'{adv.advance_number}: skipped — would exceed the invoice total '
                f'(AED {inv_total:,.2f}).'
            )
            continue
        if net > fit:
            warnings.append(f'{adv.advance_number}: amount capped to AED {fit:,.2f} to fit the invoice total.')
            net = fit
        committed_gross += adv.split_applied(net)[1]
        CustomerAdvanceApplication.objects.create(
            advance=adv,
            invoice=invoice,
            date=invoice.invoice_date or date.today(),
            amount_applied=net,
            notes='Selected on invoice creation; applied on posting.',
        )
    return warnings


def create_pending_vendor_applications(bill, request):
    """Create unapplied VendorAdvanceApplication rows from the create form."""
    warnings = []
    if not bill or not bill.vendor_id:
        return warnings
    bill_total = (bill.total_amount or Decimal('0.00')).quantize(Q2)
    committed = Decimal('0.00')
    for adv_id, amt in _requested(request):
        adv = VendorAdvance.objects.filter(
            pk=adv_id, vendor_id=bill.vendor_id, status='posted', is_active=True,
        ).first()
        if not adv:
            warnings.append('An advance was skipped (not found, wrong vendor, or not posted).')
            continue
        bal = adv.balance
        if amt is None or amt <= 0:
            amt = bal
        if amt > bal:
            warnings.append(f'{adv.advance_number}: amount capped to balance AED {bal:,.2f}.')
            amt = bal
        fit = adv.max_net_for_gross(bill_total - committed)
        if fit <= 0:
            warnings.append(
                f'{adv.advance_number}: skipped — would exceed the bill total '
                f'(AED {bill_total:,.2f}).'
            )
            continue
        if amt > fit:
            warnings.append(f'{adv.advance_number}: amount capped to AED {fit:,.2f} to fit the bill total.')
            amt = fit
        committed += adv.split_applied(amt)[1]
        VendorAdvanceApplication.objects.create(
            advance=adv,
            bill=bill,
            date=bill.bill_date or date.today(),
            amount_applied=amt,
            notes='Selected on bill creation; applied on posting.',
        )
    return warnings


def apply_pending_customer_applications(invoice, user=None):
    """Apply every unapplied application linked to a now-posted invoice.
    Returns (applied:list[str], errors:list[str]). Never raises."""
    applied, errors = [], []
    pending = (
        CustomerAdvanceApplication.objects
        .filter(invoice=invoice, journal_entry__isnull=True)
        .select_related('advance')
    )
    for app in pending:
        try:
            app.apply(user=user)
            applied.append(f'{app.advance.advance_number}: AED {app.amount_applied:,.2f}')
        except Exception as exc:  # keep the invoice posted even if one application fails
            errors.append(f'{app.advance.advance_number}: {exc}')
    return applied, errors


def apply_pending_vendor_applications(bill, user=None):
    """Apply every unapplied application linked to a now-posted bill."""
    applied, errors = [], []
    pending = (
        VendorAdvanceApplication.objects
        .filter(bill=bill, journal_entry__isnull=True)
        .select_related('advance')
    )
    for app in pending:
        try:
            app.apply(user=user)
            applied.append(f'{app.advance.advance_number}: AED {app.amount_applied:,.2f}')
        except Exception as exc:
            errors.append(f'{app.advance.advance_number}: {exc}')
    return applied, errors


# ---------------------------------------------------------------------------
# Detail-page context: available + applied advances for a bill / invoice
# ---------------------------------------------------------------------------

_INVOICE_APPLYABLE = ('posted', 'sent', 'partial', 'overdue')
_BILL_APPLYABLE = ('posted', 'pending', 'partial', 'overdue')


def invoice_advance_context(invoice, has_permission):
    """Context for the 'advance payments' card on the invoice overview."""
    from .models import CustomerAdvanceApplication

    balance_due = (
        (invoice.total_amount or Decimal('0.00')) - (invoice.paid_amount or Decimal('0.00'))
    ).quantize(Q2)
    available = available_customer_advances(invoice.customer) if invoice.customer_id else []
    adv_by_id = CustomerAdvance.objects.in_bulk([a['id'] for a in available])
    for a in available:
        # Largest net whose half-up gross fits the balance due — same split the
        # apply step posts, so a full settlement leaves no 0.01 behind.
        suggested = adv_by_id[a['id']].max_net_for_gross(balance_due) if balance_due > 0 else Decimal('0.00')
        a['suggested'] = f'{suggested:.2f}'
    applied = (
        CustomerAdvanceApplication.objects
        .filter(invoice=invoice, journal_entry__isnull=False)
        .select_related('advance').order_by('date', 'pk')
    )
    return {
        'advance_balance_due': balance_due,
        'advance_available': available,
        'advance_applied': applied,
        'can_apply_advance': bool(
            has_permission and invoice.status in _INVOICE_APPLYABLE
            and balance_due > 0 and available
        ),
    }


def bill_advance_context(bill, has_permission):
    """Context for the 'advance payments' card on the bill overview."""
    from .models import VendorAdvanceApplication

    balance_due = (
        (bill.total_amount or Decimal('0.00')) - (bill.paid_amount or Decimal('0.00'))
    ).quantize(Q2)
    available = available_vendor_advances(bill.vendor) if bill.vendor_id else []
    adv_by_id = VendorAdvance.objects.in_bulk([a['id'] for a in available])
    for a in available:
        suggested = adv_by_id[a['id']].max_net_for_gross(balance_due) if balance_due > 0 else Decimal('0.00')
        a['suggested'] = f'{suggested:.2f}'
    applied = (
        VendorAdvanceApplication.objects
        .filter(bill=bill, journal_entry__isnull=False)
        .select_related('advance').order_by('date', 'pk')
    )
    return {
        'advance_balance_due': balance_due,
        'advance_available': available,
        'advance_applied': applied,
        'can_apply_advance': bool(
            has_permission and bill.status in _BILL_APPLYABLE
            and balance_due > 0 and available
        ),
    }
