"""
Vendor Bill VAT rounding.

The create-page JavaScript rounds VAT half-up (e.g. 4.50 x 5% = 0.225 -> 0.23).
The server must match so the saved bill (overview/edit) shows the same total the
user saw on the create screen — not a fil less from banker's rounding.

Run: python manage.py test apps.purchase.tests.test_bill_vat_rounding -v 2
"""
from datetime import date
from decimal import Decimal

from django.test import TestCase

from apps.finance.models import TaxCode
from apps.purchase.models import Vendor, VendorBill, VendorBillItem


class VendorBillVatRoundingTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vat5 = TaxCode.objects.create(
            code='VAT5', name='Standard 5%', rate=Decimal('5.00'), is_default=True
        )
        cls.vendor = Vendor.objects.create(name='Rounding Vendor')

    def _bill_with(self, *lines):
        today = date.today()
        bill = VendorBill.objects.create(vendor=self.vendor, bill_date=today, due_date=today)
        for qty, price in lines:
            VendorBillItem.objects.create(
                bill=bill, description='x', quantity=Decimal(qty),
                unit_price=Decimal(price), tax_code=self.vat5,
            )
        bill.calculate_totals()
        bill.refresh_from_db()
        return bill

    def test_half_up_line_vat(self):
        # 4.50 x 5% = 0.225 -> 0.23 (half-up), not 0.22 (banker's)
        item = VendorBillItem(
            bill=self._bill_with(('1', '0.01')), description='x',
            quantity=Decimal('1'), unit_price=Decimal('4.50'), tax_code=self.vat5,
        )
        item.bill = item.bill  # keep FK
        item.save()
        self.assertEqual(item.vat_amount, Decimal('0.23'))

    def test_bill_total_matches_create_screen(self):
        # Mirrors BILL-2026-0040: lines 4.50 x1 and 3.00 x7 at 5%.
        bill = self._bill_with(('1', '4.50'), ('7', '3.00'))
        self.assertEqual(bill.subtotal, Decimal('25.50'))
        self.assertEqual(bill.vat_amount, Decimal('1.28'))   # 0.23 + 1.05
        self.assertEqual(bill.total_amount, Decimal('26.78'))
