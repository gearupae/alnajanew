from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.inventory.item_merge import merge_items
from apps.inventory.models import (
    Item, ItemGroup, ItemGroupMembership, ItemMergeLog, Stock, StockMovement, Warehouse,
)


class MergeItemsTests(TestCase):
    def setUp(self):
        self.w1 = Warehouse.objects.create(name='Main', code='W1')
        self.w2 = Warehouse.objects.create(name='UAQ', code='W2')
        self.target = Item.objects.create(
            name='Ball Valve 1/2"', purchase_price=Decimal('14.00'),
            selling_price=Decimal('0.00'), status='active',
        )
        self.source = Item.objects.create(
            name='Ball Valve SMART ZEN 1/2"', purchase_price=Decimal('99.00'),
            selling_price=Decimal('19.60'), brand='Smart Zen', status='active',
        )
        Stock.objects.create(item=self.target, warehouse=self.w1, quantity=Decimal('38'))
        Stock.objects.create(item=self.source, warehouse=self.w1, quantity=Decimal('38'))
        Stock.objects.create(item=self.source, warehouse=self.w2, quantity=Decimal('2.5'))

    def _qty(self, item):
        return sum(s.quantity for s in Stock.objects.filter(item=item))

    def test_stock_added_and_source_deactivated(self):
        log = merge_items(self.source, self.target)
        self.assertEqual(self._qty(self.target), Decimal('78.5'))
        self.assertEqual(self._qty(self.source), Decimal('0'))
        self.source.refresh_from_db()
        self.target.refresh_from_db()
        self.assertFalse(self.source.is_active)
        self.assertIn(self.source.item_code, self.target.legacy_codes)
        self.assertEqual(log.stock_moved, {'Main': '38.00', 'UAQ': '2.50'})
        self.assertEqual(ItemMergeLog.objects.count(), 1)

    def test_prices_kept_zero_filled_and_brand_filled(self):
        merge_items(self.source, self.target)
        self.target.refresh_from_db()
        self.assertEqual(self.target.purchase_price, Decimal('14.00'))  # kept
        self.assertEqual(self.target.selling_price, Decimal('19.60'))   # was 0 → filled
        self.assertEqual(self.target.brand, 'Smart Zen')

    def test_movements_repointed_and_membership_deduped(self):
        mv = StockMovement.objects.create(
            item=self.source, warehouse=self.w1, movement_type='in', quantity=Decimal('1'),
            movement_date=date.today(),
        )
        g1 = ItemGroup.objects.create(name='G1')
        g2 = ItemGroup.objects.create(name='G2')
        ItemGroupMembership.objects.create(group=g1, item=self.target)
        ItemGroupMembership.objects.create(group=g1, item=self.source)
        ItemGroupMembership.objects.create(group=g2, item=self.source)
        merge_items(self.source, self.target)
        mv.refresh_from_db()
        self.assertEqual(mv.item_id, self.target.pk)
        self.assertEqual(
            set(ItemGroupMembership.objects.filter(item=self.target).values_list('group__name', flat=True)),
            {'G1', 'G2'},
        )
        self.assertFalse(ItemGroupMembership.objects.filter(item=self.source).exists())

    def test_rejects_self_and_inactive(self):
        with self.assertRaises(ValidationError):
            merge_items(self.target, self.target)
        merge_items(self.source, self.target)
        with self.assertRaises(ValidationError):
            merge_items(self.source, self.target)
