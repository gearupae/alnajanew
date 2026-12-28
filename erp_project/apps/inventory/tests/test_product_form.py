from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.inventory.models import Item, Product, Stock, StockMovement, Warehouse


def row(bi, vi, **kw):
    return {f'b-{bi}-v-{vi}-{k}': str(v) for k, v in kw.items()}


class ProductFormTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('admin', 'a@example.com', 'x')
        self.client.force_login(self.user)
        self.wh = Warehouse.objects.create(name='UAQ', code='UAQ')
        from datetime import date
        from apps.finance.models import FiscalYear
        FiscalYear.objects.create(name='FY', start_date=date(date.today().year, 1, 1),
                                  end_date=date(date.today().year, 12, 31), is_active=True)
        self.url = reverse('inventory:product_create')
        from unittest import mock
        patcher = mock.patch('apps.inventory.models.StockMovement.post_to_accounting')
        self.post_to_accounting = patcher.start()
        self.addCleanup(patcher.stop)

    def _water(self):
        data = {'name': 'Water', 'unit': 'pcs',
                'b-0-brand': 'Al Ain', 'b-1-brand': 'Rivere'}
        data.update(row(0, 0, size='Small', purchase_price='1.00', selling_price='1.50', min_price='1.20',
                        max_price='2.00', opening_qty='10', opening_wh=self.wh.pk))
        data.update(row(0, 1, size='Large', purchase_price='2.00', selling_price='3.00',
                        opening_qty='30', opening_wh=self.wh.pk))
        data.update(row(1, 0, size='Small', purchase_price='0.90', selling_price='1.40',
                        opening_qty='10', opening_wh=self.wh.pk))
        return data

    def test_create_two_brands_with_opening_stock(self):
        r = self.client.post(self.url, self._water())
        self.assertEqual(r.status_code, 302, r.context and r.context.get('errors'))
        p = Product.objects.get(name='Water')
        variants = {(v.brand, v.size): v for v in p.variants.all()}
        self.assertEqual(set(variants), {('Al Ain', 'Small'), ('Al Ain', 'Large'), ('Rivere', 'Small')})
        small = variants[('Al Ain', 'Small')]
        self.assertEqual(small.minimum_selling_price, Decimal('1.20'))
        self.assertEqual(small.maximum_selling_price, Decimal('2.00'))
        self.assertEqual(small.status, 'active')
        self.assertEqual(p.total_qty, Decimal('50'))
        moves = StockMovement.objects.filter(item__product=p, movement_type='adjustment_plus')
        self.assertEqual(moves.count(), 3)
        self.assertEqual(set(moves.values_list('adjustment_reason', flat=True)), {'correction'})
        self.assertEqual(self.post_to_accounting.call_count, 3)  # same GL posting as Stock Adjustment
        # same size in two brands -> names stay unique
        self.assertNotEqual(small.name, variants[('Rivere', 'Small')].name)

    def test_edit_adds_size_changes_price_and_removes_empty_size(self):
        self.client.post(self.url, self._water())
        p = Product.objects.get(name='Water')
        small = p.variants.get(brand='Al Ain', size='Small')
        rivere = p.variants.get(brand='Rivere')
        extra = Item.objects.create(name='Water Medium', product=p, brand='Al Ain', size='Medium', status='active')
        data = {'name': 'Water', 'unit': 'pcs', 'b-0-brand': 'Al Ain', 'b-1-brand': 'Rivere'}
        data.update(row(0, 0, id=small.pk, size='Small', purchase_price='1.10', selling_price='1.60'))
        data.update(row(0, 1, id=extra.pk, size='Medium', remove='1'))
        data.update(row(0, 1000, size='Jumbo', purchase_price='5', selling_price='7'))
        data.update(row(1, 0, id=rivere.pk, size='Small', purchase_price='0.90', selling_price='1.40'))
        large = p.variants.get(brand='Al Ain', size='Large')
        data.update(row(0, 2, id=large.pk, size='Large', purchase_price='2', selling_price='3'))
        r = self.client.post(reverse('inventory:product_edit', args=[p.pk]), data)
        self.assertEqual(r.status_code, 302, r.context and r.context.get('errors'))
        small.refresh_from_db(); extra.refresh_from_db()
        self.assertEqual(small.purchase_price, Decimal('1.10'))
        self.assertFalse(extra.is_active)
        self.assertTrue(p.variants.filter(size='Jumbo', brand='Al Ain', is_active=True).exists())
        self.assertEqual(Stock.objects.get(item=small).quantity, Decimal('10'))  # stock untouched

    def test_cannot_remove_size_with_stock(self):
        self.client.post(self.url, self._water())
        p = Product.objects.get(name='Water')
        small = p.variants.get(brand='Al Ain', size='Small')
        data = {'name': 'Water', 'b-0-brand': 'Al Ain'}
        data.update(row(0, 0, id=small.pk, size='Small', remove='1'))
        r = self.client.post(reverse('inventory:product_edit', args=[p.pk]), data)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'still has stock')
        small.refresh_from_db()
        self.assertTrue(small.is_active)

    def test_validation_brand_required_duplicates_and_warehouse(self):
        data = {'name': 'Gloves', 'b-0-brand': ''}
        data.update(row(0, 0, size='M', opening_qty='5'))
        data.update(row(0, 1, size='m'))
        r = self.client.post(self.url, data)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'brand is required')
        self.assertContains(r, 'listed twice')
        self.assertContains(r, 'choose the warehouse')
        self.assertFalse(Product.objects.filter(name='Gloves').exists())

    def test_opening_stock_error_rolls_back(self):
        from apps.finance.models import FiscalYear
        FiscalYear.objects.all().delete()
        r = self.client.post(self.url, self._water())
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'fiscal year')
        self.assertFalse(Product.objects.filter(name='Water').exists())
        self.assertFalse(Item.objects.filter(brand='Al Ain').exists())

    def test_pages_render(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.client.post(self.url, self._water())
        p = Product.objects.get(name='Water')
        r = self.client.get(reverse('inventory:product_edit', args=[p.pk]))
        self.assertContains(r, 'Al Ain')
        self.assertContains(r, 'Rivere')
        r = self.client.get(reverse('inventory:product_detail', args=[p.pk]))
        self.assertEqual(len(r.context['brand_cards']), 2)
        self.assertEqual(r.context['total_qty'], Decimal('50'))
