"""Pad existing tax invoice numbers to SI/MM/YYYY/NNN (e.g. SI/12/2026/1 → SI/12/2026/001)."""

from django.core.management.base import BaseCommand

from apps.sales.invoice_numbering import reformat_existing_sales_invoice_numbers


class Command(BaseCommand):
    help = 'Reformat SI invoice numbers to SI/MM/YYYY/NNN (3-digit sequence, 2-digit month).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        dry = options['dry_run']
        changes = reformat_existing_sales_invoice_numbers(dry_run=dry)
        if not changes:
            self.stdout.write(self.style.SUCCESS('No invoice numbers needed padding.'))
            return
        prefix = 'Would rename' if dry else 'Renamed'
        for old, new in changes:
            self.stdout.write(f'  {prefix} {old} → {new}')
        self.stdout.write(self.style.SUCCESS(f'{len(changes)} invoice number(s).'))
