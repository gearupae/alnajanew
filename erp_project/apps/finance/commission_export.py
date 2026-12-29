"""Excel export for Finance → Commission."""
from __future__ import annotations

import io
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

MONEY_FMT = '#,##0.00'
HEADER_FILL = PatternFill('solid', fgColor='1E3A5F')
HEADER_FONT = Font(color='FFFFFF', bold=True, size=11)
TITLE_FONT = Font(bold=True, size=14)
LABEL_FONT = Font(bold=True)
THIN = Side(style='thin', color='CCCCCC')
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def _money(value) -> float:
    return float(value or Decimal('0.00'))


def _period_label(month_first) -> str:
    if not month_first:
        return 'All dates'
    return month_first.strftime('%B %Y')


def _style_header(ws, row, headers):
    for col, label in enumerate(headers, start=1):
        cell = ws.cell(row=row, column=col, value=label)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.border = BORDER
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)


def _write_row(ws, row, values, *, money_cols=()):
    for col, value in enumerate(values, start=1):
        cell = ws.cell(row=row, column=col, value=value)
        cell.border = BORDER
        cell.alignment = Alignment(vertical='center')
        if col in money_cols:
            cell.number_format = MONEY_FMT
            cell.alignment = Alignment(horizontal='right', vertical='center')


def _set_widths(ws, widths):
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width


def _write_title(ws, title, period, subtitle=''):
    ws['A1'] = title
    ws['A1'].font = TITLE_FONT
    ws['A2'] = f'Period: {period}'
    if subtitle:
        ws['A3'] = subtitle
        return 5
    return 4


def export_all_salesmen_xlsx(report_rows, totals, *, month_first=None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = 'All salesmen'
    start = _write_title(ws, 'Commission — all salesmen', _period_label(month_first))
    headers = [
        'Salesman',
        'Code',
        'Invoices',
        'Invoice paid (AED)',
        'Advances',
        'Advance amount (AED)',
        'Invoice paid + advances (AED)',
    ]
    _style_header(ws, start, headers)
    row_num = start
    for row in report_rows:
        row_num += 1
        emp = row['employee']
        _write_row(
            ws,
            row_num,
            [
                emp.full_name,
                emp.employee_code,
                row['invoice_count'],
                _money(row['invoice_paid']),
                row['advance_count'],
                _money(row['advance_total']),
                _money(row['combined_total']),
            ],
            money_cols={4, 6, 7},
        )
    if totals:
        row_num += 1
        _write_row(
            ws,
            row_num,
            [
                'Total',
                '',
                totals['invoice_count'],
                _money(totals['invoice_paid']),
                totals['advance_count'],
                _money(totals['advance_total']),
                _money(totals['combined_total']),
            ],
            money_cols={4, 6, 7},
        )
        for col in range(1, 8):
            ws.cell(row=row_num, column=col).font = LABEL_FONT
    _set_widths(ws, [28, 18, 12, 20, 12, 22, 30])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_salesman_xlsx(report, *, month_first=None, salesman_label='') -> bytes:
    wb = Workbook()
    summary = wb.active
    summary.title = 'Summary'
    start = _write_title(
        summary,
        'Commission',
        _period_label(month_first),
        salesman_label,
    )
    _style_header(summary, start, ['Item', 'Amount (AED)'])
    summary_rows = [
        ('Invoice total', _money(report['invoice_total'])),
        ('Invoice paid', _money(report['invoice_paid'])),
        ('Customer advances', _money(report['advance_total'])),
        ('Invoice paid + advances', _money(report['combined_total'])),
    ]
    for offset, (label, amount) in enumerate(summary_rows, start=1):
        _write_row(summary, start + offset, [label, amount], money_cols={2})
    _set_widths(summary, [28, 18])

    invoices = wb.create_sheet('Invoices')
    inv_start = _write_title(invoices, 'Assigned invoices', _period_label(month_first), salesman_label)
    inv_headers = ['Invoice #', 'Date', 'Customer', 'Status', 'Total (AED)', 'Paid (AED)', 'Balance (AED)']
    _style_header(invoices, inv_start, inv_headers)
    row_num = inv_start
    for invoice in report['invoices']:
        row_num += 1
        _write_row(
            invoices,
            row_num,
            [
                invoice.invoice_number,
                invoice.invoice_date.strftime('%d/%m/%Y') if invoice.invoice_date else '',
                str(invoice.customer),
                invoice.get_status_display(),
                _money(invoice.total_amount),
                _money(invoice.paid_amount),
                _money(invoice.balance),
            ],
            money_cols={5, 6, 7},
        )
    if report['invoices']:
        row_num += 1
        _write_row(
            invoices,
            row_num,
            [
                'Total',
                '',
                '',
                '',
                _money(report['invoice_total']),
                _money(report['invoice_paid']),
                _money(report['invoice_balance']),
            ],
            money_cols={5, 6, 7},
        )
        for col in range(1, 8):
            invoices.cell(row=row_num, column=col).font = LABEL_FONT
    _set_widths(invoices, [18, 14, 36, 14, 16, 16, 16])

    advances = wb.create_sheet('Advances')
    adv_start = _write_title(advances, 'Assigned customer advances', _period_label(month_first), salesman_label)
    adv_headers = [
        'Advance #',
        'Date',
        'Customer',
        'Project',
        'Method',
        'Amount (AED)',
        'VAT (AED)',
        'Total (AED)',
        'Applied (AED)',
        'Status',
    ]
    _style_header(advances, adv_start, adv_headers)
    row_num = adv_start
    for adv in report['advances']:
        row_num += 1
        _write_row(
            advances,
            row_num,
            [
                adv.advance_number,
                adv.date.strftime('%d/%m/%Y') if adv.date else '',
                str(adv.customer),
                adv.project.project_code if adv.project_id else '',
                adv.get_payment_method_display(),
                _money(adv.amount),
                _money(adv.vat_amount),
                _money(adv.total_amount),
                _money(adv.applied_amount),
                adv.get_status_display(),
            ],
            money_cols={6, 7, 8, 9},
        )
    if report['advances']:
        row_num += 1
        _write_row(
            advances,
            row_num,
            [
                'Total',
                '',
                '',
                '',
                '',
                _money(report['advance_amount']),
                _money(report['advance_vat']),
                _money(report['advance_total']),
                _money(report['advance_applied']),
                '',
            ],
            money_cols={6, 7, 8, 9},
        )
        for col in range(1, 11):
            advances.cell(row=row_num, column=col).font = LABEL_FONT
    _set_widths(advances, [18, 14, 36, 16, 16, 16, 14, 16, 16, 12])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
