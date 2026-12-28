from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.inventory.models import Item, Product
from apps.inventory.picker import group_select2_results, picker_label


class VariantPickerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('admin', 'a@example.com', 'x')
        self.client.force_login(self.user)
        self.p = Product.objects.create(name='Pigtail Hose')
        self.v90 = Item.objects.create(name='Pigtail Hose 90 cm', product=self.p, size='90 cm',
                                       brand='Mondial – PRC', legacy_codes='ITEM-2026-0379',
                                       purchase_price=Decimal('25'), status='active')
        self.v60 = Item.objects.create(name='Pigtail Hose 60 cm', product=self.p, size='60 cm',
                                       brand='Mondial – PRC', status='active')
        self.other = Item.objects.create(name='Ball Valve 1/2"', status='active')

    def test_label_includes_brand_once(self):
        self.assertEqual(picker_label(self.v90), f'{self.v90.item_code} — Pigtail Hose 90 cm · Mondial – PRC')

    def test_grouping_wraps_variants(self):
        rows = [{'id': 1, 'product_id': 5, 'product': 'P'}, {'id': 2, 'product_id': 5, 'product': 'P'},
                {'id': 3, 'product_id': None}, {'id': 4, 'product_id': 6, 'product': 'Q'}]
        out = group_select2_results(rows)
        self.assertEqual(out[0]['text'], 'P')
        self.assertEqual([c['id'] for c in out[0]['children']], [1, 2])
        self.assertEqual([r['id'] for r in out[1:]], [3, 4])

    def test_item_picker_search_finds_merged_code_and_size(self):
        r = self.client.get(reverse('inventory:item_picker_search'), {'q': '0379'})
        ids = [x['id'] for x in r.json()['results']]
        self.assertEqual(ids, [self.v90.pk])
        r = self.client.get(reverse('inventory:item_picker_search'), {'q': 'pigtail'})
        res = r.json()['results']
        self.assertEqual([x['size'] for x in res], ['60 cm', '90 cm'])  # variants together, by size
        self.assertEqual(res[0]['product'], 'Pigtail Hose')

    def test_bill_picker_search_by_product_and_legacy_code(self):
        r = self.client.get(reverse('purchase:bill_item_picker_search'), {'q': 'ITEM-2026-0379'})
        self.assertEqual([x['id'] for x in r.json()['results']], [self.v90.pk])
        self.assertIn('Mondial', r.json()['results'][0]['text'])

    def test_purchase_and_estimate_data_carry_variant_fields(self):
        from apps.purchase.views import _active_inventory_items_data
        from apps.sales.views import _inventory_items_for_estimate_json, _invoice_inventory_items_data

        for rows in (_active_inventory_items_data(), _inventory_items_for_estimate_json(),
                     _invoice_inventory_items_data()):
            by_id = {r['id']: r for r in rows}
            self.assertEqual(by_id[self.v90.pk]['product'], 'Pigtail Hose')
            self.assertEqual(by_id[self.v90.pk]['size'], '90 cm')
            self.assertIn('Mondial', by_id[self.v90.pk]['label'])
            order = [r['id'] for r in rows]
            self.assertEqual(abs(order.index(self.v90.pk) - order.index(self.v60.pk)), 1)

    def test_project_delivery_form_labels(self):
        from apps.projects.forms import ProjectItemDeliveryForm

        form = ProjectItemDeliveryForm()
        form.fields['item'].queryset = Item.objects.filter(pk=self.v90.pk)
        labels = [label for _, label in form.fields['item'].choices]
        self.assertIn(picker_label(self.v90), labels)


class VariantCatalogTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('admin2', 'b@example.com', 'x')
        self.client.force_login(self.user)
        p = Product.objects.create(name='Water')
        Item.objects.create(name='Water Small', product=p, brand='Al Ain', size='Small', status='active')
        Item.objects.create(name='Water Large', product=p, brand='Al Ain', size='Large', status='active')
        Item.objects.create(name='Water Small Rivere', product=p, brand='Rivere', size='Small', status='active')
        Item.objects.create(name='Fitting Service', item_type='service', status='active')

    def test_catalog_lists_variants_with_brand_and_size(self):
        r = self.client.get(reverse('inventory:item_variant_catalog'))
        rows = r.json()['results']
        water = [x for x in rows if x['product'] == 'Water']
        self.assertEqual([(x['brand'], x['size']) for x in water],
                         [('Al Ain', 'Large'), ('Al Ain', 'Small'), ('Rivere', 'Small')])
        self.assertTrue(any(x['item_type'] == 'service' for x in rows))

    def test_catalog_product_filter(self):
        r = self.client.get(reverse('inventory:item_variant_catalog'), {'item_type': 'product'})
        self.assertFalse(any(x['item_type'] == 'service' for x in r.json()['results']))

    def test_forms_include_picker(self):
        for name in ('sales:estimate_create', 'sales:invoice_create', 'purchase:pr_create',
                     'purchase:po_create', 'inventory:consumable_request_create'):
            r = self.client.get(reverse(name))
            self.assertContains(r, 'window.VariantPicker', msg_prefix=name)
            self.assertContains(r, 'VariantPicker.attach(', msg_prefix=name)
