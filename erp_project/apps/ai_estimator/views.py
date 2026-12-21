"""Views for the AI estimator: settings, drawing analysis, Stripe billing."""
import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.core.utils import PermissionChecker

from . import billing, drawing
from .models import AISettings, TokenWallet, change_tokens
from .services import AINotConfigured, InsufficientTokens, wallet_balance

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB


def _can(user, module, ptype):
    return user.is_superuser or PermissionChecker.has_permission(user, module, ptype)


def _can_admin(user):
    return _can(user, 'settings', 'edit')


def _can_use(user):
    return _can(user, 'sales', 'edit') or _can(user, 'sales', 'create')


def _dec(val, default):
    try:
        return Decimal(str(val))
    except (InvalidOperation, TypeError, ValueError):
        return default


def _int(val, default):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


@login_required
@require_POST
def save_settings(request):
    if not _can_admin(request.user):
        messages.error(request, 'Permission denied.')
        return redirect('settings:company')

    s = AISettings.load()
    s.enabled = request.POST.get('enabled') in ('on', 'true', '1', 'yes')
    s.model = (request.POST.get('model') or s.model).strip()
    s.max_tokens_per_call = _int(request.POST.get('max_tokens_per_call'), s.max_tokens_per_call)
    s.max_pages = _int(request.POST.get('max_pages'), s.max_pages)
    s.image_width = _int(request.POST.get('image_width'), s.image_width)
    s.base_aed_per_1k_tokens = _dec(request.POST.get('base_aed_per_1k_tokens'), s.base_aed_per_1k_tokens)
    s.markup_multiplier = _dec(request.POST.get('markup_multiplier'), s.markup_multiplier)
    s.stripe_mode = request.POST.get('stripe_mode') if request.POST.get('stripe_mode') in ('test', 'live') else s.stripe_mode
    s.stripe_publishable_key = (request.POST.get('stripe_publishable_key') or '').strip()

    # Secrets: only overwrite when a new value is actually provided.
    new_key = (request.POST.get('anthropic_api_key') or '').strip()
    if new_key:
        s.anthropic_api_key = new_key
    new_secret = (request.POST.get('stripe_secret_key') or '').strip()
    if new_secret:
        s.stripe_secret_key = new_secret
    new_whsec = (request.POST.get('stripe_webhook_secret') or '').strip()
    if new_whsec:
        s.stripe_webhook_secret = new_whsec

    s.save()
    messages.success(request, 'AI settings saved.')
    return redirect(reverse('settings:company') + '#ai-settings')


@login_required
@require_POST
def adjust_tokens(request):
    """Manual admin credit/debit (useful before Stripe is wired, and for support)."""
    if not _can_admin(request.user):
        messages.error(request, 'Permission denied.')
        return redirect('settings:company')
    delta = _int(request.POST.get('delta'), 0)
    if delta:
        change_tokens(delta, kind='adjust', user=request.user,
                      note=(request.POST.get('note') or 'Manual adjustment').strip())
        messages.success(request, f'Token balance adjusted by {delta:,}. New balance: {wallet_balance():,}.')
    else:
        messages.error(request, 'Enter a non-zero token amount.')
    return redirect(reverse('settings:company') + '#ai-settings')


@login_required
@require_POST
def analyze_drawing(request):
    """Analyze an uploaded drawing PDF. Returns estimate JSON (or an error)."""
    if not _can_use(request.user):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    upload = request.FILES.get('drawing')
    if not upload:
        return JsonResponse({'error': 'No drawing file uploaded.'}, status=400)
    if upload.size > MAX_UPLOAD_BYTES:
        return JsonResponse({'error': 'File too large (max 25 MB).'}, status=400)
    name = (upload.name or '').lower()
    if not name.endswith('.pdf'):
        return JsonResponse({'error': 'Please upload a PDF drawing.'}, status=400)

    answers = None
    raw_answers = request.POST.get('answers')
    if raw_answers:
        try:
            answers = json.loads(raw_answers)
        except Exception:
            answers = None

    try:
        result = drawing.analyze(upload.read(), upload.name, answers=answers, user=request.user)
    except AINotConfigured as exc:
        return JsonResponse({'error': str(exc), 'code': 'not_configured'}, status=400)
    except InsufficientTokens as exc:
        return JsonResponse({'error': str(exc), 'code': 'insufficient_tokens'}, status=402)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception as exc:  # noqa: BLE001 - surface a clean message
        return JsonResponse({'error': f'Analysis failed: {exc}'}, status=500)

    return JsonResponse(result)


@login_required
@require_POST
def buy_tokens(request):
    if not _can_use(request.user):
        return JsonResponse({'error': 'Permission denied.'}, status=403)
    s = AISettings.load()
    if not s.stripe_configured:
        return JsonResponse({'error': 'Stripe is not configured in Company Settings.'}, status=400)
    tokens = _int(request.POST.get('tokens'), 0)
    if tokens <= 0:
        return JsonResponse({'error': 'Enter a positive number of tokens.'}, status=400)
    back = request.build_absolute_uri(reverse('settings:company') + '#ai-settings')
    try:
        url = billing.create_checkout_session(s, tokens, success_url=back, cancel_url=back)
    except Exception as exc:  # noqa: BLE001
        return JsonResponse({'error': f'Could not start checkout: {exc}'}, status=400)
    return JsonResponse({'url': url})


@csrf_exempt
@require_POST
def stripe_webhook(request):
    s = AISettings.load()
    if not s.stripe_webhook_secret:
        return HttpResponse(status=400)
    try:
        handled, msg = billing.handle_webhook(s, request.body, request.META.get('HTTP_STRIPE_SIGNATURE', ''))
    except Exception as exc:  # noqa: BLE001 - signature/parse errors -> 400
        return HttpResponse(f'webhook error: {exc}', status=400)
    return HttpResponse(msg or 'ok', status=200)
