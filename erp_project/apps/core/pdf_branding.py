"""Company letterhead data for HTML / WeasyPrint PDFs (Settings → Company)."""

from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings

from apps.settings_app.models import CompanySettings
import re


def split_company_display_name(company_name: str) -> tuple[str, str]:
    """e.g. AL NAJAH PIPELINE INSTALLATION → (AL NAJAH, PIPELINE INSTALLATION)."""
    name = (company_name or '').strip()
    if not name:
        return '', ''
    match = re.match(r'^(.+?)\s+(PIPELINE\s+.+)$', name, re.IGNORECASE)
    if match:
        primary = match.group(1).strip()
        tagline = match.group(2).strip().upper()
        return primary, tagline
    words = name.split()
    if len(words) >= 3:
        return ' '.join(words[:2]), ' '.join(words[2:]).upper()
    if len(words) == 2:
        return words[0], words[1].upper()
    return name, ''


def pdf_website_display(url: str) -> str:
    raw = (url or '').strip()
    if not raw:
        return ''
    return re.sub(r'^https?://', '', raw, flags=re.IGNORECASE).rstrip('/')


def pdf_media_absolute_url(request, file_field, *, for_weasyprint: bool = False) -> str:
    if not file_field:
        return ''
    url = file_field.url
    if url.startswith(('http://', 'https://')):
        return url
    if not for_weasyprint:
        return request.build_absolute_uri(url)
    try:
        path = file_field.path
        if path and os.path.isfile(path):
            return Path(path).resolve().as_uri()
    except (ValueError, NotImplementedError):
        pass
    return request.build_absolute_uri(url)


def pdf_static_absolute_url(request, relative_path: str, *, for_weasyprint: bool = False) -> str:
    """Absolute URL for a file under STATICFILES_DIRS / STATIC_ROOT (WeasyPrint needs file://)."""
    rel = (relative_path or '').lstrip('/')
    if not rel:
        return ''
    candidates = [Path(settings.BASE_DIR) / 'static' / rel]
    static_root = getattr(settings, 'STATIC_ROOT', None)
    if static_root:
        candidates.append(Path(static_root) / rel)
    fs = next((p for p in candidates if p.is_file()), None)
    if for_weasyprint and fs:
        return fs.resolve().as_uri()
    url = settings.STATIC_URL.rstrip('/') + '/' + rel
    if request is not None and not url.startswith(('http://', 'https://')):
        return request.build_absolute_uri(url)
    return url


def build_company_pdf_branding_context(request, *, for_weasyprint: bool = False) -> dict:
    """Merge into any PDF template context as {{ company }}, logo URLs, etc."""
    company = CompanySettings.get_settings()
    kw = {'for_weasyprint': for_weasyprint}
    logo_absolute_url = pdf_media_absolute_url(request, company.logo, **kw)
    pdf_stamp_url = pdf_media_absolute_url(request, company.estimate_pdf_stamp_image, **kw)
    pdf_footer_badge_url = pdf_media_absolute_url(request, company.estimate_pdf_footer_image, **kw)
    invoice_stamp_url = pdf_media_absolute_url(request, company.invoice_stamp_image, **kw)
    pdf_show_watermark = bool(company.show_pdf_watermark)
    pdf_watermark_url = ''
    pdf_watermark_page_url = ''
    if pdf_show_watermark:
        pdf_watermark_url = pdf_media_absolute_url(request, company.pdf_watermark_image, **kw)
        if not pdf_watermark_url:
            pdf_watermark_url = pdf_static_absolute_url(
                request, 'img/letterhead/watermark.png', **kw
            )
            pdf_watermark_page_url = pdf_static_absolute_url(
                request, 'img/letterhead/watermark-page.png', **kw
            )
        else:
            pdf_watermark_page_url = pdf_watermark_url
    pdf_letterhead_top_url = pdf_static_absolute_url(
        request, 'img/letterhead/header-top.png', **kw
    )
    pdf_letterhead_pin_url = pdf_static_absolute_url(
        request, 'img/letterhead/icon-pin.png', **kw
    )
    pdf_letterhead_phone_url = pdf_static_absolute_url(
        request, 'img/letterhead/icon-phone.png', **kw
    )
    pdf_letterhead_email_url = pdf_static_absolute_url(
        request, 'img/letterhead/icon-email.png', **kw
    )
    pdf_letterhead_web_url = pdf_static_absolute_url(
        request, 'img/letterhead/icon-web.png', **kw
    )
    pdf_letterhead_cyan_bar_url = pdf_static_absolute_url(
        request, 'img/letterhead/footer-cyan-bar.png', **kw
    )
    pdf_letterhead_footer_img_url = pdf_static_absolute_url(
        request, 'img/letterhead/footer-bottom.png', **kw
    )
    stationery_logo = pdf_static_absolute_url(
        request, 'img/letterhead/logo-alnajah.png', **kw
    )
    # Same Inter files for HTML print and WeasyPrint download (Segoe UI is not on Linux).
    pdf_font_regular_url = pdf_static_absolute_url(request, 'fonts/Inter-Regular.ttf', **kw)
    pdf_font_medium_url = pdf_static_absolute_url(request, 'fonts/Inter-Medium.ttf', **kw)
    pdf_font_semibold_url = pdf_static_absolute_url(request, 'fonts/Inter-SemiBold.ttf', **kw)
    pdf_font_bold_url = pdf_static_absolute_url(request, 'fonts/Inter-Bold.ttf', **kw)
    pdf_font_extrabold_url = pdf_static_absolute_url(
        request, 'fonts/Inter-ExtraBold.ttf', **kw
    )

    if not logo_absolute_url:
        logo_absolute_url = stationery_logo
    if not logo_absolute_url:
        static_logo = os.path.join(settings.BASE_DIR, 'static', 'logo.png')
        if os.path.isfile(static_logo):
            if for_weasyprint:
                logo_absolute_url = Path(static_logo).resolve().as_uri()
            elif request is not None:
                logo_absolute_url = request.build_absolute_uri(settings.STATIC_URL + 'logo.png')

    footer_services = (company.pdf_footer_services or '').strip() or (
        'Central Tank Systems | Manifold Systems | Gas Detection Systems | Annual Maintenance'
    )
    header_subtitle = (company.pdf_letterhead_subtitle or '').strip() or (
        'Approved by the Directorate of Civil Defence'
    )
    header_subtitle_ar = (company.pdf_letterhead_subtitle_ar or '').strip() or (
        'النجاح لتركيب خطوط الأنابيب'
    )
    services_badge = (company.pdf_services_badge_label or '').strip() or 'LPG Services'

    phones = []
    if company.phone:
        for part in company.phone.replace(';', ',').split(','):
            p = part.strip()
            if p:
                phones.append(p)

    company_primary, company_tagline = split_company_display_name(company.company_name)
    phone_display = ', '.join(phones) if phones else (company.phone or '').strip()

    return {
        'company': company,
        'logo_absolute_url': logo_absolute_url,
        'pdf_letterhead_top_url': pdf_letterhead_top_url,
        'pdf_letterhead_pin_url': pdf_letterhead_pin_url,
        'pdf_letterhead_phone_url': pdf_letterhead_phone_url,
        'pdf_letterhead_email_url': pdf_letterhead_email_url,
        'pdf_letterhead_web_url': pdf_letterhead_web_url,
        'pdf_letterhead_cyan_bar_url': pdf_letterhead_cyan_bar_url,
        'pdf_letterhead_footer_img_url': pdf_letterhead_footer_img_url,
        'pdf_stamp_url': pdf_stamp_url,
        'pdf_footer_badge_url': pdf_footer_badge_url,
        'invoice_stamp_url': invoice_stamp_url,
        'pdf_show_watermark': pdf_show_watermark,
        'pdf_watermark_url': pdf_watermark_url,
        'pdf_watermark_page_url': pdf_watermark_page_url,
        'pdf_font_regular_url': pdf_font_regular_url,
        'pdf_font_medium_url': pdf_font_medium_url,
        'pdf_font_semibold_url': pdf_font_semibold_url,
        'pdf_font_bold_url': pdf_font_bold_url,
        'pdf_font_extrabold_url': pdf_font_extrabold_url,
        'pdf_header_subtitle': header_subtitle,
        'pdf_header_subtitle_ar': header_subtitle_ar,
        'pdf_footer_services': footer_services,
        'pdf_footer_service_items': [s.strip() for s in footer_services.split('|') if s.strip()],
        'pdf_company_phones': phones,
        'pdf_company_phone_display': phone_display,
        'pdf_company_name_primary': company_primary,
        'pdf_company_name_tagline': company_tagline,
        'pdf_website_display': pdf_website_display(company.website),
        'pdf_lpg_badge_label': services_badge,
    }


def write_weasyprint_pdf(html_string: str, base_url: str) -> bytes:
    """Render HTML to PDF with @font-face files resolved (same typeface as print HTML)."""
    from weasyprint import HTML

    try:
        from weasyprint.text.fonts import FontConfiguration
    except ImportError:
        return HTML(string=html_string, base_url=base_url).write_pdf()
    font_config = FontConfiguration()
    return HTML(string=html_string, base_url=base_url).write_pdf(font_config=font_config)


def merge_pdf_branding(request, context: dict, *, for_weasyprint: bool = False) -> dict:
    out = dict(context)
    out.update(build_company_pdf_branding_context(request, for_weasyprint=for_weasyprint))
    out.setdefault('pdf_image_1_url', out.get('pdf_stamp_url', ''))
    out.setdefault('pdf_image_2_url', out.get('pdf_footer_badge_url', ''))
    out['for_weasyprint'] = bool(for_weasyprint)
    return out


def pdf_fmt_date(value) -> str:
    if value is None or value == '':
        return '—'
    if hasattr(value, 'strftime'):
        return value.strftime('%d/%m/%Y')
    return str(value)


def pdf_meta_row(label, value, *, stack: bool = False) -> dict:
    return {'label': label, 'value': value, 'stack': stack}


def compact_pdf_header_context(
    *,
    heading: str,
    number: str,
    party=None,
    to_label: str = 'To',
    details_heading: str = 'Details',
    meta_rows: list | None = None,
) -> dict:
    """Proforma-style compact header (company row + party / meta split)."""
    return {
        'document_heading': heading,
        'document_number': number,
        'pdf_party': party,
        'pdf_to_label': to_label,
        'pdf_details_heading': details_heading,
        'pdf_header_meta_rows': meta_rows or [],
    }


def compact_pdf_header_for_invoice(invoice) -> dict:
    rows = [
        pdf_meta_row('Invoice date', pdf_fmt_date(invoice.invoice_date)),
    ]
    if invoice.due_date:
        rows.append(pdf_meta_row('Due date', pdf_fmt_date(invoice.due_date)))
    company_trn = (CompanySettings.get_settings().tax_id or '').strip()
    if company_trn:
        rows.append(pdf_meta_row('Company TRN', company_trn))
    if invoice.estimate_id:
        rows.append(pdf_meta_row('Estimate ref', invoice.estimate.estimate_number))
    salesman = ''
    customer = getattr(invoice, 'customer', None)
    if customer is not None:
        salesman = (getattr(customer, 'assigned_salesman_label', None) or '').strip()
    rows.append(pdf_meta_row('Salesman', salesman or '—'))
    return compact_pdf_header_context(
        heading=(invoice.document_title or 'TAX INVOICE').strip(),
        number=invoice.invoice_number,
        party=invoice.customer,
        to_label='To',
        details_heading='Invoice details',
        meta_rows=rows,
    )


def compact_pdf_header_for_payment_receipt(invoice, payment) -> dict:
    rows = [
        pdf_meta_row('Receipt date', pdf_fmt_date(payment.payment_date)),
        pdf_meta_row('Payment method', payment.get_payment_method_display()),
    ]
    if payment.bank_account_id:
        rows.append(pdf_meta_row('Bank / account', payment.bank_account.name))
    rows.append(pdf_meta_row('Against invoice', invoice.invoice_number))
    if payment.reference:
        rows.append(pdf_meta_row('Reference', payment.reference))
    rows.append(pdf_meta_row('Status', payment.get_status_display()))
    if payment.journal_entry_id:
        rows.append(pdf_meta_row('Journal entry', payment.journal_entry.entry_number))
    return compact_pdf_header_context(
        heading='RECEIPT VOUCHER',
        number=payment.payment_number,
        party=invoice.customer,
        to_label='Received from',
        details_heading='Receipt details',
        meta_rows=rows,
    )


def compact_pdf_header_for_bill_payment(bill, payment) -> dict:
    rows = [
        pdf_meta_row('Payment date', pdf_fmt_date(payment.payment_date)),
        pdf_meta_row('Payment method', payment.get_payment_method_display()),
    ]
    if payment.bank_account_id:
        rows.append(pdf_meta_row('Bank / account', payment.bank_account.name))
    if payment.cheque_number:
        rows.append(pdf_meta_row('Cheque #', payment.cheque_number))
    rows.append(pdf_meta_row('Against bill', bill.bill_number))
    if getattr(bill, 'vendor_invoice_number', ''):
        rows.append(pdf_meta_row('Vendor invoice', bill.vendor_invoice_number))
    if payment.reference:
        rows.append(pdf_meta_row('Reference', payment.reference))
    rows.append(pdf_meta_row('Status', payment.get_status_display()))
    if payment.journal_entry_id:
        rows.append(pdf_meta_row('Journal entry', payment.journal_entry.entry_number))
    return compact_pdf_header_context(
        heading='PAYMENT VOUCHER',
        number=payment.payment_number,
        party=bill.vendor,
        to_label='Paid to',
        details_heading='Payment details',
        meta_rows=rows,
    )


def compact_pdf_header_for_purchase_order(po) -> dict:
    rows = [
        pdf_meta_row('Order date', pdf_fmt_date(po.order_date)),
        pdf_meta_row('Expected delivery', pdf_fmt_date(po.expected_delivery_date)),
        pdf_meta_row('Status', po.get_status_display()),
    ]
    if getattr(po.vendor, 'vendor_number', None):
        rows.append(pdf_meta_row('Supplier ID', po.vendor.vendor_number))
    if po.purchase_request_id:
        rows.append(pdf_meta_row('Purchase request', po.purchase_request.pr_number))
    if po.service_request_id:
        rows.append(pdf_meta_row('Service request', po.service_request.sr_number))
    vendor_terms = getattr(po.vendor, 'payment_terms', None) if po.vendor_id else None
    if vendor_terms:
        rows.append(pdf_meta_row('Payment terms', vendor_terms))
    return compact_pdf_header_context(
        heading='PURCHASE ORDER',
        number=po.po_number,
        party=po.vendor,
        to_label='Supplier',
        details_heading='Order details',
        meta_rows=rows,
    )


def compact_pdf_header_for_purchase_request(pr) -> dict:
    rows = [
        pdf_meta_row('Date', pdf_fmt_date(pr.date)),
        pdf_meta_row('Required by', pdf_fmt_date(pr.required_by_date)),
        pdf_meta_row('Priority', pr.get_priority_display()),
        pdf_meta_row('Status', pr.get_status_display()),
        pdf_meta_row(
            'Requested by',
            pr.requested_by.get_full_name() if pr.requested_by else '—',
        ),
    ]
    party = pr.vendor if pr.vendor_id else None
    return compact_pdf_header_context(
        heading='PURCHASE REQUEST',
        number=pr.pr_number,
        party=party,
        to_label='Vendor' if party else 'Request',
        details_heading='Request details',
        meta_rows=rows,
    )


def compact_pdf_header_for_debit_note(debit_note) -> dict:
    rows = [
        pdf_meta_row('Issue date', pdf_fmt_date(debit_note.issue_date)),
        pdf_meta_row(
            'Original bill',
            f'{debit_note.original_bill.bill_number} ({pdf_fmt_date(debit_note.original_bill.bill_date)})',
        ),
    ]
    if debit_note.vendor_credit_note_ref:
        rows.append(
            pdf_meta_row(
                'Vendor credit note',
                f'{debit_note.vendor_credit_note_ref} ({pdf_fmt_date(debit_note.vendor_credit_note_date)})',
            )
        )
    rows.append(pdf_meta_row('Reason', debit_note.get_reason_display()))
    if debit_note.vendor_trn:
        rows.append(pdf_meta_row('Vendor TRN', debit_note.vendor_trn))
    return compact_pdf_header_context(
        heading='DEBIT NOTE',
        number=debit_note.number,
        party=debit_note.vendor,
        to_label='Supplier',
        details_heading='Debit note details',
        meta_rows=rows,
    )


def compact_pdf_header_for_customer_advance(advance) -> dict:
    rows = [
        pdf_meta_row('Receipt date', pdf_fmt_date(advance.date)),
        pdf_meta_row('Status', advance.get_status_display()),
    ]
    if advance.bank_account_id:
        rows.append(pdf_meta_row('Bank / account', advance.bank_account.name))
    if advance.reference:
        rows.append(pdf_meta_row('Reference', advance.reference))
    if advance.journal_entry_id:
        rows.append(pdf_meta_row('Journal entry', advance.journal_entry.entry_number))
    return compact_pdf_header_context(
        heading='RECEIPT VOUCHER',
        number=advance.advance_number,
        party=advance.customer,
        to_label='Received from',
        details_heading='Receipt details',
        meta_rows=rows,
    )


def compact_pdf_header_for_credit_note(credit_note) -> dict:
    rows = [
        pdf_meta_row('Issue date', pdf_fmt_date(credit_note.issue_date)),
        pdf_meta_row(
            'Original invoice',
            f'{credit_note.original_invoice.invoice_number} ({pdf_fmt_date(credit_note.original_invoice.invoice_date)})',
        ),
        pdf_meta_row('Trigger event', pdf_fmt_date(credit_note.trigger_event_date)),
        pdf_meta_row('Reason', credit_note.get_reason_display()),
    ]
    if credit_note.customer_trn:
        rows.append(pdf_meta_row('Customer TRN', credit_note.customer_trn))
    return compact_pdf_header_context(
        heading='TAX CREDIT NOTE',
        number=credit_note.number,
        party=credit_note.customer,
        to_label='Customer',
        details_heading='Credit note details',
        meta_rows=rows,
    )


def compact_pdf_header_for_contract(contract) -> dict:
    type_names = ', '.join(t.name for t in contract.contract_types.all())
    rows = [
        pdf_meta_row('Title', contract.name),
        pdf_meta_row('Start date', pdf_fmt_date(contract.start_date)),
        pdf_meta_row('End date', pdf_fmt_date(contract.end_date)),
        pdf_meta_row('Reminder', f'{contract.remind_before_days} days before end'),
        pdf_meta_row('Status', contract.get_status_display()),
        pdf_meta_row('Types', type_names or '—'),
    ]
    if contract.project_id:
        rows.append(pdf_meta_row('Project', contract.project.project_code))
    return compact_pdf_header_context(
        heading='CONTRACT',
        number=contract.contract_number,
        party=contract.customer,
        to_label='Customer',
        details_heading='Contract details',
        meta_rows=rows,
    )


def compact_pdf_header_for_delivery_note(
    project,
    *,
    note_number: str,
    note_date,
    extra_rows: list | None = None,
) -> dict:
    rows = [
        pdf_meta_row('Delivery note date', pdf_fmt_date(note_date)),
        pdf_meta_row('Project code', project.project_code),
        pdf_meta_row('Project name', project.name),
    ]
    if project.manager_id:
        rows.append(
            pdf_meta_row(
                'Project manager',
                project.manager.get_full_name() or project.manager.username,
            )
        )
    if extra_rows:
        rows.extend(extra_rows)
    return compact_pdf_header_context(
        heading='DELIVERY NOTE',
        number=note_number,
        party=project.customer,
        to_label='Deliver to',
        details_heading='Delivery details',
        meta_rows=rows,
    )


def compact_pdf_header_for_project_report(project, report: dict) -> dict:
    rows = [
        pdf_meta_row('Project name', project.name),
        pdf_meta_row('Status', project.get_status_display()),
        pdf_meta_row('Start', pdf_fmt_date(project.start_date)),
        pdf_meta_row('End', pdf_fmt_date(project.end_date)),
    ]
    if project.manager_id:
        rows.append(
            pdf_meta_row(
                'Manager',
                project.manager.get_full_name() or project.manager.username,
            )
        )
    rows.append(
        pdf_meta_row(
            'Progress (tasks)',
            f'{project.task_progress_percent}% ({project.completed_tasks}/{project.total_tasks})',
        )
    )
    estimate = report.get('estimate')
    if estimate is not None:
        rows.append(pdf_meta_row('Source estimate', estimate.estimate_number))
    contract_value = report.get('contract_value') or 0
    if contract_value > 0:
        rows.append(pdf_meta_row('Contract value', f'AED {contract_value:,.2f}'))
    budget = report.get('budget') or 0
    if budget > 0:
        rows.append(pdf_meta_row('Budget (base)', f'AED {budget:,.2f}'))
    return compact_pdf_header_context(
        heading='PROJECT REPORT',
        number=project.project_code,
        party=project.customer,
        to_label='Customer',
        details_heading='Project details',
        meta_rows=rows,
    )


def compact_pdf_header_for_project(
    project,
    *,
    heading: str,
    number: str,
    extra_rows: list | None = None,
) -> dict:
    rows = [
        pdf_meta_row('Project name', project.name),
        pdf_meta_row('Status', project.get_status_display()),
    ]
    if project.start_date:
        rows.append(pdf_meta_row('Start', pdf_fmt_date(project.start_date)))
    if project.end_date:
        rows.append(pdf_meta_row('End', pdf_fmt_date(project.end_date)))
    if extra_rows:
        rows.extend(extra_rows)
    return compact_pdf_header_context(
        heading=heading,
        number=number,
        party=project.customer,
        to_label='Customer',
        details_heading='Details',
        meta_rows=rows,
    )


def merge_pdf_branding_with_compact_header(request, context: dict, header: dict, *, for_weasyprint: bool = False) -> dict:
    merged = merge_pdf_branding(request, context, for_weasyprint=for_weasyprint)
    merged.update(header)
    return merged
