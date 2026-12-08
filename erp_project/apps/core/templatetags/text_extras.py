from django import template

from apps.core.html_text import html_to_plain_breaks as _html_to_plain_breaks
from apps.core.html_text import to_rich_html as _to_rich_html

register = template.Library()


@register.filter(name='html_to_plain_breaks')
def html_to_plain_breaks(value):
    """Show stored HTML terms as plain paragraphs (no visible tags)."""
    return _html_to_plain_breaks(value)


@register.filter(name='rich_linebreaks', is_safe=True)
def rich_linebreaks(value):
    """Show stored terms with line breaks and bold text."""
    return _to_rich_html(value)
