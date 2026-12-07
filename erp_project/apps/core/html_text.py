"""Turn stored HTML line-break tags into plain text with real newlines."""

from __future__ import annotations

import html as html_lib
import re

from django.utils.html import strip_tags

_BR_RE = re.compile(r'<br\s*/?>|</br>', re.IGNORECASE)
_P_CLOSE_RE = re.compile(r'</p\s*>', re.IGNORECASE)
_P_OPEN_RE = re.compile(r'<p\b[^>]*>', re.IGNORECASE)
_DIV_CLOSE_RE = re.compile(r'</div\s*>', re.IGNORECASE)
_DIV_OPEN_RE = re.compile(r'<div\b[^>]*>', re.IGNORECASE)


def html_to_plain_breaks(value) -> str:
    """Convert <br>/<p> markup to newlines and strip remaining tags."""
    if value is None:
        return ''
    text = str(value)
    if '<' not in text:
        return text.strip()
    text = _BR_RE.sub('\n', text)
    text = _P_CLOSE_RE.sub('\n', text)
    text = _P_OPEN_RE.sub('', text)
    text = _DIV_CLOSE_RE.sub('\n', text)
    text = _DIV_OPEN_RE.sub('', text)
    text = strip_tags(text)
    text = html_lib.unescape(text)
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()
