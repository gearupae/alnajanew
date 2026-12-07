"""Invoice terms & conditions: default template fallback and sync."""

from django.db.models import Q

from apps.core.html_text import html_to_plain_breaks


def default_invoice_terms_body():
    from apps.settings_app.models import InvoiceTermsTemplate

    return html_to_plain_breaks(InvoiceTermsTemplate.get_default_body() or '')


def invoice_terms_for_pdf(invoice):
    """Invoice-specific terms if set, otherwise the current default template."""
    own = html_to_plain_breaks(getattr(invoice, 'terms_and_conditions', None) or '')
    return own or default_invoice_terms_body()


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
