from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.crm.models import Customer
from apps.inventory.models import ConsumableRequest, Item, Stock, Warehouse
from apps.projects.models import Project, ProjectItemDelivery, ProjectItemLine


class ConsumableRequestEditSyncTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('admin', 'a@example.com', 'x')
        self.client.force_login(self.user)
        customer = Customer.objects.create(name='Client')
        self.p1 = Project.objects.create(name='One', customer=customer, status='in_progress')
        self.p2 = Project.objects.create(name='Two', customer=customer, status='in_progress')
        wh = Warehouse.objects.create(name='Main', code='W1')
        self.a = Item.objects.create(name='Valve', purchase_price=Decimal('10'), status='active')
        self.b = Item.objects.create(name='Elbow', purchase_price=Decimal('4'), status='active')
        for item in (self.a, self.b):
            Stock.objects.create(item=item, warehouse=wh, quantity=Decimal('100'))
        self._post(reverse('inventory:consumable_request_create'), self.p1, [(None, self.a, 10)])
        self.req = ConsumableRequest.objects.get()

    def _post(self, url, project, rows, deleted=()):
        existing = [r for r in rows if r[0]]
        data = {
            'is_active': 'on', 'priority': 'medium', 'project': project.pk if project else '',
            'items-TOTAL_FORMS': len(rows), 'items-INITIAL_FORMS': len(existing),
            'items-MIN_NUM_FORMS': 1, 'items-MAX_NUM_FORMS': 1000,
        }
        for i, (pk, item, qty) in enumerate(rows):
            data.update({f'items-{i}-id': pk or '', f'items-{i}-item': item.pk, f'items-{i}-quantity': qty})
            if pk in deleted and pk:
                data[f'items-{i}-DELETE'] = 'on'
        return self.client.post(url, data)

    def _edit(self, project, rows, deleted=()):
        return self._post(reverse('inventory:consumable_request_edit', args=[self.req.pk]),
                          project, rows, deleted)

    def _lines(self, project):
        return [(l.inventory_item_id, l.quantity, l.rate, l.line_net)
                for l in ProjectItemLine.objects.filter(project=project)]

    @property
    def row(self):
        return self.req.items.get().pk

    def test_item_changed(self):
        self.assertEqual(self._edit(self.p1, [(self.row, self.b, 3)]).status_code, 302)
        self.assertEqual(self._lines(self.p1), [(self.b.pk, 3, 4, 12)])
        self.req.refresh_from_db()
        self.assertEqual(self.req.total_cost, Decimal('12'))

    def test_quantity_changed_and_line_added_keep_price(self):
        ProjectItemLine.objects.update(rate=Decimal('15'))
        self._edit(self.p1, [(self.row, self.a, 6), (None, self.b, 2)])
        self.assertEqual(self._lines(self.p1), [(self.a.pk, 6, 15, 90), (self.b.pk, 2, 4, 8)])

    def test_line_removed(self):
        self._edit(self.p1, [(self.row, self.a, 10), (None, self.b, 2)])
        first, second = self.req.items.order_by('pk')
        self._edit(self.p1, [(first.pk, self.a, 10), (second.pk, self.b, 2)], deleted=(first.pk,))
        self.assertEqual(self._lines(self.p1), [(self.b.pk, 2, 4, 8)])

    def test_project_changed_and_cleared(self):
        self._edit(self.p2, [(self.row, self.a, 10)])
        self.assertEqual(self._lines(self.p1), [])
        self.assertEqual(self._lines(self.p2), [(self.a.pk, 10, 10, 100)])
        self._edit(None, [(self.row, self.a, 10)])
        self.assertFalse(ProjectItemLine.objects.exists())

    def test_other_project_lines_untouched(self):
        ProjectItemLine.objects.create(project=self.p1, group_name='Pipes', description='x',
                                       inventory_item=self.a, quantity=5, rate=1, line_net=5)
        self._edit(self.p1, [(self.row, self.b, 3)])
        self.assertIn((self.a.pk, 5, 1, 5), self._lines(self.p1))

    def test_delivered_quantity_protected(self):
        ProjectItemDelivery.objects.create(project=self.p1, item=self.a, quantity=5,
                                           delivered_date=date.today())
        before = self._lines(self.p1)
        for project, item, qty in ((self.p1, self.a, 4), (self.p1, self.b, 5), (self.p2, self.a, 10)):
            r = self._edit(project, [(self.row, item, qty)])
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, 'already delivered')
            self.assertEqual(self._lines(self.p1), before)
            self.assertEqual(self._lines(self.p2), [])
            self.req.refresh_from_db()
            self.assertEqual(self.req.project_id, self.p1.pk)
            line = self.req.items.get()
            self.assertEqual((line.item_id, line.quantity), (self.a.pk, 10))
        self.assertEqual(self._edit(self.p1, [(self.row, self.a, 5)]).status_code, 302)
        self.assertEqual(self._lines(self.p1), [(self.a.pk, 5, 10, 50)])

    def _withdraw(self, action):
        return self.client.post(
            reverse(f'inventory:consumable_request_{action}', args=[self.req.pk]),
            {'reason': 'Not needed'}, follow=True)

    def test_delete_and_reject_remove_only_this_requests_lines(self):
        for action in ('delete', 'reject'):
            with self.subTest(action):
                ProjectItemLine.objects.all().delete()
                ConsumableRequest.objects.all().delete()
                self._post(reverse('inventory:consumable_request_create'), self.p1, [(None, self.a, 10)])
                self.req = ConsumableRequest.objects.get()
                ProjectItemLine.objects.create(project=self.p1, group_name='Pipes', description='x',
                                               inventory_item=self.a, quantity=5, rate=1, line_net=5)
                self.assertEqual(len(self._lines(self.p1)), 2)
                self._withdraw(action)
                self.req.refresh_from_db()
                self.assertTrue(not self.req.is_active if action == 'delete' else self.req.status == 'rejected')
                self.assertEqual(self._lines(self.p1), [(self.a.pk, 5, 1, 5)])

    def test_delete_and_reject_blocked_once_delivered(self):
        ProjectItemDelivery.objects.create(project=self.p1, item=self.a, quantity=5,
                                           delivered_date=date.today())
        for action in ('delete', 'reject'):
            self.assertContains(self._withdraw(action), 'already delivered')
            self.req.refresh_from_db()
            self.assertTrue(self.req.is_active)
            self.assertEqual(self.req.status, 'pending')
            self.assertEqual(self._lines(self.p1), [(self.a.pk, 10, 10, 100)])
