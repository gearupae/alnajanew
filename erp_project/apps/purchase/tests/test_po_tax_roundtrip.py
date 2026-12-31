"""Reopening a PO must show the tax settings it was saved with (and keep decimal qty)."""
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.finance.models import TaxCode
from apps.purchase.models import PurchaseOrder, Vendor


def _selected(html, name):
    m = re.search(r'<select[^>]*name="%s".*?</select>' % re.escape(name), html, re.S)
    return re.findall(r'<option value="([^"]*)"[^>]*selected', m.group(0)) if m else None


class PurchaseOrderTaxRoundTripTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser('a', 'a@example.com', 'x'))
        self.vendor = Vendor.objects.create(name='V')
        self.tc = TaxCode.objects.create(code='SR', name='Standard', rate=Decimal('5'), is_active=True)

    def _data(self, inclusive, tax_code, qty='3.5', **extra):
        d = {
            'order_date': '2026-12-31', 'vendor': self.vendor.pk, 'status': 'draft',
            'prices_include_vat': inclusive, 'discount_type': 'none', 'discount_value': '0',
            'round_off': '0', 'is_active': 'true',
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000', 'items-0-description': 'Pipe', 'items-0-quantity': qty,
            'items-0-unit_price': '10', 'items-0-tax_code': tax_code,
            'items-0-is_vat_inclusive': 'true' if inclusive == 'yes' else 'false',
        }
        d.update(extra)
        return d

    def test_saved_settings_shown_on_edit_both_ways(self):
        r = self.client.post('/purchase/orders/create/', self._data('no', self.tc.pk))
        self.assertEqual(r.status_code, 302)
        po = PurchaseOrder.objects.get()
        item = po.items.get()
        self.assertFalse(po.prices_include_vat)
        self.assertEqual(item.tax_code_id, self.tc.pk)
        self.assertEqual(item.quantity, Decimal('3.50'))  # not rounded to 4

        html = self.client.get(f'/purchase/orders/{po.pk}/edit/').content.decode()
        self.assertEqual(_selected(html, 'prices_include_vat'), ['no'])
        self.assertEqual(_selected(html, 'items-0-tax_code'), [str(self.tc.pk)])

        # Flip both: tax inclusive yes, line out of scope
        r = self.client.post(f'/purchase/orders/{po.pk}/edit/', self._data(
            'yes', '', **{'items-INITIAL_FORMS': '1', 'items-0-id': item.pk, 'items-0-purchase_order': po.pk}))
        self.assertEqual(r.status_code, 302)
        po.refresh_from_db(); item.refresh_from_db()
        self.assertTrue(po.prices_include_vat)
        self.assertIsNone(item.tax_code_id)
        html = self.client.get(f'/purchase/orders/{po.pk}/edit/').content.decode()
        self.assertEqual(_selected(html, 'prices_include_vat'), ['yes'])
        self.assertEqual(_selected(html, 'items-0-tax_code'), [''])

    def test_sales_forms_show_saved_tax_inclusive(self):
        from apps.sales.forms import EstimateForm, InvoiceForm
        for form_cls in (EstimateForm, InvoiceForm):
            for saved, shown in ((True, 'yes'), (False, 'no')):
                inst = form_cls._meta.model(prices_include_vat=saved)
                inst.pk = 999  # behave like a saved document
                html = str(form_cls(instance=inst)['prices_include_vat'])
                self.assertEqual(re.findall(r'<option value="(\w+)"[^>]*selected', html), [shown],
                                 f'{form_cls.__name__} saved={saved}')

    def test_overview_shows_line_vat_amount_after_toggling(self):
        self.client.post('/purchase/orders/create/', self._data('no', self.tc.pk, qty='4'))
        po = PurchaseOrder.objects.get(); item = po.items.get()
        edit = {'items-INITIAL_FORMS': '1', 'items-0-id': item.pk, 'items-0-purchase_order': po.pk}
        self.client.post(f'/purchase/orders/{po.pk}/edit/', self._data('no', '', qty='4', **edit))   # remove VAT
        html = self.client.get(f'/purchase/orders/{po.pk}/').content.decode()
        self.assertIn('0.00%', html)
        self.client.post(f'/purchase/orders/{po.pk}/edit/', self._data('no', self.tc.pk, qty='4', **edit))  # add back
        po.refresh_from_db()
        self.assertEqual(po.vat_amount, Decimal('2.00'))
        html = re.sub(r'\s+', ' ', self.client.get(f'/purchase/orders/{po.pk}/').content.decode())
        self.assertRegex(html, r'<td class="text-end text-nowrap"> 2\.00 <div class="small text-muted">5\.00%</div>')
