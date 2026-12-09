"""Prepared-by / approved-by names and signature images on invoices and POs."""
from __future__ import annotations

import base64
import re

from django.core.files.base import ContentFile

from apps.core.pdf_branding import pdf_media_absolute_url

_DATA_URL = re.compile(
    r'^data:image/(png|jpeg|jpg);base64,([A-Za-z0-9+/=\s]+)$',
    re.IGNORECASE,
)


def _save_data_url(obj, field, data_url) -> bool:
    match = _DATA_URL.match((data_url or '').strip())
    if not match:
        return False
    try:
        raw = base64.b64decode(re.sub(r'\s+', '', match.group(2)))
    except (ValueError, TypeError):
        return False
    if len(raw) < 80 or len(raw) > 800_000:
        return False
    ext = 'jpg' if match.group(1).lower() in ('jpeg', 'jpg') else 'png'
    getattr(obj, field).save(f'{field}.{ext}', ContentFile(raw), save=False)
    return True


def user_display_name(user) -> str:
    if not user:
        return ''
    return (user.get_full_name() or '').strip() or user.username


def apply_signature_post(obj, request, *, default_approved_by=None):
    """Apply name + image uploads from POST/FILES. Returns update_fields."""
    updates = []
    prepared = (request.POST.get('prepared_by') or '').strip()
    if prepared:
        obj.prepared_by = prepared[:200]
        updates.append('prepared_by')
    approved = (request.POST.get('approved_by_name') or '').strip()
    if approved:
        obj.approved_by_name = approved[:200]
        updates.append('approved_by_name')
    elif default_approved_by and not (obj.approved_by_name or '').strip():
        obj.approved_by_name = user_display_name(default_approved_by)[:200]
        updates.append('approved_by_name')
    for field in ('prepared_by_signature', 'approved_by_signature'):
        uploaded = request.FILES.get(field)
        if uploaded:
            getattr(obj, field).save(uploaded.name, uploaded, save=False)
            updates.append(field)
            continue
        if _save_data_url(obj, field, request.POST.get(f'{field}_data')):
            updates.append(field)
    if updates:
        if hasattr(obj, 'updated_at'):
            updates.append('updated_at')
        obj.save(update_fields=list(dict.fromkeys(updates)))
    return updates


def pdf_signature_context(request, obj, *, for_weasyprint=False):
    return {
        'prepared_by_name': (getattr(obj, 'prepared_by', None) or '').strip(),
        'approved_by_name': (getattr(obj, 'approved_by_name', None) or '').strip(),
        'prepared_by_signature_url': pdf_media_absolute_url(
            request, getattr(obj, 'prepared_by_signature', None), for_weasyprint=for_weasyprint
        ),
        'approved_by_signature_url': pdf_media_absolute_url(
            request, getattr(obj, 'approved_by_signature', None), for_weasyprint=for_weasyprint
        ),
    }
