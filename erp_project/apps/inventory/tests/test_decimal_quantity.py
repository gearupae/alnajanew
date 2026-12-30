"""Item quantities accept decimals (1.5 m, 0.75 kg) and are never silently rounded.

Run: DB_ENGINE=sqlite python3 manage.py test apps.inventory.tests.test_decimal_quantity -v 2
"""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings

from apps.inventory.forms import ConsumableRequestItemForm
from apps.inventory.models import Item
from apps.inventory.quantity import parse_quantity
from apps.projects.forms import ProjectItemDeliveryForm, ProjectItemReturnForm
from apps.purchase.forms import PurchaseOrderItemForm, PurchaseRequestItemForm
from apps.sales.forms import EstimateItemForm, InvoiceItemForm


class ParseQuantityTest(SimpleTestCase):
    def test_keeps_exact_decimals(self):
        for raw in ('1.5', '3.5', '0.75', '2.25'):
            self.assertEqual(parse_quantity(raw), D(raw))

    def test_rejects_instead_of_rounding(self):
        for raw in ('1.125', '0', '-1', 'abc', ''):
            with self.assertRaises(ValidationError):
                parse_quantity(raw)

    def test_zero_allowed_only_when_asked(self):
        self.assertEqual(parse_quantity('', allow_zero=True), D('0'))
        self.assertEqual(parse_quantity('0', allow_zero=True), D('0'))

    def test_whole_flag_rejects_fraction(self):
        with self.assertRaises(ValidationError):
            parse_quantity('2.5', whole=True)
        self.assertEqual(parse_quantity('2', whole=True), D('2'))


class QtyFormFieldsTest(SimpleTestCase):
    def test_qty_inputs_step_allows_decimals(self):
        forms = [
            (InvoiceItemForm, 'quantity'), (EstimateItemForm, 'quantity'),
            (EstimateItemForm, 'group_qty_multiplier'), (PurchaseRequestItemForm, 'quantity'),
            (PurchaseOrderItemForm, 'quantity'), (ProjectItemDeliveryForm, 'quantity'),
            (ProjectItemReturnForm, 'quantity'),
        ]
        for form_cls, name in forms:
            with self.subTest(form=form_cls.__name__, field=name):
                field = form_cls.base_fields[name]
                self.assertEqual(field.clean('0.75'), D('0.75'))
                step = field.widget.attrs.get('step')
                self.assertNotEqual(step, '1')


class WholeUnitConfigTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.cable = Item.objects.create(name='Cable', item_type='product', status='active', unit='m')
        cls.bracket = Item.objects.create(name='Bracket', item_type='product', status='active', unit='pcs')

    def test_default_pcs_whole_metre_decimal(self):
        self.assertTrue(self.bracket.requires_whole_quantity())
        self.assertFalse(self.cable.requires_whole_quantity())
        form = ConsumableRequestItemForm(data={'item': self.bracket.pk, 'quantity': '2.25'})
        self.assertFalse(form.is_valid())
        self.assertIn('quantity', form.errors)
        form = ConsumableRequestItemForm(data={'item': self.cable.pk, 'quantity': '2.25'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['quantity'], D('2.25'))
        # rejected, never rounded
        self.assertEqual(Item.normalize_quantity(self.bracket, D('2.25')), D('2.25'))

    def test_pcs_fraction_rejected_on_every_entry_form(self):
        from apps.inventory.forms import StockAdjustmentForm
        from apps.purchase.forms import PurchaseOrderItemForm, PurchaseRequestItemForm
        from apps.sales.forms import EstimateItemForm, InvoiceItemForm
        from apps.inventory.quantity import check_whole_quantity

        class Dummy:
            def __init__(self):
                self.errors = {}

            def add_error(self, f, m):
                self.errors[f] = m

        d = Dummy()
        check_whole_quantity(d, {'inventory_item': self.bracket, 'quantity': D('2.5')})
        self.assertIn('quantity', d.errors)
        d = Dummy()
        check_whole_quantity(d, {'inventory_item': self.bracket, 'quantity': D('3')})
        check_whole_quantity(d, {'inventory_item': self.cable, 'quantity': D('2.5')})
        self.assertEqual(d.errors, {})
        for form_cls in (InvoiceItemForm, EstimateItemForm, PurchaseRequestItemForm, PurchaseOrderItemForm):
            src = __import__('inspect').getsource(form_cls.clean)
            self.assertIn('check_whole_quantity', src, form_cls.__name__)
        self.assertIn('check_whole_quantity', __import__('inspect').getsource(StockAdjustmentForm.clean))

    @override_settings(INVENTORY_WHOLE_QUANTITY_UNITS=[])
    def test_empty_config_allows_decimals_everywhere(self):
        self.assertFalse(self.bracket.requires_whole_quantity())
        form = ConsumableRequestItemForm(data={'item': self.bracket.pk, 'quantity': '2.25'})
        self.assertTrue(form.is_valid(), form.errors)

    def test_serial_tracked_items_stay_whole(self):
        self.cable.track_by_serial = True
        self.assertTrue(self.cable.requires_whole_quantity())
