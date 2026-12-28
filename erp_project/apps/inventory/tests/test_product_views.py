from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.inventory.consumable_inventory_reports import report_product_summary
from apps.inventory.models import Item, Product, Stock, StockMovement, Warehouse


class ProductScreensTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('admin', 'a@example.com', 'x')
        self.client.force_login(self.user)
        self.w = Warehouse.objects.create(name='UAQ', code='UAQ')
        self.product = Product.objects.create(name='Pigtail Hose', unit='pcs')
        self.v1 = Item.objects.create(name='Pigtail Hose 90 cm', product=self.product, size='90 cm',
                                      brand='Mondial – PRC', purchase_price=Decimal('25'),
                                      selling_price=Decimal('35'), status='active')
        self.v2 = Item.objects.create(name='Pigtail Hose 60 cm', product=self.product, size='60 cm',
                                      brand='Mondial – PRC', purchase_price=Decimal('24'),
                                      selling_price=Decimal('33.6'), status='active')
        self.solo = Item.objects.create(name='Cable Tie', status='active')
        Stock.objects.create(item=self.v1, warehouse=self.w, quantity=Decimal('103'))
        Stock.objects.create(item=self.v2, warehouse=self.w, quantity=Decimal('7'))
        for item, q in ((self.v1, '103'), (self.v2, '7')):
            StockMovement.objects.create(item=item, warehouse=self.w, movement_type='in',
                                         quantity=Decimal(q), movement_date=date(2026, 12, 1))

    def test_item_list_groups_variants_under_product(self):
        r = self.client.get(reverse('inventory:item_list'))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('Pigtail Hose', html)
        self.assertIn('2 sizes', html)
        self.assertIn('1 brand', html)
        self.assertNotIn('collapse', html.split('<tbody', 1)[1].split('</tbody>', 1)[0])  # flat rows, no accordion
        self.assertIn('>110<', html.replace(' ', '').replace('\n', ''))  # combined qty
        self.assertIn('Cable Tie', html)  # stand-alone item still listed
        kinds = [e['kind'] for e in r.context['items']]
        self.assertEqual(sorted(kinds), ['item', 'product'])

    def test_search_by_product_and_legacy_code(self):
        self.v2.legacy_codes = '0022'
        self.v2.save(update_fields=['legacy_codes'])
        r = self.client.get(reverse('inventory:item_list'), {'search': '0022'})
        entries = r.context['items']
        self.assertEqual(len(entries), 1)
        self.assertEqual([v.pk for v in entries[0]['variants']], [self.v2.pk])

    def test_product_detail_shows_variants_and_totals(self):
        r = self.client.get(reverse('inventory:product_detail', args=[self.product.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['total_qty'], Decimal('110'))
        self.assertContains(r, '90 cm')
        self.assertContains(r, '60 cm')

    def test_product_detail_merge(self):
        r = self.client.post(reverse('inventory:product_detail', args=[self.product.pk]),
                             {'action': 'merge', 'source': self.v2.pk, 'target': self.v1.pk})
        self.assertEqual(r.status_code, 302)
        self.v2.refresh_from_db()
        self.assertFalse(self.v2.is_active)
        self.assertEqual(Stock.objects.get(item=self.v1, warehouse=self.w).quantity, Decimal('110'))

    def test_add_variant_prefill(self):
        r = self.client.get(reverse('inventory:item_create'), {'product': self.product.pk, 'size': '120 cm'})
        self.assertEqual(r.status_code, 200)
        form = r.context['form']
        self.assertEqual(form.initial['name'], 'Pigtail Hose 120 cm')
        self.assertEqual(form.initial['product'], self.product.pk)

    def test_product_summary_report(self):
        rep = report_product_summary(date(2026, 1, 1), date(2026, 12, 31))
        prod = [r for r in rep['rows'] if r['line'] == 'Product' and r['product'] == 'Pigtail Hose'][0]
        self.assertEqual(prod['closing'], 110.0)
        self.assertEqual(len([r for r in rep['rows'] if r['line'] == 'Variant']), 2)
