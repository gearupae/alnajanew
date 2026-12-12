from django import template

from apps.crm.customer_compliance import customer_activation_blocking_labels

register = template.Library()


@register.filter
def customer_activation_complete(customer):
    if not customer:
        return True
    return len(customer_activation_blocking_labels(customer)) == 0


@register.filter
def file_basename(file_field):
    """Last path segment of an uploaded file for display."""
    if not file_field:
        return ''
    name = getattr(file_field, 'name', None) or str(file_field)
    return name.rsplit('/', 1)[-1] if name else ''
