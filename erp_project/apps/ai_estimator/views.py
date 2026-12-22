"""Views for the AI estimator: drawing analysis, token top-up, Stripe webhook."""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.core.utils import PermissionChecker

from . import billing, drawing
from .config import conf
from .models import change_tokens
from .services import AINotConfigured, InsufficientTokens, wallet_balance

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB


def _can(user, module, ptype):
    return user.is_superuser or PermissionChecker.has_permission(user, module, ptype)


def _can_admin(user):
    return _can(user, 'settings', 'edit')


def _can_use(user):
    return _can(user, 'sales', 'edit') or _can(user, 'sales', 'create')


def _int(val, default):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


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
    if not conf.stripe_configured:
        return JsonResponse({'error': 'Stripe is not configured on the server.'}, status=400)
    try:
        aed = float(request.POST.get('aed') or 0)
    except (TypeError, ValueError):
        aed = 0
    if aed <= 0:
        return JsonResponse({'error': 'Enter a positive amount in AED.'}, status=400)
    cancel = request.build_absolute_uri(reverse('settings:company') + '#ai-settings')
    # Stripe substitutes {CHECKOUT_SESSION_ID}; keep the braces unencoded.
    success = request.build_absolute_uri(reverse('ai_estimator:topup_return')) + '?session_id={CHECKOUT_SESSION_ID}'
    try:
        url = billing.create_checkout_session(conf, aed, success_url=success, cancel_url=cancel)
    except Exception as exc:  # noqa: BLE001
        return JsonResponse({'error': f'Could not start checkout: {exc}'}, status=400)
    return JsonResponse({'url': url})


@login_required
def topup_return(request):
    """Buyer returns here from Stripe Checkout; credit the tokens if paid."""
    dest = reverse('settings:company') + '#ai-settings'
    session_id = request.GET.get('session_id') or ''
    try:
        ok, msg = billing.verify_and_credit(conf, session_id)
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f'Could not confirm payment: {exc}')
        return redirect(dest)
    if ok and str(msg).startswith('credited'):
        messages.success(request, f'Payment received — tokens added. Balance: {wallet_balance():,}.')
    elif ok:
        messages.info(request, f'Tokens already added. Balance: {wallet_balance():,}.')
    else:
        messages.warning(request, 'Payment not completed; no tokens were added.')
    return redirect(dest)


@csrf_exempt
@require_POST
def stripe_webhook(request):
    if not conf.stripe_webhook_secret:
        return HttpResponse(status=400)
    try:
        handled, msg = billing.handle_webhook(conf, request.body, request.META.get('HTTP_STRIPE_SIGNATURE', ''))
    except Exception as exc:  # noqa: BLE001 - signature/parse errors -> 400
        return HttpResponse(f'webhook error: {exc}', status=400)
    return HttpResponse(msg or 'ok', status=200)
