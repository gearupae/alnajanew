"""Restructure inventory items into Product -> brand/size variants from the
grouped stock workbook (Stock_Items_Grouped.xlsx).

    manage.py restructure_inventory --xlsx FILE [--review OUT.xlsx] [--apply]

Without --apply everything runs inside a transaction that is rolled back, so
the review workbook shows exactly what would happen. With --apply the same
work is committed, but only if total stock quantity is unchanged.
"""
import re
from collections import Counter, OrderedDict, defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Sum

from apps.inventory.item_merge import merge_items
from apps.inventory.models import Item, Product, Stock

# Duplicate pairs the user confirmed by hand: source -> target.
CONFIRMED_MERGES = {'ITEM-2026-0379': 'ITEM-2026-0067'}  # Pigtail 90 cm -> Pigtail Hose 90 cm
# Sizes corrected by the user where the workbook is wrong.
SIZE_OVERRIDES = {'ITEM-2026-0379': '90 cm'}


class _Rollback(Exception):
    pass


def _clean(v):
    return re.sub(r'\s+', ' ', str(v)).strip() if v is not None else ''


def _norm(s):
    s = (s or '').lower().replace('″', '"').replace('”', '"').replace('–', '-')
    return re.sub(r'[^a-z0-9/.x]', '', s.replace('"', ''))


def parse_workbook(path):
    import openpyxl
    ws = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    groups, cur = [], None
    for idx, row in enumerate(ws.iter_rows(min_row=1, values_only=True), start=1):
        d, s, b, c, u = (list(row) + [None] * 5)[:5]
        if all(v is None for v in (d, s, b, c, u)):
            continue
        if _clean(d).upper() == 'DESCRIPTION' or idx == 1:
            continue
        if d and s is None and b is None and c is None and u is None:
            cur = {'header': _clean(d), 'row': idx, 'rows': []}
            groups.append(cur)
            continue
        if cur is None:
            continue
        cur['rows'].append({
            'row': idx, 'desc': _clean(d), 'spec': _clean(s), 'brand': _clean(b),
            'code': _clean(c), 'unit': _clean(u),
        })
    return groups


def _words(s):
    return [w for w in re.split(r'\s+', s or '') if w]


def product_and_size(group, row):
    """(product name, size) for one Excel row."""
    rows = group['rows']
    if len(rows) == 1:
        return row['desc'] or group['header'].title(), row['spec']
    header_words = [w.casefold() for w in _words(group['header'])]
    # Product name: header words, cased as they appear in the descriptions.
    casing = {}
    for r in rows:
        for w in _words(r['desc']):
            casing.setdefault(w.casefold(), w)
    name = ' '.join(casing.get(w, w.title()) for w in header_words)
    # Size: description words not in the header (punctuation-only dropped) + spec.
    spec_tokens = {_norm(t) for t in _words(row['spec'])}

    def _keep(w):
        bare = re.sub(r'[^0-9A-Za-z/."″]', '', w)
        if not re.search(r'[0-9A-Za-z]', bare):
            return False  # punctuation only (e.g. "–")
        if bare.casefold().strip('."') in header_words:
            return False  # e.g. "(GROOVED)" when the header says GROOVED
        return _norm(bare) not in spec_tokens  # already in the spec (e.g. 1" + 1")
    extra = [re.sub(r'^[(\[]+|[)\]]+$', '', w) for w in _words(row['desc']) if _keep(w)]
    parts = [p for p in (' '.join(extra), row['spec']) if p]
    return name, ' – '.join(parts)


class Command(BaseCommand):
    help = 'Group inventory items into products with brand/size variants (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--xlsx', required=True)
        parser.add_argument('--review', default='inventory_restructure_review.xlsx')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **opts):
        groups = parse_workbook(opts['xlsx'])
        if not groups:
            raise CommandError('No groups found in workbook.')
        report = {'products': OrderedDict(), 'variants': [], 'merges': [], 'skipped': [], 'unmatched': []}
        try:
            with transaction.atomic():
                before = self._totals()
                self._run(groups, report)
                after = self._totals()
                report['totals'] = (before, after)
                if before['qty'] != after['qty']:
                    raise CommandError(f"Total qty changed {before['qty']} -> {after['qty']}; aborting.")
                if not opts['apply']:
                    raise _Rollback()
        except _Rollback:
            pass
        self._write_review(report, opts['review'], applied=opts['apply'])
        b, a = report['totals']
        self.stdout.write(
            f"{'APPLIED' if opts['apply'] else 'DRY RUN (rolled back)'}: "
            f"{len(report['products'])} products, {len(report['variants'])} variants, "
            f"{len(report['merges'])} merges, {len(report['skipped'])} skipped rows, "
            f"{len(report['unmatched'])} unmatched stock items | qty {b['qty']} -> {a['qty']} | "
            f"value {b['value']} -> {a['value']} | active items {b['items']} -> {a['items']}"
        )
        self.stdout.write(f"Review: {opts['review']}")

    # ------------------------------------------------------------------
    def _totals(self):
        qty = Stock.objects.filter(item__is_active=True).aggregate(q=Sum('quantity'))['q'] or Decimal('0')
        value = Decimal('0')
        for item_id, price, q in Stock.objects.filter(item__is_active=True).values_list(
                'item_id', 'item__purchase_price', 'quantity'):
            value += (q or 0) * (price or 0)
        return {'qty': qty, 'value': value.quantize(Decimal('0.01')),
                'items': Item.objects.filter(is_active=True).count()}

    def _history(self, item):
        n = 0
        for rel in Item._meta.related_objects:
            if rel.many_to_many or rel.related_model._meta.label in (
                    'inventory.Stock', 'inventory.ItemMergeLog', 'inventory.ItemGroupMembership'):
                continue
            n += rel.related_model._base_manager.filter(**{rel.field.name: item}).count()
        return n

    def _qty(self, item):
        return Stock.objects.filter(item=item).aggregate(q=Sum('quantity'))['q'] or Decimal('0')

    def _run(self, groups, report):
        items = {i.item_code: i for i in Item.objects.select_for_update()}
        seen = set()
        planned = []  # (group, row, item, product_name, size, brand)
        for g in groups:
            for r in g['rows']:
                code = r['code']
                if code in ('', '(new)') or code not in items:
                    report['skipped'].append((g['header'], r, 'new size — not created' if code == '(new)'
                                              else 'no item code' if not code else 'code not found'))
                    continue
                if code in seen:
                    report['skipped'].append((g['header'], r, 'listed twice'))
                    continue
                seen.add(code)
                item = items[code]
                if not item.is_active:
                    report['skipped'].append((g['header'], r, 'item inactive'))
                    continue
                pname, size = product_and_size(g, r)
                size = SIZE_OVERRIDES.get(code, size)
                brand = r['brand'] or item.brand
                planned.append((g, r, item, pname, size, brand))

        # Products (case-insensitive name).
        prod_by_key = {}
        cats = defaultdict(Counter)
        for g, r, item, pname, size, brand in planned:
            if item.category_id:
                cats[pname.casefold()][item.category_id] += 1
        for g, r, item, pname, size, brand in planned:
            key = pname.casefold()
            if key not in prod_by_key:
                product = Product.objects.filter(name__iexact=pname).first()
                if not product:
                    cat_id = cats[key].most_common(1)[0][0] if cats[key] else None
                    product = Product.objects.create(name=pname, category_id=cat_id, unit=item.unit)
                prod_by_key[key] = product
                report['products'][product.name] = {'variants': 0, 'qty': Decimal('0')}

        # Variants + duplicate detection.
        by_variant = defaultdict(list)
        for g, r, item, pname, size, brand in planned:
            product = prod_by_key[pname.casefold()]
            old = (item.name, item.brand, item.size)
            new_name = f'{product.name} {size}'.strip() if size else product.name
            item.product = product
            item.size = size[:120]
            item.brand = brand[:120]
            item.name = new_name[:200]
            item.save(update_fields=['product', 'size', 'brand', 'name'])
            by_variant[(product.pk, _norm(size), _norm(brand))].append(item)
            report['variants'].append({
                'code': item.item_code, 'product': product.name, 'old_name': old[0], 'new_name': item.name,
                'old_brand': old[1], 'brand': item.brand, 'size': item.size, 'unit': item.unit,
                'qty': self._qty(item), 'purchase': item.purchase_price, 'selling': item.selling_price,
                'min': item.minimum_selling_price, 'max': item.maximum_selling_price,
                'history': self._history(item), 'excel_row': r['row'],
            })

        # Merges: same product + brand + size, plus confirmed pairs.
        pairs = []
        for key, lst in by_variant.items():
            if len(lst) > 1:
                lst = sorted(lst, key=lambda i: (-self._history(i), not i.item_code.startswith('ITEM-'), i.pk))
                pairs += [(src, lst[0], 'same product, brand and size') for src in lst[1:]]
        for s, t in CONFIRMED_MERGES.items():
            if s in items and t in items and items[s].is_active and all(p[0].item_code != s for p in pairs):
                pairs.append((items[s], items[t], 'confirmed by user'))
        for src, tgt, why in pairs:
            src.refresh_from_db()
            tgt.refresh_from_db()
            if not src.is_active:
                continue
            sq, tq = self._qty(src), self._qty(tgt)
            log = merge_items(src, tgt, note=f'Inventory restructure: {why}')
            if tgt.product_id is None and src.product_id:
                tgt.product_id, tgt.size = src.product_id, src.size
                tgt.save(update_fields=['product', 'size'])
            report['merges'].append({
                'source': src.item_code, 'source_name': src.name, 'target': tgt.item_code,
                'target_name': tgt.name, 'source_qty': sq, 'target_qty': tq, 'combined': sq + tq,
                'refs': log.references_moved, 'why': why,
            })

        # Product totals.
        for name, info in report['products'].items():
            p = Product.objects.get(name=name)
            info['variants'] = p.variants.filter(is_active=True).count()
            info['qty'] = p.total_qty

        # Active stock items not covered by the workbook.
        for item in Item.objects.filter(is_active=True, item_type='product', product__isnull=True):
            report['unmatched'].append({'code': item.item_code, 'name': item.name,
                                        'qty': self._qty(item), 'history': self._history(item)})

    # ------------------------------------------------------------------
    def _write_review(self, report, path, applied):
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill

        wb = Workbook()
        bold = Font(bold=True, color='FFFFFF')
        fill = PatternFill('solid', start_color='366092')

        def sheet(title, headers, rows, widths):
            ws = wb.create_sheet(title)
            ws.append(headers)
            for c in ws[1]:
                c.font, c.fill = bold, fill
            for r in rows:
                ws.append([float(v) if isinstance(v, Decimal) else v for v in r])
            for i, w in enumerate(widths):
                ws.column_dimensions[chr(65 + i)].width = w
            ws.freeze_panes = 'A2'

        ws = wb.active
        ws.title = 'Summary'
        b, a = report['totals']
        for row in [
            ['Inventory restructure', 'APPLIED' if applied else 'DRY RUN — nothing saved'],
            [],
            ['', 'Before', 'After'],
            ['Total stock qty (active)', float(b['qty']), float(a['qty'])],
            ['Stock value at cost', float(b['value']), float(a['value'])],
            ['Active items', b['items'], a['items']],
            [],
            ['Products', len(report['products'])],
            ['Variants', len(report['variants'])],
            ['Merges (duplicates combined, qty added)', len(report['merges'])],
            ['Excel rows skipped', len(report['skipped'])],
            ['Stock items not in Excel (left as is)', len(report['unmatched'])],
        ]:
            ws.append(row)
        ws.column_dimensions['A'].width = 42
        ws.column_dimensions['B'].width = 22
        ws.column_dimensions['C'].width = 16

        sheet('Products', ['Product', 'Variants', 'Total Qty'],
              [[n, i['variants'], i['qty']] for n, i in report['products'].items()], [40, 10, 12])
        sheet('Variants',
              ['Item Code', 'Product', 'Size', 'Brand', 'Old Brand', 'New Item Name', 'Old Item Name',
               'Unit', 'Qty', 'Purchase', 'Selling', 'Min Selling', 'Max Selling', 'History rows', 'Excel row'],
              [[v['code'], v['product'], v['size'], v['brand'], v['old_brand'], v['new_name'], v['old_name'],
                v['unit'], v['qty'], v['purchase'], v['selling'], v['min'], v['max'], v['history'], v['excel_row']]
               for v in report['variants']],
              [15, 30, 22, 22, 18, 40, 40, 7, 9, 10, 10, 10, 10, 9, 8])
        sheet('Merges',
              ['Merge item', 'Its name', 'Into item', 'Into name', 'Qty moved', 'Qty already', 'Combined qty',
               'Records re-pointed', 'Reason'],
              [[m['source'], m['source_name'], m['target'], m['target_name'], m['source_qty'], m['target_qty'],
                m['combined'], ', '.join(f'{k}: {v}' for k, v in m['refs'].items()), m['why']]
               for m in report['merges']],
              [15, 36, 15, 36, 10, 10, 12, 50, 26])
        sheet('Skipped Excel rows', ['Group', 'Excel row', 'Description', 'Spec', 'Brand', 'Code', 'Reason'],
              [[g, r['row'], r['desc'], r['spec'], r['brand'], r['code'], why] for g, r, why in report['skipped']],
              [26, 9, 34, 18, 20, 15, 26])
        sheet('Not in Excel', ['Item Code', 'Name', 'Qty', 'History rows'],
              [[u['code'], u['name'], u['qty'], u['history']] for u in report['unmatched']], [15, 50, 10, 12])
        wb.save(path)
