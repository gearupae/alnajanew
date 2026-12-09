from datetime import date

from django.test import TestCase

from apps.crm.models import Customer
from apps.sales.estimate_numbering import (
    generate_quotation_number,
    reformat_existing_estimate_numbers,
)
from apps.sales.models import Estimate


class QuotationNumberingTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            name='Test Customer',
            customer_type='customer',
        )

    def _estimate(self, number=None):
        est = Estimate(
            customer=self.customer,
            date=date(2026, 12, 9),
        )
        if number:
            est.estimate_number = number
        est.save()
        return est

    def test_first_quotation_is_quot_1900(self):
        est = self._estimate()
        self.assertEqual(est.estimate_number, 'QUOT-1900')

    def test_sequence_increments(self):
        first = self._estimate()
        second = self._estimate()
        self.assertEqual(first.estimate_number, 'QUOT-1900')
        self.assertEqual(second.estimate_number, 'QUOT-1901')
        self.assertEqual(generate_quotation_number(), 'QUOT-1902')

    def test_continues_after_highest_existing(self):
        self._estimate('QUOT-1910')
        est = self._estimate()
        self.assertEqual(est.estimate_number, 'QUOT-1911')

    def test_reformat_old_quo_year_numbers(self):
        old = self._estimate('QUO-2026-0001')
        other = self._estimate('QUO-2026-0002')
        changes = reformat_existing_estimate_numbers()
        old.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(old.estimate_number, 'QUOT-1900')
        self.assertEqual(other.estimate_number, 'QUOT-1901')
        self.assertEqual(changes, [('QUO-2026-0001', 'QUOT-1900'), ('QUO-2026-0002', 'QUOT-1901')])
        self.assertEqual(self._estimate().estimate_number, 'QUOT-1902')
