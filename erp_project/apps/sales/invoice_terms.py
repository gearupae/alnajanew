"""Invoice terms & conditions: default template fallback and sync."""

import re

from django.db.models import Q

from apps.core.html_text import html_to_plain_breaks


def default_invoice_terms_body():
    from apps.settings_app.models import InvoiceTermsTemplate

    return html_to_plain_breaks(InvoiceTermsTemplate.get_default_body() or '')


def _norm_company_line(value: str) -> str:
    text = (value or '').upper()
    text = text.replace('PIPE LINE', 'PIPELINE')
    text = re.sub(r'[^A-Z0-9]+', '', text)
    return text


def strip_trailing_company_signoff(text: str, company_name: str = '') -> str:
    """Drop a trailing company-name line so it is not repeated under the stamp."""
    if not text:
        return ''
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    company_norm = _norm_company_line(company_name)

    def is_company_signoff(line: str) -> bool:
        raw = line.strip()
        if not raw:
            return False
        norm = _norm_company_line(raw)
        if any(token in norm for token in ('TITLE', 'BANK', 'ACCOUNT', 'IBAN', 'SWIFT', 'CURRENCY')):
            return False
        if company_norm and (
            norm == company_norm
            or norm.endswith(company_norm)
            or company_norm.endswith(norm)
        ):
            return True
        return 'NAJAH' in norm and 'PIPELINE' in norm

    while lines:
        last = lines[-1].strip()
        if not last:
            lines.pop()
            continue
        if is_company_signoff(last):
            lines.pop()
            continue
        break
    return '\n'.join(lines).rstrip()


def invoice_terms_for_pdf(invoice):
    """Invoice-specific terms if set, otherwise the current default template."""
    own = html_to_plain_breaks(getattr(invoice, 'terms_and_conditions', None) or '')
    text = own or default_invoice_terms_body()
    if getattr(invoice, 'show_stamp_on_pdf', False):
        from apps.settings_app.models import CompanySettings

        company_name = ''
        try:
            company_name = CompanySettings.get_settings().company_name or ''
        except Exception:
            company_name = ''
        text = strip_trailing_company_signoff(text, company_name)
    return text


def apply_default_invoice_terms_to_invoices(new_body, previous_body=None):
    """
    Copy the default terms template onto invoices that have no terms,
    or that still have the previous default text.
    """
    from apps.sales.models import Invoice

    new_body = html_to_plain_breaks(new_body or '')
    match = Q(terms_and_conditions='') | Q(terms_and_conditions__isnull=True)
    if previous_body:
        prev = html_to_plain_breaks(previous_body)
        if prev:
            match |= Q(terms_and_conditions=previous_body) | Q(terms_and_conditions=prev)
    return Invoice.objects.filter(match).update(terms_and_conditions=new_body)
