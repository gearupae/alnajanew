"""
Backfill item selling prices from the default markup formula.

Formula (markup on purchase price):
    selling price = minimum selling price = purchase price + 40%
    maximum selling price            = purchase price + 100%
Both bounds are stored as fixed AED amounts (amount type).

By default this OVERWRITES every item that has a purchase price, replacing any
manually-set selling/min/max prices. Items with no purchase price (<= 0) are
left untouched because there is nothing to compute from.

Usage:
    python manage.py backfill_item_prices --dry-run     # preview only
    python manage.py backfill_item_prices               # apply (overwrite all)
    python manage.py backfill_item_prices --only-blank   # fill only items with no selling price
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.inventory.models import Item


class Command(BaseCommand):
    help = "Set item selling/min/max prices from the purchase-price markup formula."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would change without saving.',
        )
        parser.add_argument(
            '--only-blank',
            action='store_true',
            help='Only fill items whose selling price is not set (preserve manual prices).',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        only_blank = options['only_blank']
        overwrite = not only_blank

        changed = 0
        skipped_no_purchase = 0
        skipped_has_price = 0
        total = 0

        qs = Item.objects.all().order_by('item_code')

        with transaction.atomic():
            for item in qs.iterator():
                total += 1
                prices = Item.compute_formula_prices(item.purchase_price)
                if prices is None:
                    skipped_no_purchase += 1
                    continue
                if only_blank and (item.selling_price or 0) > 0:
                    skipped_has_price += 1
                    continue
                selling, minimum, maximum = prices
                if dry_run:
                    self.stdout.write(
                        f"{item.item_code} {item.name[:40]:40} "
                        f"cost={item.purchase_price} -> sell/min={selling} max={maximum} "
                        f"(was sell={item.selling_price} min={item.minimum_selling_price} "
                        f"max={item.maximum_selling_price})"
                    )
                    changed += 1
                    continue
                item.apply_formula_prices(overwrite=overwrite)
                # Save only the price fields to avoid re-triggering unrelated logic.
                item.save(update_fields=[
                    'selling_price',
                    'minimum_selling_price',
                    'minimum_selling_price_type',
                    'maximum_selling_price',
                    'maximum_selling_price_type',
                ])
                changed += 1

            if dry_run:
                self.stdout.write(self.style.WARNING('DRY RUN — rolling back, nothing saved.'))
                transaction.set_rollback(True)

        self.stdout.write(self.style.SUCCESS(
            f"Items scanned: {total} | priced: {changed} | "
            f"skipped (no purchase price): {skipped_no_purchase} | "
            f"skipped (already priced): {skipped_has_price}"
        ))
