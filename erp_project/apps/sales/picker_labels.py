"""Labels for sales form Select2 / project dropdowns."""


def invoice_project_option_label(project_row) -> str:
    """From a .values() row with customer__company / customer__name."""
    company = (project_row.get('customer__company') or '').strip()
    name = (project_row.get('customer__name') or '').strip()
    customer_label = company or name
    code = project_row.get('project_code') or ''
    if customer_label:
        return f'{code} — {customer_label}'
    return code


def invoice_project_choice_label(project) -> str:
    customer = getattr(project, 'customer', None)
    customer_label = ''
    if customer:
        customer_label = (customer.company or '').strip() or (customer.name or '').strip()
    code = project.project_code or ''
    if customer_label:
        return f'{code} — {customer_label}'
    return code


def _active_estimates_for_project(project):
    cached = getattr(project, '_prefetched_estimates_active', None)
    if cached is not None:
        return cached
    return list(
        project.estimates.filter(is_active=True).order_by('-date', '-pk')[:8]
    )


def estimate_project_choice_label(project) -> str:
    """Project picker on quotation form: code + linked quotation number(s)."""
    code = (project.project_code or '').strip()
    estimates = _active_estimates_for_project(project)
    if estimates:
        quotes = ', '.join(est.display_estimate_number for est in estimates)
        return f'{code} — {quotes}' if code else quotes
    name = (project.name or '').strip()
    if code and name:
        return f'{code} — {name}'
    return code or name or str(project.pk)
