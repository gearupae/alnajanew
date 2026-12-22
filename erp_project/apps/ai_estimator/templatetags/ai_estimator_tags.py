"""Template tags so host pages need only a one-line include (keeps views untouched).

Rendered with simple_tag + render_to_string (not inclusion_tag), which copies the
parent Context and crashes on some Python/Django combos.
"""
from django import template
from django.db.models import Sum
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe

from ..config import conf
from ..models import DrawingAnalysis, TokenTransaction, TokenWallet
from ..questions import PREDEFINED_QUESTIONS
from ..views import _can_admin, _can_use

register = template.Library()


def _render(template_name, context, data):
    return mark_safe(render_to_string(template_name, data, request=context.get('request')))


def _user(context):
    return getattr(context.get('request'), 'user', None)


def _usage():
    consumed = TokenTransaction.objects.filter(kind='consume').aggregate(s=Sum('tokens'))['s'] or 0
    purchased = TokenTransaction.objects.filter(kind='purchase').aggregate(s=Sum('tokens'))['s'] or 0
    return {
        'balance': TokenWallet.load().balance_tokens,
        'consumed': abs(consumed),
        'purchased': purchased,
        'analyses': DrawingAnalysis.objects.count(),
        'recent': list(TokenTransaction.objects.all()[:8]),
    }


@register.simple_tag(takes_context=True)
def ai_settings_card(context):
    data = _usage()
    data['stripe_configured'] = conf.stripe_configured
    data['configured'] = conf.api_key_configured
    data['base_aed_per_1k'] = conf.base_aed_per_1k_tokens
    data['markup'] = conf.markup_multiplier
    data['can_admin'] = bool(_user(context) and _can_admin(_user(context)))
    return _render('ai_estimator/_settings_card.html', context, data)


@register.simple_tag(takes_context=True)
def ai_drawing_button(context):
    enabled = bool(conf.enabled and _user(context) and _can_use(_user(context)))
    return _render('ai_estimator/_drawing_button.html', context, {'enabled': enabled})


@register.simple_tag(takes_context=True)
def ai_drawing_script(context):
    enabled = bool(conf.enabled and _user(context) and _can_use(_user(context)))
    return _render('ai_estimator/_drawing_script.html', context,
                   {'enabled': enabled, 'questions': PREDEFINED_QUESTIONS})
