r"""
Update inventory stock details from Al Najah STOCK DETAILS.xlsx (Sheet3).

Matches existing items by description + size. Updates quantity, unit,
purchase price, and brand. Creates items that are on the sheet but missing
from the catalog.

Usage:
    python manage.py update_stock_details_xlsx --file ../STOCK\ DETAILS.xlsx --dry-run
    python manage.py update_stock_details_xlsx --file ../STOCK\ DETAILS.xlsx
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

import openpyxl
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.finance.models import TaxCode
from apps.inventory.models import Item, Stock, Warehouse

PLACEHOLDER_BRANDS = {
    '',
    'none',
    'to be verified',
    'to verify',
    'n/a',
    'na',
    '-',
}


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    try:
        import math
        if isinstance(value, float) and math.isnan(value):
            return True
    except TypeError:
        pass
    return False


def _cell_str(value) -> str:
    if _is_blank(value):
        return ''
    text = str(value).strip()
    if re.match(r'^\d{4}-\d{2}-\d{2}', text):
        return ''
    return text


def _parse_decimal(value) -> Decimal | None:
    if _is_blank(value):
        return None
    try:
        return Decimal(str(value)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None


def _normalize_unit(raw: str) -> str:
    unit = _cell_str(raw).lower().replace("'", '').replace('.', '')
    mapping = {
        'no': 'pcs',
        'nos': 'pcs',
        'ea': 'pcs',
        'each': 'pcs',
        'pcs': 'pcs',
        'pc': 'pcs',
        'meter': 'm',
        'metre': 'm',
        'mtr': 'm',
        'length': 'length',
        'lengths': 'length',
        'lot': 'lot',
        'box': 'box',
        'boxes': 'box',
        'pkt': 'pkt',
        'packt': 'pkt',
        'doz': 'doz',
        'kg': 'kg',
        'units': 'units',
        'roll': 'roll',
        'rolls': 'roll',
        'set': 'set',
        'l': 'l',
        'litter': 'l',
        'liter': 'l',
        'pair': 'pair',
        'bundle': 'bundle',
    }
    return mapping.get(unit, unit or 'pcs')[:20]


def normalize_name(value: str) -> str:
    text = _cell_str(value).lower()
    text = text.replace('″', '"').replace('“', '"').replace('”', '"').replace("''", '"')
    text = text.replace('×', ' x ').replace('*', ' x ')
    text = re.sub(r'([a-z])(\d)', r'\1 \2', text)
    text = re.sub(r'(\d)([a-z])', r'\1 \2', text)
    text = re.sub(r'(?<!\d)(\d)(\d/\d)', r'\1 \2', text)
    text = re.sub(r'(\d)\s*"', r'\1"', text)
    text = re.sub(r'[–—-]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def size_signature(value: str) -> tuple[str, ...]:
    text = normalize_name(value)
    text = text.replace('"', ' in ')
    mm = tuple(re.findall(r'(\d+(?:\.\d+)?)\s*mm\b', text))
    text = re.sub(r'(\d+)\s+(\d+/\d+)', r'\1+\2', text)
    inches = []
    for match in re.finditer(r'\d+\+\d+/\d+|\d+/\d+', text):
        inches.append(match.group().replace('+', ' '))
    if not inches:
        for match in re.finditer(r'\b(\d+(?:\.\d+)?)\s*in\b', text):
            inches.append(match.group(1))
    return tuple(inches + [f'{m}mm' for m in mm])


TOKEN_SYNONYMS = {
    'bent': 'bend',
    'clipe': 'clip',
    'saddile': 'saddle',
    'saddle': 'saddle',
    'coupler': 'coupler',
    'niple': 'nipple',
    'whether': 'weather',
    'scheild': 'shield',
    'litter': 'liter',
}

FILLER_TOKENS = {
    'x', 'mm', 'in', 'nos', 'pcs', 'sch', 'the', 'of', 'and', 'for',
    'a', 'to', 'with', 'thread', 'schedule', 'listed', 'ul', 'type',
}


def desc_tokens(value: str) -> set[str]:
    text = normalize_name(value)
    text = re.sub(r'[^a-z0-9/\s]', ' ', text)
    tokens = set()
    for word in text.split():
        word = TOKEN_SYNONYMS.get(word, word)
        if word in FILLER_TOKENS or re.fullmatch(r'[\d/.]+', word):
            continue
        tokens.add(word)
    return tokens


def display_name(desc: str, size: str) -> str:
    desc = _cell_str(desc)
    size = _cell_str(size)
    if size and size.lower() not in desc.lower():
        return f'{desc} {size}'.strip()
    return desc


def real_brand(value) -> str:
    brand = _cell_str(value)
    if brand.lower() in PLACEHOLDER_BRANDS:
        return ''
    return brand[:120]


def load_sheet3_rows(path: str) -> list[dict]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if 'Sheet3' in wb.sheetnames:
        ws = wb['Sheet3']
    else:
        ws = wb[wb.sheetnames[-1]]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    header_idx = None
    for idx, row in enumerate(rows[:8]):
        headers = [_cell_str(v).lower() for v in row]
        if any('material description' in h or h == 'item description' for h in headers):
            header_idx = idx
            headers_raw = [_cell_str(v) for v in row]
            break
    if header_idx is None:
        raise CommandError('Could not find Sheet3 header row (Material Description).')

    lower = [h.lower() for h in headers_raw]

    def find(*names):
        for name in names:
            for i, h in enumerate(lower):
                if h == name.lower() or name.lower() in h:
                    return i
        return None

    idx_desc = find('Material Description', 'ITEM DESCRIPTION', 'ITEM')
    idx_size = find('Size')
    idx_qty = find('Stock Quantity', 'QTY')
    idx_unit = find('Unit')
    idx_price = find('Actual Unit Price (AED)', 'Unit Price')
    idx_brand = find('Brand / Manufacturer', 'Brand')
    if idx_desc is None:
        raise CommandError('Material Description column not found.')

    data = []
    seen = {}
    for row in rows[header_idx + 1:]:
        if not row:
            continue
        desc = _cell_str(row[idx_desc] if idx_desc < len(row) else '')
        if not desc:
            continue
        size = _cell_str(row[idx_size] if idx_size is not None and idx_size < len(row) else '')
        key = normalize_name(display_name(desc, size))
        rec = {
            'desc': desc,
            'size': size,
            'name': display_name(desc, size),
            'qty': _parse_decimal(row[idx_qty] if idx_qty is not None and idx_qty < len(row) else None),
            'unit': _normalize_unit(row[idx_unit] if idx_unit is not None and idx_unit < len(row) else ''),
            'price': _parse_decimal(row[idx_price] if idx_price is not None and idx_price < len(row) else None),
            'brand': real_brand(row[idx_brand] if idx_brand is not None and idx_brand < len(row) else ''),
        }
        seen[key] = rec
    data.extend(seen.values())
    return data


class Command(BaseCommand):
    help = 'Update inventory stock, unit, cost, and brand from STOCK DETAILS.xlsx Sheet3.'

    def add_arguments(self, parser):
        parser.add_argument('--file', type=str, required=True)
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--warehouse', type=str, default='Main Warehouse')
        parser.add_argument('--create-missing', action='store_true', default=True)
        parser.add_argument('--no-create-missing', action='store_false', dest='create_missing')

    def _next_item_code(self) -> str:
        codes = Item.objects.filter(item_code__regex=r'^\d+$').values_list('item_code', flat=True)
        nums = [int(c) for c in codes if str(c).isdigit()]
        nxt = (max(nums) + 1) if nums else 1
        return str(nxt).zfill(4)

    def _find_item(self, row: dict, catalog: list[tuple]) -> tuple[Item | None, str]:
        target = normalize_name(row['name'])
        t_tokens = desc_tokens(row['name'])
        t_size = size_signature(row['size'] or row['name'])

        exact = [item for item, key, *_rest in catalog if key == target]
        if len(exact) == 1:
            return exact[0], 'exact'
        if len(exact) > 1:
            return None, 'ambiguous'

        scored = []
        for item, key, i_tokens, i_size in catalog:
            if t_size and i_size and t_size != i_size:
                continue
            if not t_tokens or not i_tokens:
                continue
            overlap = len(t_tokens & i_tokens) / len(t_tokens)
            if overlap < 0.7:
                continue
            size_bonus = 1 if (t_size and i_size == t_size) else 0
            scored.append((size_bonus, overlap, abs(len(i_tokens) - len(t_tokens)), item, i_size))
        if not scored:
            return None, 'none'
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        if t_size:
            sized = [s for s in scored if s[4] == t_size]
            if len({s[3].pk for s in sized}) == 1:
                return sized[0][3], 'token'
            if sized:
                return None, 'ambiguous'
        best = [s for s in scored if s[0] == scored[0][0] and s[1] == scored[0][1]]
        if len({s[3].pk for s in best}) != 1:
            return None, 'ambiguous'
        return best[0][3], 'token'

    def handle(self, *args, **options):
        path = options['file']
        dry_run = options['dry_run']
        create_missing = options['create_missing']
        try:
            rows = load_sheet3_rows(path)
        except FileNotFoundError as exc:
            raise CommandError(str(exc)) from exc
        if not rows:
            raise CommandError('No stock rows found.')

        warehouse = Warehouse.objects.filter(name__iexact=options['warehouse'], is_active=True).first()
        if not warehouse:
            warehouse = Warehouse.objects.filter(is_active=True).order_by('pk').first()
        if not warehouse:
            raise CommandError('No active warehouse found.')

        tax_code = TaxCode.objects.filter(code='VAT5', is_active=True).first()
        if not tax_code:
            tax_code = TaxCode.objects.filter(rate=Decimal('5.00'), is_active=True).first()

        catalog = []
        for item in Item.objects.filter(is_active=True):
            catalog.append((
                item,
                normalize_name(item.name),
                desc_tokens(item.name),
                size_signature(item.name),
            ))

        stats = {
            'rows': len(rows),
            'matched': 0,
            'created': 0,
            'updated': 0,
            'stock_updated': 0,
            'ambiguous': 0,
            'skipped': 0,
        }
        created_names = []
        unmatched = []

        @transaction.atomic
        def run():
            next_code_n = None
            for row in rows:
                item, kind = self._find_item(row, catalog)
                if kind == 'ambiguous':
                    stats['ambiguous'] += 1
                    unmatched.append(f'ambiguous: {row["name"]}')
                    continue
                created = False
                if item is None:
                    if not create_missing:
                        stats['skipped'] += 1
                        unmatched.append(row['name'])
                        continue
                    if next_code_n is None:
                        next_code_n = int(self._next_item_code())
                    item = Item(
                        name=row['name'][:200],
                        unit=row['unit'] or 'pcs',
                        purchase_price=row['price'] or Decimal('0.00'),
                        selling_price=row['price'] or Decimal('0.00'),
                        brand=row['brand'],
                        status='active',
                        item_type='product',
                        tax_code=tax_code,
                    )
                    item.item_code = str(next_code_n).zfill(4)
                    next_code_n += 1
                    if not dry_run:
                        item.save()
                    catalog.append((
                        item,
                        normalize_name(item.name),
                        desc_tokens(item.name),
                        size_signature(item.name),
                    ))
                    stats['created'] += 1
                    created = True
                    created_names.append(f'{item.item_code} {item.name}')
                else:
                    stats['matched'] += 1

                fields = []
                if row['unit'] and row['unit'] != item.unit:
                    item.unit = row['unit']
                    fields.append('unit')
                if row['price'] is not None and row['price'] != item.purchase_price:
                    item.purchase_price = row['price']
                    fields.append('purchase_price')
                if row['brand'] and row['brand'] != item.brand:
                    item.brand = row['brand']
                    fields.append('brand')
                if fields and not created:
                    if not dry_run:
                        item.save(update_fields=fields + ['updated_at'])
                    stats['updated'] += 1

                if row['qty'] is not None:
                    if dry_run and not item.pk:
                        stats['stock_updated'] += 1
                    else:
                        stock, _ = Stock.objects.get_or_create(
                            item=item,
                            warehouse=warehouse,
                            defaults={'quantity': row['qty']},
                        )
                        if stock.quantity != row['qty']:
                            stock.quantity = row['qty']
                            if not dry_run:
                                stock.save(update_fields=['quantity', 'updated_at'])
                            stats['stock_updated'] += 1

            if dry_run:
                transaction.set_rollback(True)

        run()

        prefix = '[DRY RUN] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{prefix}Stock details update — {stats["rows"]} sheet rows, '
            f'{stats["matched"]} matched, {stats["created"]} created, '
            f'{stats["updated"]} items updated, {stats["stock_updated"]} stock qty set, '
            f'{stats["ambiguous"]} ambiguous, {stats["skipped"]} skipped. '
            f'Warehouse: {warehouse.name}.'
        ))
        if created_names[:20]:
            self.stdout.write('Created (sample):')
            for name in created_names[:20]:
                self.stdout.write(f'  + {name}')
            if len(created_names) > 20:
                self.stdout.write(f'  … {len(created_names) - 20} more')
        if unmatched[:15]:
            self.stdout.write('Unmatched/ambiguous (sample):')
            for name in unmatched[:15]:
                self.stdout.write(f'  - {name}')
            if len(unmatched) > 15:
                self.stdout.write(f'  … {len(unmatched) - 15} more')
