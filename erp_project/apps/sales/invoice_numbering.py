"""Sales tax invoice number: SI/{month}/{yy}/{n} (sequence resets each calendar month)."""

from __future__ import annotations

import re

from django.utils import timezone

# Prefer 4-digit year first so SI/12/2026/001 is not parsed as month=12, year=20.
_SI_PATTERN = re.compile(r'^SI/(\d{1,2})/(\d{4}|\d{2})/(\d+)$', re.IGNORECASE)


def _full_year(year: int) -> int:
    if year < 100:
        return 2000 + year
    return year


def _year_token(year: int) -> str:
    return f'{_full_year(year) % 100:02d}'


def format_sales_invoice_number(month: int, year: int, seq: int) -> str:
    """SI/12/26/001 — 2-digit month, 2-digit year, 3-digit monthly sequence."""
    return f'SI/{month:02d}/{_year_token(year)}/{seq:03d}'


def normalize_sales_invoice_number(number: str) -> str | None:
    """Normalize SI/{m}/{yy|yyyy}/{n} to SI/MM/YY/NNN, or None if not SI format."""
    if not number:
        return None
    match = _SI_PATTERN.match(str(number).strip())
    if not match:
        return None
    return format_sales_invoice_number(
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
    )


def reformat_existing_sales_invoice_numbers(*, dry_run: bool = False) -> list[tuple[str, str]]:
    """Rename SI/12/2026/001 → SI/12/26/001. Sequence and month in the number are kept."""
    from django.db import transaction

    from apps.finance.models import JournalEntry, JournalEntryLine, Payment
    from .models import Invoice

    invoices = list(
        Invoice.objects.filter(invoice_number__istartswith='SI/').order_by('pk')
    )
    planned: list[tuple] = []
    for invoice in invoices:
        new_number = normalize_sales_invoice_number(invoice.invoice_number)
        if new_number and new_number != invoice.invoice_number:
            planned.append((invoice, new_number))
    changes = [(invoice.invoice_number, new_number) for invoice, new_number in planned]
    if dry_run or not planned:
        return changes

    with transaction.atomic():
        occupied = set(
            Invoice.objects.values_list('invoice_number', flat=True)
        )
        deferred: list[tuple[int, str, str]] = []
        for invoice, new_number in planned:
            old_number = invoice.invoice_number
            if new_number in occupied:
                temp = f'SI-TMP-{invoice.pk}'
                Invoice.objects.filter(pk=invoice.pk).update(invoice_number=temp)
                occupied.discard(old_number)
                occupied.add(temp)
                deferred.append((invoice.pk, old_number, new_number))
            else:
                Invoice.objects.filter(pk=invoice.pk).update(invoice_number=new_number)
                occupied.discard(old_number)
                occupied.add(new_number)
                _rewrite_invoice_number_refs(old_number, new_number, JournalEntry, JournalEntryLine, Payment)
        for pk, old_number, new_number in deferred:
            Invoice.objects.filter(pk=pk).update(invoice_number=new_number)
            occupied.add(new_number)
            _rewrite_invoice_number_refs(old_number, new_number, JournalEntry, JournalEntryLine, Payment)
    return changes


def _rewrite_invoice_number_refs(old_number: str, new_number: str, JournalEntry, JournalEntryLine, Payment):
    if not old_number or old_number == new_number:
        return
    JournalEntry.objects.filter(reference=old_number).update(reference=new_number)
    for model, fields in (
        (JournalEntry, ('description',)),
        (JournalEntryLine, ('description',)),
        (Payment, ('reference', 'notes')),
    ):
        for field in fields:
            if not hasattr(model, field):
                continue
            for row in model.objects.filter(**{f'{field}__contains': old_number}):
                setattr(row, field, getattr(row, field).replace(old_number, new_number))
                row.save(update_fields=[field])


def generate_sales_invoice_number(invoice_date=None, *, exclude_pk=None) -> str:
    """Next tax invoice number for the given invoice date (defaults to today)."""
    from .models import Invoice

    if invoice_date is None:
        invoice_date = timezone.localdate()

    month = invoice_date.month
    year = invoice_date.year

    qs = Invoice.objects.filter(invoice_number__istartswith='SI/')
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)

    max_seq = 0
    for number in qs.values_list('invoice_number', flat=True):
        match = _SI_PATTERN.match(number.strip())
        if match and int(match.group(1)) == month and _full_year(int(match.group(2))) == year:
            max_seq = max(max_seq, int(match.group(3)))

    return format_sales_invoice_number(month, year, max_seq + 1)
