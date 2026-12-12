"""Deactivate customer accounts that are Active but missing VAT / B2B documents."""
from django.core.management.base import BaseCommand

from apps.crm.customer_compliance import deactivate_customers_missing_activation_compliance
from apps.crm.models import Customer


class Command(BaseCommand):
    help = (
        'Set CRM customers to Inactive when they are Active but missing '
        'VAT (TRN) / trade documents required by business rules.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report how many would be deactivated without saving.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        qs = Customer.objects.filter(is_active=True).exclude(status='inactive')
        if dry_run:
            from apps.crm.customer_compliance import customer_activation_blocking_labels

            count = sum(
                1 for c in qs.iterator() if customer_activation_blocking_labels(c)
            )
            self.stdout.write(self.style.WARNING(f'Would deactivate {count} customer(s).'))
            return

        count = deactivate_customers_missing_activation_compliance(qs)
        self.stdout.write(self.style.SUCCESS(f'Deactivated {count} customer(s) missing required documents.'))