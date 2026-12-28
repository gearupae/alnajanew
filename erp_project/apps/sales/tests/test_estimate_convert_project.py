from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.crm.models import Customer
from apps.inventory.models import Item
from apps.projects.models import Project, ProjectItemLine
from apps.sales.models import Estimate, EstimateItem


class EstimateConvertToProjectTests(TestCase):
    """Items reach a project only through an item request, never by converting."""

    def setUp(self):
        self.user = get_user_model().objects.create_superuser('admin', 'a@example.com', 'x')
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(name='Client', customer_type='customer')
        item = Item.objects.create(name='Valve', purchase_price=Decimal('10'), status='active')
        self.estimate = Estimate.objects.create(
            customer=self.customer, date=date.today(), valid_until=date.today(), status='quotation_won')
        for qty in (2, 3):
            EstimateItem.objects.create(estimate=self.estimate, inventory_item=item, description='Valve',
                                        quantity=qty, unit_price=Decimal('10'), rate=Decimal('12'))
        self.url = reverse('sales:estimate_convert_project', args=[self.estimate.pk])

    def test_dialog_has_no_include_lines_option(self):
        r = self.client.get(reverse('sales:estimate_detail', args=[self.estimate.pk]))
        self.assertContains(r, 'id="convertProjectModal"')
        self.assertNotContains(r, 'include_items')

    def test_new_project_gets_no_lines_even_from_an_old_open_page(self):
        self.client.post(self.url, {'convert_mode': 'new', 'include_items': '1'})
        self.estimate.refresh_from_db()
        self.assertIsNotNone(self.estimate.project)
        self.assertFalse(ProjectItemLine.objects.exists())

    def test_existing_project_gets_no_lines(self):
        project = Project.objects.create(name='One', customer=self.customer, status='in_progress')
        self.client.post(self.url, {'convert_mode': 'existing', 'project_id': project.pk, 'include_items': '1'})
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.project, project)
        self.assertFalse(ProjectItemLine.objects.exists())

    def test_company_settings_page_has_no_include_lines_switch(self):
        r = self.client.get(reverse('settings:company'))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'prompt_include_lines')
