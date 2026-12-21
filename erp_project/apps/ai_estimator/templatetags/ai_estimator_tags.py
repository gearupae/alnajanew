"""Inclusion tags so host pages need only a one-line include (keeps views untouched)."""
from django import template

from ..models import AISettings, TokenWallet
from ..views import _can_admin, _can_use

register = template.Library()


def _ctx(context=None):
    s = AISettings.load()
    return {
        'ai': s,
        'balance': TokenWallet.load().balance_tokens,
        'csrf_token': context.get('csrf_token') if context else None,
        'request': context.get('request') if context else None,
    }


@register.inclusion_tag('ai_estimator/_settings_card.html', takes_context=True)
def ai_settings_card(context):
    data = _ctx(context)
    user = getattr(context.get('request'), 'user', None)
    data['can_admin'] = bool(user and _can_admin(user))
    return data


@register.inclusion_tag('ai_estimator/_drawing_button.html', takes_context=True)
def ai_drawing_button(context):
    data = _ctx(context)
    user = getattr(context.get('request'), 'user', None)
    data['enabled'] = bool(data['ai'].enabled and data['ai'].api_key_configured
                           and user and _can_use(user))
    return data


@register.inclusion_tag('ai_estimator/_drawing_script.html', takes_context=True)
def ai_drawing_script(context):
    data = _ctx(context)
    user = getattr(context.get('request'), 'user', None)
    data['enabled'] = bool(data['ai'].enabled and data['ai'].api_key_configured
                           and user and _can_use(user))
    return data
