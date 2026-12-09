from django.core.management.base import BaseCommand

from apps.sales.estimate_numbering import reformat_existing_estimate_numbers


class Command(BaseCommand):
    help = 'Rename QUO-YYYY-NNNN quotation numbers to QUOT-1900, QUOT-1901, …'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        dry = options['dry_run']
        changes = reformat_existing_estimate_numbers(dry_run=dry)
        if not changes:
            self.stdout.write('No quotation numbers to rename.')
            return
        for old, new in changes:
            self.stdout.write(f'{old} → {new}')
        self.stdout.write(self.style.SUCCESS(f'{len(changes)} number(s){" (dry run)" if dry else ""}.'))
