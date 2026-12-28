"""Shared helpers so every document picker (estimate, invoice, PR, PO, bill,
project items) shows items as Product → brand / size variants."""
from __future__ import annotations

from django import forms
from django.db.models import Q


def picker_label(item) -> str:
    """'ITEM-2026-0067 — Pigtail Hose 90 cm · Mondial – PRC'."""
    label = f'{item.item_code} — {item.name}'
    brand = (item.brand or '').strip()
    if brand and brand.casefold() not in (item.name or '').casefold():
        label += f' · {brand}'
    return label


def picker_fields(item) -> dict:
    """Product/variant fields added to every picker JSON row."""
    product = item.product if item.product_id else None
    return {
        'product_id': item.product_id,
        'product': product.name if product else '',
        'size': item.size or '',
        'brand': (item.brand or '').strip(),
        'legacy_codes': item.legacy_codes or '',
        'label': picker_label(item),
    }


def picker_sort_key(item):
    """Variants of a product sit together (by size, then brand); other items by name."""
    head = item.product.name if item.product_id else item.name
    return ((head or '').casefold(), (item.size or '').casefold(), (item.brand or '').casefold(), item.item_code)


def sorted_for_picker(queryset):
    return sorted(queryset.select_related('product'), key=picker_sort_key)


def picker_text_filter(queryset, q: str):
    """Every word must match code, name, brand, size, product or a merged (legacy) code."""
    for token in (q or '').split():
        token = token.strip('"\'″”')
        if not token:
            continue
        queryset = queryset.filter(
            Q(item_code__icontains=token) | Q(name__icontains=token) | Q(brand__icontains=token)
            | Q(size__icontains=token) | Q(legacy_codes__icontains=token) | Q(product__name__icontains=token)
        )
    return queryset


def group_select2_results(rows: list[dict]) -> list[dict]:
    """Wrap consecutive variants of the same product (2+) in a Select2 optgroup."""
    out: list[dict] = []
    i = 0
    while i < len(rows):
        pid = rows[i].get('product_id')
        j = i + 1
        while pid and j < len(rows) and rows[j].get('product_id') == pid:
            j += 1
        if pid and j - i > 1:
            out.append({'text': rows[i].get('product') or '', 'children': rows[i:j]})
        else:
            out.extend(rows[i:j])
        i = j
    return out


def picker_ordering():
    """ORDER BY for querysets: product (or item name), then size, brand, code."""
    from django.db.models.functions import Coalesce, Lower

    return (Lower(Coalesce('product__name', 'name')), Lower('size'), Lower('brand'), 'item_code')


class VariantItemChoiceField(forms.ModelChoiceField):
    """Django select for items labelled 'code — name · brand' (project deliveries/returns)."""

    def label_from_instance(self, obj):
        return picker_label(obj)
