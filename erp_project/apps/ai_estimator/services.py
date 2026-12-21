"""Shared helpers: settings/wallet access, inventory catalog, fuzzy matching."""
import re
from difflib import SequenceMatcher

from .models import AISettings, TokenWallet


class InsufficientTokens(Exception):
    """Raised when the wallet cannot cover a debit."""


class AINotConfigured(Exception):
    """Raised when the feature is disabled or the API key is missing."""


def get_settings():
    return AISettings.load()


def wallet_balance():
    return TokenWallet.load().balance_tokens


def ensure_ready(settings_obj=None):
    s = settings_obj or get_settings()
    if not s.enabled:
        raise AINotConfigured('AI estimator is disabled in Company Settings.')
    if not s.api_key_configured:
        raise AINotConfigured('No Anthropic API key configured in Company Settings.')
    return s


# ---------------------------------------------------------------------------
# Inventory catalog + matching
# ---------------------------------------------------------------------------
def inventory_catalog(limit=2000):
    """Compact list of sellable inventory items for the AI prompt + matching."""
    from apps.inventory.models import Item

    out = []
    qs = Item.usable().order_by('item_code', 'pk')[:limit]
    for it in qs:
        out.append({
            'id': it.id,
            'code': it.item_code,
            'name': it.name,
            'brand': (it.brand or '').strip(),
            'price': str(it.selling_price or '0'),
        })
    return out


def _norm(s):
    s = (s or '').lower()
    s = re.sub(r'[^a-z0-9 ]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def build_match_index(catalog):
    return [(c, _norm(c['name']), _norm(c['brand'])) for c in catalog]


def match_inventory_item(name, brand, index, threshold=0.6):
    """Return the best-matching catalog item id, or None.

    Combines fuzzy name similarity with a small boost when the brand agrees.
    """
    qn = _norm(name)
    qb = _norm(brand)
    if not qn:
        return None
    best_id, best_score = None, 0.0
    for c, cn, cb in index:
        score = SequenceMatcher(None, qn, cn).ratio()
        # token overlap bonus
        qtok, ctok = set(qn.split()), set(cn.split())
        if qtok and ctok:
            score = max(score, len(qtok & ctok) / len(qtok | ctok))
        if qb and cb and qb == cb:
            score += 0.1
        if score > best_score:
            best_id, best_score = c['id'], score
    return best_id if best_score >= threshold else None
