"""Quotation / estimate numbers: QUOT-1900, QUOT-1901, … (no year)."""

from __future__ import annotations

import re

QUOT_PREFIX = 'QUOT'
QUOT_START = 1900
_QUOT_PATTERN = re.compile(r'^QUOT-(\d+)$', re.IGNORECASE)
_OLD_QUO_PATTERN = re.compile(r'^QUO-\d{4}-\d+$', re.IGNORECASE)


def format_quotation_number(seq: int) -> str:
    return f'{QUOT_PREFIX}-{seq}'


def parse_quotation_seq(number: str) -> int | None:
    if not number:
        return None
    match = _QUOT_PATTERN.match(str(number).strip())
    if not match:
        return None
    return int(match.group(1))


def generate_quotation_number(*, exclude_pk=None) -> str:
    """Next quotation number in the QUOT-n series, starting at 1900."""
    from .models import Estimate

    qs = Estimate.objects.all()
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)

    max_seq = QUOT_START - 1
    for number in qs.values_list('estimate_number', flat=True):
        seq = parse_quotation_seq(number)
        if seq is not None:
            max_seq = max(max_seq, seq)

    return format_quotation_number(max_seq + 1)


def _rewrite_estimate_number_refs(old_number: str, new_number: str) -> None:
    if not old_number or old_number == new_number:
        return

    from apps.settings_app.models import ApprovalAuditLog, Notification

    from .models import EstimateProformaInvoice, EstimateRevisionSnapshot

    ApprovalAuditLog.objects.filter(module='estimate', reference=old_number).update(
        reference=new_number
    )
    for row in EstimateProformaInvoice.objects.filter(proforma_number__contains=old_number):
        row.proforma_number = row.proforma_number.replace(old_number, new_number)
        row.save(update_fields=['proforma_number'])
    for snapshot in EstimateRevisionSnapshot.objects.filter(snapshot_data__isnull=False):
        data = snapshot.snapshot_data or {}
        changed = False
        for key in ('estimate_number', 'display_estimate_number'):
            value = data.get(key)
            if isinstance(value, str) and old_number in value:
                data[key] = value.replace(old_number, new_number)
                changed = True
        if changed:
            snapshot.snapshot_data = data
            snapshot.save(update_fields=['snapshot_data'])
    for field in ('title', 'message', 'link'):
        if not hasattr(Notification, field):
            continue
        for row in Notification.objects.filter(**{f'{field}__contains': old_number}):
            setattr(row, field, getattr(row, field).replace(old_number, new_number))
            row.save(update_fields=[field])


def reformat_existing_estimate_numbers(*, dry_run: bool = False) -> list[tuple[str, str]]:
    """Rename QUO-YYYY-NNNN (and any other non-QUOT numbers) to QUOT-1900, QUOT-1901, …"""
    from django.db import transaction

    from .models import Estimate

    estimates = list(Estimate.objects.order_by('pk'))
    occupied = {est.estimate_number for est in estimates}
    used_seq = {
        seq
        for est in estimates
        if (seq := parse_quotation_seq(est.estimate_number)) is not None
    }
    planned: list[tuple] = []
    next_seq = QUOT_START
    for estimate in estimates:
        if parse_quotation_seq(estimate.estimate_number) is not None:
            continue
        if not _OLD_QUO_PATTERN.match(estimate.estimate_number or ''):
            continue
        while next_seq in used_seq:
            next_seq += 1
        new_number = format_quotation_number(next_seq)
        planned.append((estimate, estimate.estimate_number, new_number))
        used_seq.add(next_seq)
        next_seq += 1

    changes = [(old, new) for _, old, new in planned]
    if dry_run or not planned:
        return changes

    with transaction.atomic():
        deferred: list[tuple[int, str, str]] = []
        for estimate, old_number, new_number in planned:
            if new_number in occupied:
                temp = f'QUOT-TMP-{estimate.pk}'
                Estimate.objects.filter(pk=estimate.pk).update(estimate_number=temp)
                occupied.discard(old_number)
                occupied.add(temp)
                deferred.append((estimate.pk, old_number, new_number))
            else:
                Estimate.objects.filter(pk=estimate.pk).update(estimate_number=new_number)
                occupied.discard(old_number)
                occupied.add(new_number)
                _rewrite_estimate_number_refs(old_number, new_number)
        for pk, old_number, new_number in deferred:
            Estimate.objects.filter(pk=pk).update(estimate_number=new_number)
            occupied.add(new_number)
            _rewrite_estimate_number_refs(old_number, new_number)
    return changes
