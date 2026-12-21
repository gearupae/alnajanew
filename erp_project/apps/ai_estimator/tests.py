"""Tests for the AI estimator: drawing analysis (mocked), wallet metering, Stripe webhook."""
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase

from . import billing, drawing
from .models import AISettings, DrawingAnalysis, TokenTransaction, TokenWallet, change_tokens
from .services import InsufficientTokens


def _fake_response(text, input_tokens=1000, output_tokens=500):
    block = SimpleNamespace(type='text', text=text)
    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)
    return SimpleNamespace(content=[block], usage=usage)


class FakeClient:
    def __init__(self, text, **usage):
        self._resp = _fake_response(text, **usage)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.last_kwargs = kwargs
        return self._resp


CATALOG = [
    {'id': 10, 'code': 'A1', 'name': 'Ball Valve 3/4"', 'brand': 'Ayron', 'price': '30'},
    {'id': 11, 'code': 'A2', 'name': 'Storage Tank 1000 LTR', 'brand': 'Antonio Merloni', 'price': '11200'},
]


class DrawingAnalysisTests(TestCase):
    def setUp(self):
        s = AISettings.load()
        s.enabled = True
        s.anthropic_api_key = 'sk-ant-test'
        s.base_aed_per_1k_tokens = Decimal('0.05')
        s.markup_multiplier = Decimal('2.00')
        s.save()
        change_tokens(1_000_000, kind='adjust', note='seed')

    def _run(self, payload_text, **usage):
        with mock.patch.object(drawing, 'render_pdf_to_images', return_value=([{'media_type': 'image/png', 'data': 'x'}], 1)), \
             mock.patch.object(drawing, 'inventory_catalog', return_value=CATALOG):
            client = FakeClient(payload_text, **usage)
            return drawing.analyze(b'%PDF-fake', 'd.pdf', client=client)

    def test_matched_and_unmatched_rows(self):
        payload = (
            '{"needs_clarification": false, "groups": ['
            '{"name": "STORAGE TANK", "items": ['
            '{"inventory_item_id": 11, "name": "Storage Tank 1000 LTR", "make": "Antonio Merloni", "quantity": 1, "confidence": 0.9}]},'
            '{"name": "BURNER SIDE", "items": ['
            '{"inventory_item_id": null, "name": "Ball valve 3/4", "make": "Ayron", "quantity": 12, "confidence": 0.8},'
            '{"inventory_item_id": null, "name": "Totally Unknown Gizmo", "make": "N/A", "quantity": 2, "confidence": 0.3}]}'
            ']}'
        )
        result = self._run(payload, input_tokens=1200, output_tokens=800)
        groups = {g['name']: g['items'] for g in result['groups']}
        self.assertEqual(groups['STORAGE TANK'][0]['inventory_item_id'], 11)
        self.assertEqual(groups['STORAGE TANK'][0]['unit_price'], '11200')
        # fuzzy match: "Ball valve 3/4" -> catalog id 10
        bv = groups['BURNER SIDE'][0]
        self.assertEqual(bv['inventory_item_id'], 10)
        self.assertTrue(bv['matched'])
        self.assertEqual(bv['quantity'], 12)
        # unmatched item stays null, price 0
        gizmo = groups['BURNER SIDE'][1]
        self.assertIsNone(gizmo['inventory_item_id'])
        self.assertFalse(gizmo['matched'])
        self.assertEqual(gizmo['unit_price'], '0')

    def test_tokens_metered_and_ledgered(self):
        before = TokenWallet.load().balance_tokens
        result = self._run('{"needs_clarification": false, "groups": []}', input_tokens=1500, output_tokens=700)
        self.assertEqual(result['tokens']['total'], 2200)
        self.assertEqual(TokenWallet.load().balance_tokens, before - 2200)
        tx = TokenTransaction.objects.filter(kind='consume').latest('id')
        self.assertEqual(tx.tokens, -2200)
        self.assertEqual(DrawingAnalysis.objects.latest('id').total_tokens, 2200)

    def test_needs_clarification(self):
        payload = '{"needs_clarification": true, "questions": [{"id": "q1", "text": "How many floors?"}], "groups": []}'
        result = self._run(payload)
        self.assertTrue(result['needs_clarification'])
        self.assertEqual(result['questions'][0]['text'], 'How many floors?')

    def test_insufficient_balance_blocks(self):
        TokenWallet.objects.filter(singleton_id=1).update(balance_tokens=10)
        with self.assertRaises(InsufficientTokens):
            self._run('{"groups": []}')
        # nothing consumed
        self.assertFalse(TokenTransaction.objects.filter(kind='consume').exists())


class PricingTests(TestCase):
    def test_aed_for_tokens_applies_markup(self):
        s = AISettings.load()
        s.base_aed_per_1k_tokens = Decimal('0.05')
        s.markup_multiplier = Decimal('2.00')
        s.save()
        # 100000 tokens: 100 * 0.05 * 2 = 10.00 AED
        self.assertEqual(s.aed_for_tokens(100_000), Decimal('10.0000'))


class FakeStripe:
    """Minimal stand-in for the stripe module used by handle_webhook."""
    class Webhook:
        event = None

        @classmethod
        def construct_event(cls, payload, sig, secret):
            return cls.event

    api_key = None


class WebhookTests(TestCase):
    def setUp(self):
        s = AISettings.load()
        s.stripe_secret_key = 'sk_test_x'
        s.stripe_webhook_secret = 'whsec_x'
        s.save()

    def _event(self):
        return {
            'type': 'checkout.session.completed',
            'data': {'object': {'id': 'cs_test_1', 'metadata': {'tokens': '100', 'aed': '10'}, 'payment_intent': 'pi_1'}},
        }

    def test_webhook_credits_once(self):
        FakeStripe.Webhook.event = self._event()
        with mock.patch.object(billing, '_stripe', return_value=FakeStripe):
            handled, _ = billing.handle_webhook(AISettings.load(), b'{}', 'sig')
            self.assertTrue(handled)
            self.assertEqual(TokenWallet.load().balance_tokens, 100)
            # replay same session -> no double credit
            handled2, msg2 = billing.handle_webhook(AISettings.load(), b'{}', 'sig')
            self.assertTrue(handled2)
            self.assertEqual(TokenWallet.load().balance_tokens, 100)
            self.assertEqual(TokenTransaction.objects.filter(kind='purchase').count(), 1)
