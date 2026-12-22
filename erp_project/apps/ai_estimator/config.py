"""Runtime config read from Django settings (env via python-decouple).

All secrets (Anthropic + Stripe keys) and pricing live in the environment /
settings.AI_ESTIMATOR, never in the database or the UI.
"""
from decimal import Decimal

from django.conf import settings


def _c():
    return getattr(settings, 'AI_ESTIMATOR', {}) or {}


class AIConfig:
    @property
    def anthropic_api_key(self):
        return (_c().get('ANTHROPIC_API_KEY') or '').strip()

    @property
    def api_key_configured(self):
        return bool(self.anthropic_api_key)

    @property
    def enabled(self):
        return bool(_c().get('ENABLED', True)) and self.api_key_configured

    @property
    def model(self):
        return _c().get('MODEL') or 'claude-opus-4-8'

    @property
    def max_tokens_per_call(self):
        return int(_c().get('MAX_TOKENS_PER_CALL', 8000) or 8000)

    @property
    def max_pages(self):
        return int(_c().get('MAX_PAGES', 8) or 8)

    @property
    def image_width(self):
        return int(_c().get('IMAGE_WIDTH', 1600) or 1600)

    @property
    def base_aed_per_1k_tokens(self):
        return Decimal(str(_c().get('BASE_AED_PER_1K_TOKENS', '0') or '0'))

    @property
    def markup_multiplier(self):
        return Decimal(str(_c().get('MARKUP_MULTIPLIER', '2') or '2'))

    @property
    def stripe_secret_key(self):
        return (_c().get('STRIPE_SECRET_KEY') or '').strip()

    @property
    def stripe_publishable_key(self):
        return (_c().get('STRIPE_PUBLISHABLE_KEY') or '').strip()

    @property
    def stripe_webhook_secret(self):
        return (_c().get('STRIPE_WEBHOOK_SECRET') or '').strip()

    @property
    def stripe_product_id(self):
        return (_c().get('STRIPE_PRODUCT_ID') or '').strip()

    @property
    def stripe_configured(self):
        # Hosted Checkout only needs the secret key; the publishable key is for
        # browser-side Stripe.js, which we don't use.
        return bool(self.stripe_secret_key)

    @property
    def sell_aed_per_1k(self):
        """AED a user pays per 1,000 tokens (margin already baked in).

        Set SELL_AED_PER_1K directly, or leave it and we use base cost x markup.
        """
        v = _c().get('SELL_AED_PER_1K')
        if v not in (None, ''):
            return Decimal(str(v))
        return self.base_aed_per_1k_tokens * self.markup_multiplier

    def tokens_for_aed(self, aed):
        """How many tokens an AED amount buys (floored to a whole token)."""
        rate = self.sell_aed_per_1k
        if rate <= 0:
            return 0
        return int((Decimal(str(aed or 0)) / rate) * Decimal('1000'))

    def aed_for_tokens(self, tokens):
        return (Decimal(str(tokens or 0)) / Decimal('1000')) * self.sell_aed_per_1k


conf = AIConfig()
