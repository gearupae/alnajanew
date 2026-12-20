"""
Shared Purchase Order PDF context + WeasyPrint rendering (used by po_pdf view and email attach).
"""
from django.template.loader import get_template

from apps.core.pdf_branding import compact_pdf_header_for_purchase_order, merge_pdf_branding_with_compact_header


def _number_to_words(n):
    ones = [
        '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
        'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
        'Seventeen', 'Eighteen', 'Nineteen',
    ]
    tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']
    if n < 20:
        return ones[n]
    if n < 100:
        return tens[n // 10] + ('' if n % 10 == 0 else ' ' + ones[n % 10])
    if n < 1000:
        return ones[n // 100] + ' Hundred' + ('' if n % 100 == 0 else ' and ' + _number_to_words(n % 100))
    if n < 1000000:
        return _number_to_words(n // 1000) + ' Thousand' + ('' if n % 1000 == 0 else ' ' + _number_to_words(n % 1000))
    if n < 1000000000:
        return (
            _number_to_words(n // 1000000) + ' Million'
            + ('' if n % 1000000 == 0 else ' ' + _number_to_words(n % 1000000))
        )
    return str(n)


def build_po_pdf_context(request, po, *, for_weasyprint=False):
    """Context dict for purchase/po_pdf.html (HTML or PDF)."""
    try:
        amount_whole = int(po.total_amount)
        amount_decimal = int((po.total_amount - amount_whole) * 100)
        amount_words = _number_to_words(amount_whole)
        if amount_decimal > 0:
            amount_words += f' and {amount_decimal}/100'
        amount_words += ' Dirhams Only'
    except Exception:
        amount_words = ''

    # Build the VAT summary from the discounted line amounts so the per-rate VAT
    # reconciles with the (discounted) stored totals when a discount is applied.
    items = list(po.items.all())
    line_amounts, _subtotal, _discount = po.discounted_line_amounts(items)
    vat_summary = {}
    for item, (line_net, line_vat) in zip(items, line_amounts):
        rate = float(item.vat_rate)
        if rate not in vat_summary:
            vat_summary[rate] = {'taxable': 0, 'vat': 0}
        vat_summary[rate]['taxable'] += float(line_net)
        vat_summary[rate]['vat'] += float(line_vat)

    from apps.core.document_signatures import pdf_signature_context

    from .po_terms import po_terms_for_pdf

    return merge_pdf_branding_with_compact_header(
        request,
        {
            'po': po,
            'amount_words': amount_words,
            'vat_summary': vat_summary,
            'po_terms_text': po_terms_for_pdf(po),
            'is_pdf': True,
            **pdf_signature_context(request, po, for_weasyprint=for_weasyprint),
        },
        compact_pdf_header_for_purchase_order(po),
        for_weasyprint=for_weasyprint,
    )


def render_po_pdf_bytes(request, po):
    """
    Render PO as PDF bytes using WeasyPrint.
    Returns (pdf_bytes, None) on success, or (None, error_message) on failure.
    """
    try:
        import weasyprint  # noqa: F401
        from apps.core.pdf_branding import write_weasyprint_pdf
    except ImportError:
        return None, 'WeasyPrint is not installed; cannot generate PDF for email.'

    context = build_po_pdf_context(request, po, for_weasyprint=True)
    template = get_template('purchase/po_pdf.html')
    html_string = template.render(context)
    pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
    return pdf, None
