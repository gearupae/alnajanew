from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.advances.models import CustomerAdvance
from apps.crm.models import Customer
from apps.finance.commission_calc import build_salesman_commission
from apps.hr.models import Department, Designation, Employee
from apps.sales.models import Invoice

User = get_user_model()


class CommissionReportTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('commadmin', 'comm@example.com', 'pass')
        sales_dept = Department.objects.create(name='Sales', code='SALES-COMM')
        sales_desig = Designation.objects.create(name='Salesman', department=sales_dept)
        self.sales_a = Employee.objects.create(
            first_name='Amina',
            last_name='Saleh',
            email='amina@example.com',
            employee_code='EMP-COMM-A',
            department=sales_dept,
            designation=sales_desig,
        )
        self.sales_b = Employee.objects.create(
            first_name='Omar',
            last_name='Nasser',
            email='omar@example.com',
            employee_code='EMP-COMM-B',
            department=sales_dept,
            designation=sales_desig,
        )
        self.developer = Employee.objects.create(
            first_name='Aamir',
            last_name='Riaz',
            email='aamir-comm@example.com',
            employee_code='EMP-COMM-DEV',
        )
        self.customer_a = Customer.objects.create(
            name='Alpha LLC',
            company='Alpha LLC',
            customer_type='customer',
            assigned_salesperson=self.sales_a,
        )
        self.customer_b = Customer.objects.create(
            name='Beta LLC',
            company='Beta LLC',
            customer_type='customer',
            assigned_salesperson=self.sales_b,
        )
        self.invoice_a = Invoice.objects.create(
            customer=self.customer_a,
            invoice_date=date(2026, 12, 10),
            status='paid',
            total_amount=Decimal('1000.00'),
            paid_amount=Decimal('400.00'),
        )
        Invoice.objects.create(
            customer=self.customer_a,
            invoice_date=date(2026, 12, 11),
            status='draft',
            total_amount=Decimal('200.00'),
            paid_amount=Decimal('0.00'),
        )
        self.approved_unpaid = Invoice.objects.create(
            customer=self.customer_a,
            invoice_date=date(2026, 12, 13),
            status='approved',
            total_amount=Decimal('2.94'),
            paid_amount=Decimal('0.00'),
        )
        Invoice.objects.create(
            customer=self.customer_b,
            invoice_date=date(2026, 12, 12),
            status='paid',
            total_amount=Decimal('800.00'),
            paid_amount=Decimal('800.00'),
        )
        CustomerAdvance.objects.create(
            customer=self.customer_a,
            date=date(2026, 12, 8),
            amount=Decimal('100.00'),
            vat_amount=Decimal('5.00'),
            status='posted',
        )
        CustomerAdvance.objects.create(
            customer=self.customer_a,
            date=date(2026, 12, 9),
            amount=Decimal('50.00'),
            vat_amount=Decimal('2.50'),
            status='draft',
        )
        CustomerAdvance.objects.create(
            customer=self.customer_b,
            date=date(2026, 12, 7),
            amount=Decimal('20.00'),
            vat_amount=Decimal('1.00'),
            status='posted',
        )

    def test_salesman_totals_use_assigned_paid_invoices_and_posted_advances(self):
        report = build_salesman_commission(self.sales_a)
        self.assertEqual(report['invoice_paid'], Decimal('400.00'))
        self.assertEqual(report['advance_total'], Decimal('105.00'))
        self.assertEqual(report['combined_total'], Decimal('505.00'))
        self.assertEqual(report['invoice_count'], 1)
        self.assertEqual(report['advance_count'], 1)
        self.assertEqual(report['invoices'][0].pk, self.invoice_a.pk)
        self.assertNotIn(self.approved_unpaid.pk, [inv.pk for inv in report['invoices']])

        other = build_salesman_commission(self.sales_b)
        self.assertEqual(other['invoice_paid'], Decimal('800.00'))
        self.assertEqual(other['advance_total'], Decimal('21.00'))
        self.assertEqual(other['combined_total'], Decimal('821.00'))

    def test_month_filter_limits_invoice_and_advance_dates(self):
        Invoice.objects.create(
            customer=self.customer_a,
            invoice_date=date(2026, 11, 2),
            status='paid',
            total_amount=Decimal('50.00'),
            paid_amount=Decimal('50.00'),
        )
        december = build_salesman_commission(self.sales_a, month_first=date(2026, 12, 1))
        november = build_salesman_commission(self.sales_a, month_first=date(2026, 11, 1))
        self.assertEqual(december['invoice_paid'], Decimal('400.00'))
        self.assertEqual(november['invoice_paid'], Decimal('50.00'))
        self.assertEqual(november['advance_total'], Decimal('0.00'))

    def test_commission_page_shows_selected_salesman_amounts(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('finance:commission_report'),
            {'employee': self.sales_a.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Amina Saleh')
        self.assertContains(response, self.invoice_a.invoice_number)
        self.assertNotContains(response, self.approved_unpaid.invoice_number)
        self.assertContains(response, '400.00')
        self.assertContains(response, '105.00')
        self.assertNotContains(response, 'Beta LLC')
        self.assertContains(response, 'Omar Nasser')
        self.assertNotContains(response, 'Aamir Riaz')
        self.assertContains(response, 'Export Excel')
        self.assertNotContains(response, 'Print')

    def test_commission_excel_export_follows_selected_salesman(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('finance:commission_export'),
            {'employee': self.sales_a.pk, 'month': '2026-12'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('commission_EMP-COMM-A_2026-12.xlsx', response['Content-Disposition'])
        self.assertTrue(response.content.startswith(b'PK'))

        from io import BytesIO
        from openpyxl import load_workbook

        wb = load_workbook(BytesIO(response.content))
        self.assertEqual(wb.sheetnames, ['Summary', 'Invoices', 'Advances'])
        invoice_numbers = [row[0] for row in wb['Invoices'].iter_rows(min_row=6, values_only=True) if row[0]]
        self.assertIn(self.invoice_a.invoice_number, invoice_numbers)
        self.assertNotIn(self.approved_unpaid.invoice_number, invoice_numbers)
