"""Stripe top-up: hosted Checkout (AED) + webhook crediting. We never touch card data."""
from decimal import Decimal

from .models import TokenTransaction, change_tokens


def _stripe(settings_obj):
    import stripe
    stripe.api_key = settings_obj.stripe_secret_key
    return stripe


def create_checkout_session(settings_obj, aed, success_url, cancel_url):
    """Create a Checkout Session for an AED amount. Returns the hosted URL.

    The user pays `aed`; we credit the number of tokens that buys.
    """
    aed = Decimal(str(aed))
    if aed <= 0:
        raise ValueError('Amount must be positive.')
    tokens = settings_obj.tokens_for_aed(aed)
    if tokens <= 0:
        raise ValueError('Token pricing is not configured on the server.')
    fils = int((aed * Decimal('100')).quantize(Decimal('1')))  # AED has 2 decimals
    stripe = _stripe(settings_obj)
    price_data = {'currency': 'aed', 'unit_amount': fils}
    product_id = getattr(settings_obj, 'stripe_product_id', '')
    if product_id:
        price_data['product'] = product_id
    else:
        price_data['product_data'] = {'name': f'{tokens:,} AI tokens'}
    session = stripe.checkout.Session.create(
        mode='payment',
        success_url=success_url,
        cancel_url=cancel_url,
        line_items=[{'quantity': 1, 'price_data': price_data}],
        metadata={'tokens': str(tokens), 'aed': str(aed)},
    )
    return session.url


def _credit_session(session, note_prefix):
    """Credit a paid Checkout session's tokens once (idempotent). Returns (ok, msg)."""
    session_id = session.get('id') or ''
    meta = (session.get('metadata') or {})
    tokens = int(meta.get('tokens') or 0)
    aed = meta.get('aed')
    if tokens <= 0:
        return False, 'no tokens in metadata'
    if TokenTransaction.objects.filter(kind='purchase', stripe_session_id=session_id).exists():
        return True, 'already credited'
    change_tokens(
        tokens, kind='purchase',
        aed_amount=Decimal(str(aed)) if aed else None,
        stripe_session_id=session_id,
        note=f'{note_prefix} {session_id}',
        meta={'payment_intent': session.get('payment_intent')},
    )
    return True, f'credited {tokens}'


def verify_and_credit(settings_obj, session_id):
    """Fetch a Checkout session by id and credit it if paid. Returns (ok, msg).

    Used on the success redirect so top-ups work without a webhook secret.
    """
    if not session_id:
        return False, 'no session id'
    stripe = _stripe(settings_obj)
    session = stripe.checkout.Session.retrieve(session_id)
    if (session.get('payment_status') or '') != 'paid':
        return False, 'not paid'
    return _credit_session(session, 'Stripe top-up')


def handle_webhook(settings_obj, payload, sig_header):
    """Verify + process a Stripe webhook. Returns (handled, message)."""
    stripe = _stripe(settings_obj)
    event = stripe.Webhook.construct_event(payload, sig_header, settings_obj.stripe_webhook_secret)

    if event['type'] != 'checkout.session.completed':
        return False, f'ignored {event["type"]}'

    return _credit_session(event['data']['object'], 'Stripe top-up')
