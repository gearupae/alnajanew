"""Stripe top-up: hosted Checkout (AED) + webhook crediting. We never touch card data."""
from decimal import Decimal

from .models import TokenTransaction, change_tokens


def _stripe(settings_obj):
    import stripe
    stripe.api_key = settings_obj.stripe_secret_key
    return stripe


def create_checkout_session(settings_obj, tokens, success_url, cancel_url):
    """Create a Checkout Session to buy `tokens`. Returns the hosted URL."""
    tokens = int(tokens)
    if tokens <= 0:
        raise ValueError('Token amount must be positive.')
    aed = settings_obj.aed_for_tokens(tokens)
    if aed <= 0:
        raise ValueError('Token price is not configured. Set the AED price in Company Settings.')
    fils = int((aed * Decimal('100')).quantize(Decimal('1')))  # AED has 2 decimals
    stripe = _stripe(settings_obj)
    session = stripe.checkout.Session.create(
        mode='payment',
        success_url=success_url,
        cancel_url=cancel_url,
        line_items=[{
            'quantity': 1,
            'price_data': {
                'currency': 'aed',
                'unit_amount': fils,
                'product_data': {'name': f'{tokens:,} AI tokens'},
            },
        }],
        metadata={'tokens': str(tokens), 'aed': str(aed)},
    )
    return session.url


def handle_webhook(settings_obj, payload, sig_header):
    """Verify + process a Stripe webhook. Returns (handled, message)."""
    stripe = _stripe(settings_obj)
    event = stripe.Webhook.construct_event(payload, sig_header, settings_obj.stripe_webhook_secret)

    if event['type'] != 'checkout.session.completed':
        return False, f'ignored {event["type"]}'

    session = event['data']['object']
    session_id = session.get('id') or ''
    tokens = int((session.get('metadata') or {}).get('tokens') or 0)
    aed = (session.get('metadata') or {}).get('aed')
    if tokens <= 0:
        return False, 'no tokens in metadata'

    # idempotency: never credit the same session twice
    if TokenTransaction.objects.filter(kind='purchase', stripe_session_id=session_id).exists():
        return True, 'already credited'

    change_tokens(
        tokens, kind='purchase',
        aed_amount=Decimal(str(aed)) if aed else None,
        stripe_session_id=session_id,
        note=f'Stripe top-up {session_id}',
        meta={'payment_intent': session.get('payment_intent')},
    )
    return True, f'credited {tokens}'
