from django.contrib import admin

from .models import DrawingAnalysis, TokenTransaction, TokenWallet

# AISettings is intentionally NOT registered — it holds secret keys that should
# not be viewable in the Django admin. Manage it via Company Settings.


@admin.register(TokenWallet)
class TokenWalletAdmin(admin.ModelAdmin):
    list_display = ('singleton_id', 'balance_tokens', 'updated_at')


@admin.register(TokenTransaction)
class TokenTransactionAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'kind', 'tokens', 'balance_after', 'aed_amount', 'user', 'note')
    list_filter = ('kind',)
    search_fields = ('note', 'stripe_session_id')
    date_hierarchy = 'created_at'
    readonly_fields = [f.name for f in TokenTransaction._meta.fields]


@admin.register(DrawingAnalysis)
class DrawingAnalysisAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'filename', 'status', 'page_count', 'input_tokens', 'output_tokens', 'user')
    list_filter = ('status',)
    readonly_fields = [f.name for f in DrawingAnalysis._meta.fields]
