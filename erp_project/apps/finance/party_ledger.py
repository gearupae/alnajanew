"""Customer / vendor sub-ledger for party-tagged journal lines.

A journal line on an AR control account may carry a customer, and a line on an
AP control account a vendor (the control accounts come from Account Mapping,
never from account codes). Such a line is an open item on the party's
statement. When a later line of the same party posts on the opposite side
(e.g. Cr AR [customer] after Dr AR [customer]), the two are matched oldest
first and each line's settled_amount grows; the party balance is the net of
its tagged lines, so control = sub-ledger holds whatever the matching.
"""
from decimal import Decimal

from django.db.models import Sum

ZERO = Decimal('0.00')


def control_account_ids():
    """(AR control ids, AP control ids) from Account Mapping."""
    from .models import AccountMapping

    ar = set(AccountMapping.control_accounts(AccountMapping.AR_CONTROL_TYPES).values_list('pk', flat=True))
    ap = set(AccountMapping.control_accounts(AccountMapping.AP_CONTROL_TYPES).values_list('pk', flat=True))
    return ar, ap


def line_amount(line):
    return line.debit if line.debit > 0 else line.credit


def party_line_errors(lines, *, require_party):
    """Validation errors for party tags on journal lines.

    A customer only on an AR control account, a vendor only on an AP control
    account; with require_party, every AR/AP control line needs its party.
    """
    ar_ids, ap_ids = control_account_ids()
    errors = []
    for line in lines:
        acct = line.account
        label = f"{acct.code} {acct.name}"
        if line.customer_id and line.vendor_id:
            errors.append(f"Line {label}: tag a customer or a vendor, not both.")
            continue
        if line.customer_id and line.account_id not in ar_ids:
            if line.account_id in ap_ids:
                errors.append(f"Line {label} is a payable account: tag a vendor, not a customer.")
            else:
                errors.append(
                    f"Line {label}: a customer can only be tagged on a receivable (AR control) account."
                )
        if line.vendor_id and line.account_id not in ap_ids:
            if line.account_id in ar_ids:
                errors.append(f"Line {label} is a receivable account: tag a customer, not a vendor.")
            else:
                errors.append(
                    f"Line {label}: a vendor can only be tagged on a payable (AP control) account."
                )
        if require_party:
            if line.account_id in ar_ids and not line.customer_id and not line.vendor_id:
                errors.append(
                    f"Line {label} is a receivable (AR control) account: choose the customer, "
                    f"so the amount reaches that customer's statement."
                )
            if line.account_id in ap_ids and not line.vendor_id and not line.customer_id:
                errors.append(
                    f"Line {label} is a payable (AP control) account: choose the vendor, "
                    f"so the amount reaches that vendor's statement."
                )
    return errors


def _party_filter(line):
    if line.customer_id:
        return {'customer_id': line.customer_id}
    return {'vendor_id': line.vendor_id}


def apply_settlements(journal):
    """Match each party line of a just-posted journal against the same party's
    open lines on the opposite side, oldest first."""
    from .models import GL_REPORT_STATUSES, JournalEntryLine, PartyLineSettlement

    lines = list(
        JournalEntryLine.objects.select_for_update()
        .filter(journal_entry=journal)
        .exclude(customer__isnull=True, vendor__isnull=True)
        .order_by('id')
    )
    for line in lines:
        line.refresh_from_db(fields=['settled_amount'])
        remaining = line_amount(line) - line.settled_amount
        if remaining <= 0:
            continue
        opposite = {'credit__gt': 0} if line.debit > 0 else {'debit__gt': 0}
        candidates = (
            JournalEntryLine.objects.select_for_update()
            .filter(journal_entry__status__in=GL_REPORT_STATUSES, **_party_filter(line), **opposite)
            .exclude(pk=line.pk)
            .order_by('journal_entry__date', 'journal_entry_id', 'id')
        )
        for other in candidates:
            open_amt = line_amount(other) - other.settled_amount
            if open_amt <= 0:
                continue
            amt = min(open_amt, remaining)
            PartyLineSettlement.objects.create(open_line=other, settling_line=line, amount=amt)
            JournalEntryLine.objects.filter(pk=other.pk).update(settled_amount=other.settled_amount + amt)
            remaining -= amt
            if remaining <= 0:
                break
        JournalEntryLine.objects.filter(pk=line.pk).update(
            settled_amount=line_amount(line) - remaining
        )


def unwind_settlements(journal):
    """Undo every match that involves a line of this journal (restores the
    counterpart lines to open)."""
    from django.db.models import Q

    from .models import JournalEntryLine, PartyLineSettlement

    matches = list(
        PartyLineSettlement.objects.filter(
            Q(open_line__journal_entry=journal) | Q(settling_line__journal_entry=journal)
        )
    )
    for m in matches:
        for line_id in (m.open_line_id, m.settling_line_id):
            line = JournalEntryLine.objects.select_for_update().get(pk=line_id)
            JournalEntryLine.objects.filter(pk=line_id).update(
                settled_amount=max(line.settled_amount - m.amount, ZERO)
            )
        m.delete()


def settle_reversal_pairs(original, reversal):
    """A reversal line fully settles the original line it mirrors."""
    from .models import JournalEntryLine, PartyLineSettlement

    orig_lines = list(original.lines.exclude(customer__isnull=True, vendor__isnull=True).order_by('id'))
    rev_lines = list(reversal.lines.exclude(customer__isnull=True, vendor__isnull=True).order_by('id'))
    for o, r in zip(orig_lines, rev_lines):
        amt = line_amount(o)
        PartyLineSettlement.objects.create(open_line=o, settling_line=r, amount=amt)
        JournalEntryLine.objects.filter(pk__in=[o.pk, r.pk]).update(settled_amount=amt)


# ---------------------------------------------------------------- balances

def _party_lines(**party):
    from .models import GL_REPORT_STATUSES, JournalEntryLine

    return JournalEntryLine.objects.filter(journal_entry__status__in=GL_REPORT_STATUSES, **party)


def customer_journal_balance(customer):
    """What the customer owes from tagged journal lines (Dr − Cr)."""
    agg = _party_lines(customer=customer).aggregate(d=Sum('debit'), c=Sum('credit'))
    return ((agg['d'] or ZERO) - (agg['c'] or ZERO)).quantize(Decimal('0.01'))


def vendor_journal_balance(vendor):
    """What we owe the vendor from tagged journal lines (Cr − Dr)."""
    agg = _party_lines(vendor=vendor).aggregate(d=Sum('debit'), c=Sum('credit'))
    return ((agg['c'] or ZERO) - (agg['d'] or ZERO)).quantize(Decimal('0.01'))


def open_journal_items(*, customer=None, vendor=None):
    """Open party lines for a statement: dicts with the signed open amount
    (positive = owed by the customer / owed to the vendor)."""
    party = {'customer': customer} if customer is not None else {'vendor': vendor}
    rows = []
    qs = _party_lines(**party).select_related('journal_entry', 'account').order_by('journal_entry__date', 'id')
    for line in qs:
        open_amt = line_amount(line) - line.settled_amount
        if open_amt <= 0:
            continue
        sign = 1 if line.debit > 0 else -1
        if vendor is not None:
            sign = -sign
        je = line.journal_entry
        rows.append({
            'line': line,
            'journal': je,
            'date': je.date,
            'entry_number': je.entry_number,
            'reference': je.reference,
            'description': line.description or je.description,
            'amount': (sign * line_amount(line)).quantize(Decimal('0.01')),
            'open_amount': (sign * open_amt).quantize(Decimal('0.01')),
        })
    return rows


def subledger_reconciliation():
    """AR / AP control balance vs the customer / vendor sub-ledgers."""
    from django.db.models import F

    from apps.purchase.models import VendorBill
    from apps.sales.models import Invoice
    from apps.sales.unpaid_invoices import unpaid_invoices_queryset

    from .models import GL_REPORT_STATUSES, JournalEntryLine

    ar_ids, ap_ids = control_account_ids()

    def gl_net(ids, **extra):
        agg = JournalEntryLine.objects.filter(
            account_id__in=ids, journal_entry__status__in=GL_REPORT_STATUSES, **extra
        ).aggregate(d=Sum('debit'), c=Sum('credit'))
        return (agg['d'] or ZERO) - (agg['c'] or ZERO)

    def by_source(ids, sign):
        rows = (
            JournalEntryLine.objects.filter(account_id__in=ids, journal_entry__status__in=GL_REPORT_STATUSES)
            .values('journal_entry__source_module')
            .annotate(d=Sum('debit'), c=Sum('credit'))
            .order_by('journal_entry__source_module')
        )
        return [
            {'source': r['journal_entry__source_module'], 'net': sign * ((r['d'] or ZERO) - (r['c'] or ZERO))}
            for r in rows
        ]

    inv = unpaid_invoices_queryset(Invoice.objects.filter(is_active=True)).aggregate(
        t=Sum('total_amount'), p=Sum('paid_amount'))
    invoices_open = (inv['t'] or ZERO) - (inv['p'] or ZERO)
    bills = VendorBill.objects.filter(is_active=True).exclude(status='draft').filter(
        total_amount__gt=F('paid_amount')).aggregate(t=Sum('total_amount'), p=Sum('paid_amount'))
    bills_open = (bills['t'] or ZERO) - (bills['p'] or ZERO)

    ar_gl = gl_net(ar_ids)
    ar_journal = gl_net(ar_ids, customer__isnull=False)
    ap_gl = -gl_net(ap_ids)
    ap_journal = -gl_net(ap_ids, vendor__isnull=False)
    ar_sub = invoices_open + ar_journal
    ap_sub = bills_open + ap_journal
    return {
        'ar': {
            'control': ar_gl, 'invoices_open': invoices_open, 'journal_items': ar_journal,
            'subledger': ar_sub, 'difference': ar_gl - ar_sub, 'by_source': by_source(ar_ids, 1),
        },
        'ap': {
            'control': ap_gl, 'bills_open': bills_open, 'journal_items': ap_journal,
            'subledger': ap_sub, 'difference': ap_gl - ap_sub, 'by_source': by_source(ap_ids, -1),
        },
    }
