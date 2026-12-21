"""
AI Estimator — isolated module.

Holds everything for the "upload drawing -> AI estimate" feature plus its
token wallet and Stripe top-up billing. Kept in one app so it can be removed
cleanly (see the app README / plan).
"""
from decimal import Decimal

from django.conf import settings as dj_settings
from django.db import models, transaction


class AISettings(models.Model):
    """Singleton configuration for the AI estimator and its billing."""

    singleton_id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)

    enabled = models.BooleanField(default=False)

    # Anthropic (server-side only; never serialized to the browser)
    anthropic_api_key = models.CharField(max_length=255, blank=True, default='')
    model = models.CharField(max_length=80, default='claude-opus-4-8')
    max_tokens_per_call = models.PositiveIntegerField(default=8000)
    max_pages = models.PositiveSmallIntegerField(default=8)
    image_width = models.PositiveIntegerField(default=1600, help_text='Rendered page width in px.')

    # Pricing / billing
    base_aed_per_1k_tokens = models.DecimalField(
        max_digits=10, decimal_places=4, default=Decimal('0.0000'),
        help_text='Your underlying AED cost per 1,000 tokens (before markup).',
    )
    markup_multiplier = models.DecimalField(
        max_digits=6, decimal_places=2, default=Decimal('2.00'),
        help_text='Sell price multiplier. 2.00 = user pays double.',
    )

    # Stripe
    STRIPE_MODES = [('test', 'Test'), ('live', 'Live')]
    stripe_mode = models.CharField(max_length=4, choices=STRIPE_MODES, default='test')
    stripe_publishable_key = models.CharField(max_length=255, blank=True, default='')
    stripe_secret_key = models.CharField(max_length=255, blank=True, default='')
    stripe_webhook_secret = models.CharField(max_length=255, blank=True, default='')

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'AI settings'
        verbose_name_plural = 'AI settings'

    def save(self, *args, **kwargs):
        self.singleton_id = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(singleton_id=1)
        return obj

    # --- display helpers (safe: no secret leaves the server) ---
    @property
    def api_key_configured(self):
        return bool((self.anthropic_api_key or '').strip())

    @property
    def api_key_hint(self):
        k = (self.anthropic_api_key or '').strip()
        return ('••••' + k[-4:]) if len(k) >= 4 else ''

    @property
    def stripe_configured(self):
        return bool((self.stripe_secret_key or '').strip() and (self.stripe_publishable_key or '').strip())

    def aed_for_tokens(self, tokens):
        t = Decimal(str(tokens or 0))
        return (t / Decimal('1000')) * self.base_aed_per_1k_tokens * self.markup_multiplier


class TokenWallet(models.Model):
    """Company-wide shared token balance (singleton)."""

    singleton_id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    balance_tokens = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.singleton_id = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(singleton_id=1)
        return obj


class TokenTransaction(models.Model):
    """Immutable ledger of every token movement."""

    KIND_CHOICES = [('purchase', 'Purchase'), ('consume', 'Consume'), ('adjust', 'Adjust')]

    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    tokens = models.BigIntegerField(help_text='Positive to credit, negative to debit.')
    balance_after = models.BigIntegerField(default=0)
    aed_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    estimate = models.ForeignKey('sales.Estimate', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    user = models.ForeignKey(dj_settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    stripe_session_id = models.CharField(max_length=255, blank=True, default='', db_index=True)
    note = models.CharField(max_length=255, blank=True, default='')
    meta = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


class DrawingAnalysis(models.Model):
    """One AI drawing analysis run (audit + re-open)."""

    STATUS = [('pending', 'Pending'), ('questions', 'Needs clarification'), ('done', 'Done'), ('error', 'Error')]

    user = models.ForeignKey(dj_settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    file = models.FileField(upload_to='ai_estimator/drawings/%Y/%m/', null=True, blank=True)
    filename = models.CharField(max_length=255, blank=True, default='')
    page_count = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=10, choices=STATUS, default='pending')
    input_tokens = models.IntegerField(default=0)
    output_tokens = models.IntegerField(default=0)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    @property
    def total_tokens(self):
        return (self.input_tokens or 0) + (self.output_tokens or 0)


# ---------------------------------------------------------------------------
# Wallet helpers — all balance changes go through these (atomic + ledgered).
# ---------------------------------------------------------------------------
def change_tokens(delta, *, kind, aed_amount=None, user=None, estimate=None,
                  stripe_session_id='', note='', meta=None):
    """Apply a signed token change to the wallet and write a ledger row.

    Returns the new balance. Caller is responsible for balance pre-checks on
    debits (see has_tokens / InsufficientTokens in services).
    """
    with transaction.atomic():
        wallet, _ = TokenWallet.objects.select_for_update().get_or_create(singleton_id=1)
        wallet.balance_tokens = (wallet.balance_tokens or 0) + int(delta)
        wallet.save()
        TokenTransaction.objects.create(
            kind=kind,
            tokens=int(delta),
            balance_after=wallet.balance_tokens,
            aed_amount=aed_amount,
            user=user,
            estimate=estimate,
            stripe_session_id=stripe_session_id or '',
            note=note or '',
            meta=meta or {},
        )
        return wallet.balance_tokens
