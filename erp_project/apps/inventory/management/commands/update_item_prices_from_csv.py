"""
Update inventory item PRICES (purchase + selling/min/max) from a CSV export.

Matches existing items by normalized name (same normalization as
update_inventory_from_xlsx). For each unambiguous match it sets:
    purchase_price, selling_price,
    minimum_selling_price (type=amount), maximum_selling_price (type=amount)
from the CSV row. Rows with a blank/zero purchase price are skipped (we never
zero out a price). Stock is NEVER touched. Ambiguous and unmatched rows are
skipped and reported.

CSV header (from the inventory export):
    item_code,name,description,...,purchase_price,selling_price,
    minimum_selling_price,maximum_selling_price,...

Usage:
    python manage.py update_item_prices_from_csv --file path/to/items.csv --dry-run
    python manage.py update_item_prices_from_csv --file path/to/items.csv
"""
from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.inventory.models import Item
# Reuse the exact name normalization used by the xlsx importer so matching is
# consistent across both tools.
from apps.inventory.management.commands.update_inventory_from_xlsx import _normalize_name


def _dec(value):
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return Decimal(s).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None


class Command(BaseCommand):
    help = 'Update item purchase + selling/min/max prices from a CSV (never touches stock).'

    def add_arguments(self, parser):
        parser.add_argument('--file', required=True, help='Path to the CSV export')
        parser.add_argument('--dry-run', action='store_true', help='Report changes without saving')

    def _build_name_index(self):
        index = {}
        for item in Item.objects.filter(is_active=True):
            index.setdefault(_normalize_name(item.name), []).append(item)
        return index

    def handle(self, *args, **options):
        path = options['file']
        dry_run = options['dry_run']

        try:
            with open(path, encoding='utf-8-sig', newline='') as fh:
                rows = list(csv.DictReader(fh))
        except FileNotFoundError as exc:
            raise CommandError(str(exc)) from exc

        if not rows:
            raise CommandError('No rows found in CSV.')
        required = {'name', 'purchase_price', 'selling_price'}
        missing = required - set(rows[0].keys())
        if missing:
            raise CommandError(f'CSV missing columns: {", ".join(sorted(missing))}')

        index = self._build_name_index()
        stats = {
            'rows': len(rows), 'matched': 0, 'updated': 0,
            'skipped_zero_price': 0, 'skipped_no_match': 0,
            'skipped_ambiguous': 0, 'unchanged': 0,
            'selling_from_formula': 0,
        }
        no_match, ambiguous, changes = [], [], []

        AMOUNT = Item.SELLING_PRICE_BOUND_AMOUNT

        @transaction.atomic
        def run():
            for row in rows:
                name = (row.get('name') or '').strip()
                if not name:
                    continue
                matches = index.get(_normalize_name(name), [])
                if len(matches) == 0:
                    stats['skipped_no_match'] += 1
                    if len(no_match) < 50:
                        no_match.append(name)
                    continue
                if len(matches) > 1:
                    stats['skipped_ambiguous'] += 1
                    if len(ambiguous) < 50:
                        ambiguous.append(name)
                    continue

                item = matches[0]
                pp = _dec(row.get('purchase_price'))
                if pp is None or pp <= 0:
                    stats['skipped_zero_price'] += 1
                    continue
                stats['matched'] += 1

                # Resolve selling/min/max from the CSV, but NEVER zero out a
                # price: when the CSV value is blank/<=0 fall back to the
                # default markup formula (selling/min = +40%, max = +100%) so
                # selling always tracks purchase as expected.
                f_sell, f_min, f_max = Item.compute_formula_prices(pp)
                sp = _dec(row.get('selling_price'))
                mn = _dec(row.get('minimum_selling_price'))
                mx = _dec(row.get('maximum_selling_price'))
                if sp is None or sp <= 0:
                    sp = f_sell
                    stats['selling_from_formula'] += 1
                if mn is None or mn <= 0:
                    mn = f_min
                if mx is None or mx <= 0:
                    mx = f_max

                update_fields = []
                if item.purchase_price != pp:
                    item.purchase_price = pp
                    update_fields.append('purchase_price')
                if sp is not None and item.selling_price != sp:
                    item.selling_price = sp
                    update_fields.append('selling_price')
                if mn is not None and (
                    item.minimum_selling_price != mn
                    or item.minimum_selling_price_type != AMOUNT
                ):
                    item.minimum_selling_price = mn
                    item.minimum_selling_price_type = AMOUNT
                    update_fields += ['minimum_selling_price', 'minimum_selling_price_type']
                if mx is not None and (
                    item.maximum_selling_price != mx
                    or item.maximum_selling_price_type != AMOUNT
                ):
                    item.maximum_selling_price = mx
                    item.maximum_selling_price_type = AMOUNT
                    update_fields += ['maximum_selling_price', 'maximum_selling_price_type']

                if update_fields:
                    if len(changes) < 40:
                        changes.append(f'{item.item_code} {name[:38]}: '
                                       f'PP->{item.purchase_price} SP->{item.selling_price}')
                    if not dry_run:
                        item.save(update_fields=list(dict.fromkeys(update_fields)))
                    stats['updated'] += 1
                else:
                    stats['unchanged'] += 1

            if dry_run:
                transaction.set_rollback(True)

        run()

        prefix = '[DRY RUN] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{prefix}Price update complete — '
            f'{stats["rows"]} rows | {stats["matched"]} matched | '
            f'{stats["updated"]} updated | {stats["unchanged"]} already current | '
            f'{stats["skipped_zero_price"]} skipped (blank/zero purchase price) | '
            f'{stats["skipped_ambiguous"]} ambiguous | {stats["skipped_no_match"]} no match | '
            f'{stats["selling_from_formula"]} selling filled by +40% formula (CSV had 0).'
        ))
        if changes:
            self.stdout.write('\nChanges (sample):')
            for c in changes:
                self.stdout.write(f'  {c}')
        if ambiguous:
            self.stdout.write('\nAmbiguous (duplicate names on system) — skipped:')
            for n in ambiguous:
                self.stdout.write(f'  - {n}')
        if no_match:
            self.stdout.write('\nNo match — skipped:')
            for n in no_match:
                self.stdout.write(f'  - {n}')
