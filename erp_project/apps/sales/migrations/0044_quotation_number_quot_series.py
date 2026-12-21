import re

from django.db import migrations

# One-time remap: QUO-YYYY-NNNN (and any other non-QUOT numbers) → QUOT-1900, …
# Kept self-contained with historical models and only the ``estimate_number``
# column so replaying this migration on a fresh database never references
# columns added to Estimate by later migrations.
QUOT_PREFIX = 'QUOT'
QUOT_START = 1900
_QUOT_PATTERN = re.compile(r'^QUOT-(\d+)$', re.IGNORECASE)
_OLD_QUO_PATTERN = re.compile(r'^QUO-\d{4}-\d+$', re.IGNORECASE)


def _parse_seq(number):
    if not number:
        return None
    match = _QUOT_PATTERN.match(str(number).strip())
    return int(match.group(1)) if match else None


def _fmt(seq):
    return f'{QUOT_PREFIX}-{seq}'


def _rewrite_refs(apps, old_number, new_number):
    if not old_number or old_number == new_number:
        return

    ApprovalAuditLog = apps.get_model('settings_app', 'ApprovalAuditLog')
    Notification = apps.get_model('settings_app', 'Notification')
    EstimateProformaInvoice = apps.get_model('sales', 'EstimateProformaInvoice')
    EstimateRevisionSnapshot = apps.get_model('sales', 'EstimateRevisionSnapshot')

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

    field_names = {f.name for f in Notification._meta.get_fields()}
    for field in ('title', 'message', 'link'):
        if field not in field_names:
            continue
        for row in Notification.objects.filter(**{f'{field}__contains': old_number}):
            setattr(row, field, getattr(row, field).replace(old_number, new_number))
            row.save(update_fields=[field])


def remap_quotation_numbers(apps, schema_editor):
    Estimate = apps.get_model('sales', 'Estimate')

    # Select only the column that exists at this migration's state.
    rows = list(Estimate.objects.order_by('pk').values_list('pk', 'estimate_number'))
    occupied = {num for _, num in rows}
    used_seq = {seq for _, num in rows if (seq := _parse_seq(num)) is not None}

    planned = []
    next_seq = QUOT_START
    for pk, number in rows:
        if _parse_seq(number) is not None:
            continue
        if not _OLD_QUO_PATTERN.match(number or ''):
            continue
        while next_seq in used_seq:
            next_seq += 1
        new_number = _fmt(next_seq)
        planned.append((pk, number, new_number))
        used_seq.add(next_seq)
        next_seq += 1

    deferred = []
    for pk, old_number, new_number in planned:
        if new_number in occupied:
            temp = f'QUOT-TMP-{pk}'
            Estimate.objects.filter(pk=pk).update(estimate_number=temp)
            occupied.discard(old_number)
            occupied.add(temp)
            deferred.append((pk, old_number, new_number))
        else:
            Estimate.objects.filter(pk=pk).update(estimate_number=new_number)
            occupied.discard(old_number)
            occupied.add(new_number)
            _rewrite_refs(apps, old_number, new_number)
    for pk, old_number, new_number in deferred:
        Estimate.objects.filter(pk=pk).update(estimate_number=new_number)
        occupied.add(new_number)
        _rewrite_refs(apps, old_number, new_number)

    NumberSeries = apps.get_model('settings_app', 'NumberSeries')
    NumberSeries.objects.filter(document_type='ESTIMATE').update(
        prefix='QUOT',
        next_number=1900,
        padding=4,
    )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0043_invoice_show_stamp_on_pdf'),
        ('settings_app', '0034_companysettings_pdf_watermark'),
    ]

    operations = [
        migrations.RunPython(remap_quotation_numbers, noop_reverse),
    ]
