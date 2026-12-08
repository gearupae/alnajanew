"""Turn stored HTML into plain text with newlines, keeping simple bold tags."""

from __future__ import annotations

import html as html_lib
import re

from django.utils.html import strip_tags
from django.utils.safestring import mark_safe

_BR_RE = re.compile(r'<br\s*/?>|</br>', re.IGNORECASE)
_P_CLOSE_RE = re.compile(r'</p\s*>', re.IGNORECASE)
_P_OPEN_RE = re.compile(r'<p\b[^>]*>', re.IGNORECASE)
_DIV_CLOSE_RE = re.compile(r'</div\s*>', re.IGNORECASE)
_DIV_OPEN_RE = re.compile(r'<div\b[^>]*>', re.IGNORECASE)
_BOLD_TAG_RE = re.compile(r'</?(?:b|strong)\s*>', re.IGNORECASE)


def _stash_bold_tags(text: str):
    tokens = []

    def repl(match):
        raw = re.sub(r'\s+', '', match.group(0)).lower()
        tokens.append('<strong>' if raw in ('<b>', '<strong>') else '</strong>')
        return f'\ue000{len(tokens) - 1}\ue001'

    return _BOLD_TAG_RE.sub(repl, text), tokens


def _restore_bold_tags(text: str, tokens: list[str]) -> str:
    for index, tag in enumerate(tokens):
        text = text.replace(f'\ue000{index}\ue001', tag)
    return text


def html_to_plain_breaks(value) -> str:
    """Convert <br>/<p> markup to newlines and keep <strong> bold markers."""
    if value is None:
        return ''
    text = str(value)
    if '<' not in text:
        return text.strip()
    text, tokens = _stash_bold_tags(text)
    text = _BR_RE.sub('\n', text)
    text = _P_CLOSE_RE.sub('\n', text)
    text = _P_OPEN_RE.sub('', text)
    text = _DIV_CLOSE_RE.sub('\n', text)
    text = _DIV_OPEN_RE.sub('', text)
    text = strip_tags(text)
    text = html_lib.unescape(text)
    text = _restore_bold_tags(text, tokens)
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def to_rich_html(value) -> str:
    """Safe HTML for display: newlines become <br>, bold tags are kept."""
    text = html_to_plain_breaks(value)
    if not text:
        return ''
    text, tokens = _stash_bold_tags(text)
    text = html_lib.escape(text)
    text = _restore_bold_tags(text, tokens)
    text = text.replace('\n', '<br>\n')
    return mark_safe(text)
