"""Per-bank-account transaction export (Excel).

Every journal line posted to the bank account's GL account becomes one row:
money in (debit) / money out (credit), running balance, and — traced back
through the document that created the journal — the customer / vendor /
employee name and the source document number.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import GL_REPORT_STATUSES, JournalEntry, JournalEntryLine

MONEY_FMT = '#,##0.00;[Red]-#,##0.00'


def _name(obj):
    if obj is None:
        return ''
    for attr in ('get_full_name', ):
        fn = getattr(obj, attr, None)
        if callable(fn):
            full = (fn() or '').strip()
            if full:
                return full
    return str(getattr(obj, 'name', None) or obj)


def _party_from_doc(doc):
    """(party_type, party_name) for a source document, '' if it has no party."""
    for field, label in (
        ('customer', 'Customer'), ('vendor', 'Vendor'), ('tenant', 'Tenant'),
        ('employee', 'Employee'),
    ):
        if getattr(doc, f'{field}_id', None):
            return label, _name(getattr(doc, field))
    party_name = (getattr(doc, 'party_name', '') or '').strip()
    if party_name:
        ptype = (getattr(doc, 'party_type', '') or '').strip().title() or 'Party'
        return ptype, party_name
    drawer = (getattr(doc, 'drawer_name', '') or '').strip()
    if drawer:
        return 'Drawer', drawer
    vb = getattr(doc, 'vendor_bill', None) if getattr(doc, 'vendor_bill_id', None) else None
    if vb is not None and vb.vendor_id:
        return 'Vendor', _name(vb.vendor)
    return '', ''


def _doc_number(doc):
    for attr in (
        'invoice_number', 'bill_number', 'payment_number', 'advance_number',
        'credit_note_number', 'debit_note_number', 'transfer_number',
        'claim_number', 'cheque_number', 'number', 'reference',
    ):
        val = getattr(doc, attr, None)
        if val:
            return str(val)
    return str(doc)


def _source_documents(je_ids):
    """Map journal id -> (doc_type, doc_number, party_type, party_name)."""
    from django.apps import apps

    found = {}
    if not je_ids:
        return found
    for model in apps.get_models():
        if model in (JournalEntry, JournalEntryLine):
            continue
        je_fields = [
            f.name for f in model._meta.concrete_fields
            if f.is_relation and f.related_model is JournalEntry
        ]
        if not je_fields:
            continue
        label = str(model._meta.verbose_name).title()
        for jf in je_fields:
            qs = model._default_manager.filter(**{f'{jf}_id__in': je_ids})
            for doc in qs:
                je_id = getattr(doc, f'{jf}_id')
                party_type, party_name = _party_from_doc(doc)
                current = found.get(je_id)
                # Prefer a document that names a party over one that doesn't.
                if current is None or (party_name and not current[3]):
                    found[je_id] = (label, _doc_number(doc), party_type, party_name)
    return found


def bank_account_transactions(bank_account, start_date=None, end_date=None):
    """Opening balance, rows and closing balance for one bank account."""
    gl = bank_account.gl_account
    base = JournalEntryLine.objects.filter(
        account=gl, journal_entry__status__in=GL_REPORT_STATUSES,
    )
    opening = gl.opening_balance or Decimal('0.00')
    if start_date:
        before = base.filter(journal_entry__date__lt=start_date)
        for d, c in before.values_list('debit', 'credit'):
            opening += (d or 0) - (c or 0)
        base = base.filter(journal_entry__date__gte=start_date)
    if end_date:
        base = base.filter(journal_entry__date__lte=end_date)

    lines = list(
        base.select_related('journal_entry', 'journal_entry__reversal_of')
        .order_by('journal_entry__date', 'journal_entry_id', 'id')
    )
    je_ids = {ln.journal_entry_id for ln in lines}
    # Reversals carry the party of the entry they reverse (follow the chain,
    # e.g. a reversal of a reversal, back to the original document).
    parent = {ln.journal_entry_id: ln.journal_entry.reversal_of_id for ln in lines}
    pending = {p for p in parent.values() if p and p not in parent}
    for _ in range(5):
        if not pending:
            break
        fetched = dict(JournalEntry.objects.filter(pk__in=pending).values_list('pk', 'reversal_of_id'))
        parent.update(fetched)
        pending = {p for p in fetched.values() if p and p not in parent}
    sources = _source_documents(set(parent) | {p for p in parent.values() if p})

    def _root_source(je_id):
        seen, cur, depth = set(), parent.get(je_id), 0
        while cur and cur not in seen:
            seen.add(cur)
            depth += 1
            if cur in sources:
                return depth, sources[cur]
            cur = parent.get(cur)
        return depth, None

    counter = defaultdict(set)
    for je_id, code, name in (
        JournalEntryLine.objects.filter(journal_entry_id__in=je_ids)
        .exclude(account=gl).values_list('journal_entry_id', 'account__code', 'account__name')
    ):
        counter[je_id].add(f'{code} - {name}')

    rows, balance = [], opening
    for ln in lines:
        je = ln.journal_entry
        if je.entry_type == 'opening':
            src = ('Opening Balance', '', '', '')
        else:
            src = sources.get(je.pk)
        if not src and je.reversal_of_id:
            depth, orig = _root_source(je.pk)
            if orig:
                prefix = 'Reversal of ' if depth % 2 else 'Re-instated '
                src = (prefix + orig[0], orig[1], orig[2], orig[3])
        doc_type, doc_no, party_type, party_name = src or (
            (je.get_entry_type_display() if hasattr(je, 'get_entry_type_display') else 'Journal'),
            '', '', '',
        )
        debit = ln.debit or Decimal('0.00')
        credit = ln.credit or Decimal('0.00')
        balance += debit - credit
        rows.append({
            'date': je.date,
            'entry_number': je.entry_number,
            'reference': je.reference or '',
            'direction': 'In' if debit > 0 else 'Out',
            'party_type': party_type,
            'party_name': party_name,
            'doc_type': doc_type,
            'doc_number': doc_no,
            'description': ln.description or je.description or '',
            'counter_account': ', '.join(sorted(counter.get(je.pk, ()))),
            'money_in': debit,
            'money_out': credit,
            'balance': balance,
            'status': je.get_status_display() if hasattr(je, 'get_status_display') else je.status,
            'reconciled': 'Yes' if ln.is_bank_reconciled else 'No',
        })
    return opening, rows, balance


COLUMNS = [
    ('Date', 'date', 12), ('Entry No', 'entry_number', 16), ('Reference', 'reference', 20),
    ('In / Out', 'direction', 8), ('Party Type', 'party_type', 11),
    ('Customer / Vendor', 'party_name', 32), ('Source Document', 'doc_type', 22),
    ('Document No', 'doc_number', 18), ('Description', 'description', 45),
    ('Counter Account', 'counter_account', 32), ('Money In', 'money_in', 14),
    ('Money Out', 'money_out', 14), ('Balance', 'balance', 15),
    ('Status', 'status', 10), ('Reconciled', 'reconciled', 10),
]
MONEY_KEYS = {'money_in', 'money_out', 'balance'}


def export_bank_account_transactions(bank_account, start_date=None, end_date=None, company_name=''):
    from .excel_exports import create_excel_response

    opening, rows, closing = bank_account_transactions(bank_account, start_date, end_date)

    wb = Workbook()
    ws = wb.active
    ws.title = (bank_account.name or 'Bank')[:31].replace('/', '-')
    ncol = len(COLUMNS)
    bold = Font(bold=True)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    ws.cell(row=1, column=1, value=f'{company_name + " — " if company_name else ""}Bank Account Transactions')
    ws.cell(row=1, column=1).font = Font(bold=True, size=14)
    info = [
        ('Bank Account', bank_account.name),
        ('Bank', bank_account.bank_name),
        ('Account No', bank_account.account_number or ''),
        ('IBAN', bank_account.iban or ''),
        ('GL Account', f'{bank_account.gl_account.code} - {bank_account.gl_account.name}'),
        ('Currency', bank_account.currency or 'AED'),
        ('Period', f'{start_date or "Beginning"} to {end_date or date.today().isoformat()}'),
    ]
    r = 2
    for k, v in info:
        ws.cell(row=r, column=1, value=k).font = bold
        ws.cell(row=r, column=2, value=v)
        r += 1

    r += 1
    header_row = r
    fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
    for c, (title, _k, width) in enumerate(COLUMNS, 1):
        cell = ws.cell(row=r, column=c, value=title)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = fill
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = width

    col_of = {k: i for i, (_t, k, _w) in enumerate(COLUMNS, 1)}
    r += 1
    ws.cell(row=r, column=col_of['description'], value='Opening balance').font = bold
    cell = ws.cell(row=r, column=col_of['balance'], value=float(opening))
    cell.number_format = MONEY_FMT
    cell.font = bold

    for row in rows:
        r += 1
        for c, (_t, key, _w) in enumerate(COLUMNS, 1):
            val = row[key]
            if key in MONEY_KEYS:
                val = float(val) if (val or key == 'balance') else None
            cell = ws.cell(row=r, column=c, value=val)
            if key in MONEY_KEYS:
                cell.number_format = MONEY_FMT
            elif key == 'date':
                cell.number_format = 'DD-MM-YYYY'

    total_in = sum((x['money_in'] for x in rows), Decimal('0.00'))
    total_out = sum((x['money_out'] for x in rows), Decimal('0.00'))
    r += 1
    ws.cell(row=r, column=col_of['description'], value='Totals / Closing balance').font = bold
    for key, val in (('money_in', total_in), ('money_out', total_out), ('balance', closing)):
        cell = ws.cell(row=r, column=col_of[key], value=float(val))
        cell.number_format = MONEY_FMT
        cell.font = bold

    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
    ws.auto_filter.ref = f'A{header_row}:{get_column_letter(ncol)}{r - 1}'

    safe = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in bank_account.name)[:40]
    response = create_excel_response(f'bank_transactions_{safe}_{date.today().isoformat()}.xlsx')
    wb.save(response)
    return response
