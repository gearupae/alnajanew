"""CSRF failure handling."""
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


def _wants_json(request):
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return True
    accept = request.headers.get('Accept', '')
    return 'application/json' in accept and 'text/html' not in accept


def _safe_retry_url(request):
    referer = request.META.get('HTTP_REFERER', '')
    if referer and url_has_allowed_host_and_scheme(
        referer,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return referer
    return request.get_full_path() or '/'


def csrf_failure(request, reason=''):
    """Recover from a stale CSRF token instead of showing Django's Forbidden page."""
    path = (request.path or '').rstrip('/') or '/'
    if path == '/login':
        messages.warning(
            request,
            'Your sign-in session expired. Please try again.',
        )
        next_url = request.GET.get('next', '').strip()
        login_url = reverse('login')
        if next_url and next_url.startswith('/') and not next_url.startswith('//'):
            return redirect(f'{login_url}?next={next_url}')
        return redirect(login_url)

    message = (
        'This page was out of date after a login or session change. '
        'Please try again.'
    )
    if _wants_json(request):
        return JsonResponse({'ok': False, 'error': message}, status=403)

    messages.warning(request, message)
    return redirect(_safe_retry_url(request))
