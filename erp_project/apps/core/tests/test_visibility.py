"""Data visibility and role can_view_all_data."""
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.core.visibility import user_has_elevated_data_access
from apps.sales.approval_rules import user_is_estimate_approver_portal
from apps.settings_app.models import Role, UserRole

User = get_user_model()


class ElevatedDataAccessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('scope_user', password='x')
        self.role = Role.objects.create(
            name='Finance Lead',
            code='finance_lead_test',
            can_view_all_data=False,
        )
        UserRole.objects.create(user=self.user, role=self.role)

    def test_can_view_all_data_grants_elevated_access(self):
        self.assertFalse(user_has_elevated_data_access(self.user))
        self.role.can_view_all_data = True
        self.role.save(update_fields=['can_view_all_data'])
        self.assertTrue(user_has_elevated_data_access(self.user))

    def test_elevated_user_skips_estimate_approver_portal(self):
        from unittest.mock import patch

        self.role.can_view_all_data = True
        self.role.save(update_fields=['can_view_all_data'])
        with patch(
            'apps.sales.approval_rules.user_is_any_estimate_approver',
            return_value=True,
        ):
            self.assertFalse(user_is_estimate_approver_portal(self.user))