"""Inventory text search: match all words, ignoring extra spaces and inch marks."""

from __future__ import annotations

import re

from django.db.models import Q

_FRACTION_CHARS = {
    '½': '1/2',
    '¼': '1/4',
    '¾': '3/4',
    '⅓': '1/3',
    '⅔': '2/3',
    '\u2044': '/',
    '\u2215': '/',
}
_INCH_MARKS = ''.join(['"', "'", '″', '”', '’'])


def search_tokens(search: str) -> list[str]:
    text = (search or '').strip()
    if not text:
        return []
    for src, dst in _FRACTION_CHARS.items():
        text = text.replace(src, dst)
    tokens = []
    for token in re.split(r'\s+', text):
        token = token.strip().rstrip(_INCH_MARKS)
        if token:
            tokens.append(token)
    return tokens


def apply_text_search(queryset, search: str, *fields):
    """Require every search word to appear in at least one of the given fields."""
    if not fields:
        fields = ('name', 'item_code')
    for token in search_tokens(search):
        clause = Q()
        for field in fields:
            clause |= Q(**{f'{field}__icontains': token})
        queryset = queryset.filter(clause)
    return queryset
