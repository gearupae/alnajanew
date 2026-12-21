"""Template tags so host pages need only a one-line include (keeps views untouched).

Implemented with simple_tag + render_to_string (not inclusion_tag) because
inclusion_tag copies the parent Context, which crashes on some Python/Django
combos. render_to_string builds its own context and renders with the request,
so csrf_token and context processors are available.
"""
from django import template
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe

from ..models import AISettings, TokenWallet
from ..views import _can_admin, _can_use

register = template.Library()


def _ctx():
    s = AISettings.load()
    return {'ai': s, 'balance': TokenWallet.load().balance_tokens}


def _user(context):
    return getattr(context.get('request'), 'user', None)


def _render(template_name, context, data):
    return mark_safe(render_to_string(template_name, data, request=context.get('request')))


@register.simple_tag(takes_context=True)
def ai_settings_card(context):
    data = _ctx()
    user = _user(context)
    data['can_admin'] = bool(user and _can_admin(user))
    return _render('ai_estimator/_settings_card.html', context, data)


@register.simple_tag(takes_context=True)
def ai_drawing_button(context):
    data = _ctx()
    user = _user(context)
    data['enabled'] = bool(data['ai'].enabled and data['ai'].api_key_configured and user and _can_use(user))
    return _render('ai_estimator/_drawing_button.html', context, data)


@register.simple_tag(takes_context=True)
def ai_drawing_script(context):
    data = _ctx()
    user = _user(context)
    data['enabled'] = bool(data['ai'].enabled and data['ai'].api_key_configured and user and _can_use(user))
    return _render('ai_estimator/_drawing_script.html', context, data)
