from django import template

from apps.core.html_text import html_to_plain_breaks as _html_to_plain_breaks

register = template.Library()


@register.filter(name='html_to_plain_breaks')
def html_to_plain_breaks(value):
    """Show stored HTML terms as plain paragraphs (no visible tags)."""
    return _html_to_plain_breaks(value)
