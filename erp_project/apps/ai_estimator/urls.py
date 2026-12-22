from django.urls import path

from . import views

app_name = 'ai_estimator'

urlpatterns = [
    # Token admin (manual credit/debit; not shown in the UI)
    path('settings/adjust-tokens/', views.adjust_tokens, name='adjust_tokens'),

    # Drawing -> estimate
    path('drawing/analyze/', views.analyze_drawing, name='analyze_drawing'),

    # Billing / Stripe
    path('billing/buy/', views.buy_tokens, name='buy_tokens'),
    path('billing/return/', views.topup_return, name='topup_return'),
    path('billing/webhook/', views.stripe_webhook, name='stripe_webhook'),
]
