"""Tests for the AI estimator: drawing analysis (mocked), wallet metering, Stripe webhook."""
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase, override_settings

from . import billing, drawing
from .config import conf
from .models import DrawingAnalysis, TokenTransaction, TokenWallet, change_tokens
from .services import InsufficientTokens

AI_CFG = {
    'ENABLED': True,
    'ANTHROPIC_API_KEY': 'sk-ant-test',
    'MODEL': 'claude-opus-4-8',
    'MAX_TOKENS_PER_CALL': 8000,
    'MAX_PAGES': 8,
    'IMAGE_WIDTH': 1600,
    'BASE_AED_PER_1K_TOKENS': '0.05',
    'MARKUP_MULTIPLIER': '2',
    'STRIPE_SECRET_KEY': 'sk_test_x',
    'STRIPE_PUBLISHABLE_KEY': 'pk_test_x',
    'STRIPE_WEBHOOK_SECRET': 'whsec_x',
}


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


@override_settings(AI_ESTIMATOR=AI_CFG)
class DrawingAnalysisTests(TestCase):
    def setUp(self):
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
        bv = groups['BURNER SIDE'][0]
        self.assertEqual(bv['inventory_item_id'], 10)
        self.assertTrue(bv['matched'])
        self.assertEqual(bv['quantity'], 12)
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
        self.assertFalse(TokenTransaction.objects.filter(kind='consume').exists())


@override_settings(AI_ESTIMATOR=AI_CFG)
class PricingTests(TestCase):
    def test_sell_rate_includes_markup(self):
        from decimal import Decimal
        # base 0.05 x markup 2 = 0.10 AED per 1,000 tokens
        self.assertEqual(conf.sell_aed_per_1k, Decimal('0.10'))

    def test_tokens_for_aed(self):
        # 5 AED at 0.10/1k => 50,000 tokens (half of the 100k the raw 0.05 cost would give)
        self.assertEqual(conf.tokens_for_aed(5), 50_000)
        self.assertEqual(conf.tokens_for_aed(0), 0)

    def test_sell_rate_override(self):
        from decimal import Decimal
        with override_settings(AI_ESTIMATOR={**AI_CFG, 'SELL_AED_PER_1K': '0.20'}):
            self.assertEqual(conf.sell_aed_per_1k, Decimal('0.20'))
            self.assertEqual(conf.tokens_for_aed(10), 50_000)


class FakeStripe:
    class Webhook:
        event = None

        @classmethod
        def construct_event(cls, payload, sig, secret):
            return cls.event

    class checkout:
        class Session:
            session = None

            @classmethod
            def retrieve(cls, session_id):
                return cls.session

    api_key = None


@override_settings(AI_ESTIMATOR=AI_CFG)
class WebhookTests(TestCase):
    def _event(self):
        return {
            'type': 'checkout.session.completed',
            'data': {'object': {'id': 'cs_test_1', 'metadata': {'tokens': '100', 'aed': '10'}, 'payment_intent': 'pi_1'}},
        }

    def test_webhook_credits_once(self):
        FakeStripe.Webhook.event = self._event()
        with mock.patch.object(billing, '_stripe', return_value=FakeStripe):
            handled, _ = billing.handle_webhook(conf, b'{}', 'sig')
            self.assertTrue(handled)
            self.assertEqual(TokenWallet.load().balance_tokens, 100)
            handled2, msg2 = billing.handle_webhook(conf, b'{}', 'sig')
            self.assertTrue(handled2)
            self.assertEqual(TokenWallet.load().balance_tokens, 100)
            self.assertEqual(TokenTransaction.objects.filter(kind='purchase').count(), 1)


@override_settings(AI_ESTIMATOR=AI_CFG)
class ReturnCreditTests(TestCase):
    def _paid(self):
        return {'id': 'cs_ret_1', 'payment_status': 'paid',
                'metadata': {'tokens': '250', 'aed': '25'}, 'payment_intent': 'pi_2'}

    def test_return_credits_once_when_paid(self):
        FakeStripe.checkout.Session.session = self._paid()
        with mock.patch.object(billing, '_stripe', return_value=FakeStripe):
            ok, msg = billing.verify_and_credit(conf, 'cs_ret_1')
            self.assertTrue(ok)
            self.assertEqual(TokenWallet.load().balance_tokens, 250)
            ok2, _ = billing.verify_and_credit(conf, 'cs_ret_1')
            self.assertTrue(ok2)
            self.assertEqual(TokenWallet.load().balance_tokens, 250)
            self.assertEqual(TokenTransaction.objects.filter(kind='purchase').count(), 1)

    def test_return_does_not_credit_when_unpaid(self):
        FakeStripe.checkout.Session.session = {**self._paid(), 'id': 'cs_ret_2', 'payment_status': 'unpaid'}
        with mock.patch.object(billing, '_stripe', return_value=FakeStripe):
            ok, msg = billing.verify_and_credit(conf, 'cs_ret_2')
            self.assertFalse(ok)
            self.assertEqual(TokenWallet.load().balance_tokens, 0)
