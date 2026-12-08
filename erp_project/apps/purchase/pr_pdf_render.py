"""Purchase Request PDF context + WeasyPrint rendering."""
from django.template.loader import get_template

from apps.core.pdf_branding import compact_pdf_header_for_purchase_request, merge_pdf_branding_with_compact_header


def build_pr_pdf_context(request, pr, *, for_weasyprint=False):
    """Context dict for purchase/pr_pdf.html (HTML or PDF)."""
    return merge_pdf_branding_with_compact_header(
        request,
        {
            'pr': pr,
            'is_pdf': True,
        },
        compact_pdf_header_for_purchase_request(pr),
        for_weasyprint=for_weasyprint,
    )


def render_pr_pdf_bytes(request, pr):
    """
    Render PR as PDF bytes using WeasyPrint.
    Returns (pdf_bytes, None) on success, or (None, error_message) on failure.
    """
    try:
        import weasyprint  # noqa: F401
        from apps.core.pdf_branding import write_weasyprint_pdf
    except ImportError:
        return None, 'WeasyPrint is not installed; cannot generate PDF.'

    context = build_pr_pdf_context(request, pr, for_weasyprint=True)
    template = get_template('purchase/pr_pdf.html')
    html_string = template.render(context)
    pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
    return pdf, None
