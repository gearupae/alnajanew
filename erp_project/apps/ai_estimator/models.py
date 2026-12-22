"""
AI Estimator — isolated module.

Holds everything for the "upload drawing -> AI estimate" feature plus its
token wallet and Stripe top-up billing. Kept in one app so it can be removed
cleanly (see the app README / plan).
"""
from django.conf import settings as dj_settings
from django.db import models, transaction

# NOTE: configuration (Anthropic + Stripe keys, pricing) lives in the server
# environment via settings.AI_ESTIMATOR (see apps/ai_estimator/config.py), not
# in the database. Only the token wallet, ledger and analysis records are stored.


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
