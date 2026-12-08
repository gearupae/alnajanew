r"""
Create item base groups, sub-groups, and items from
Manifold_Master_Updated_Consumables.xlsx.

Each Excel base group becomes an ItemBaseGroup. Each (base, sub-group) pair
becomes an ItemGroup. Item Description (+ size / thickness) is matched to an
existing catalog item or created, then attached to the sub-group with Quantity
as default_quantity.

Usage:
    python manage.py import_manifold_item_groups --dry-run
    python manage.py import_manifold_item_groups --file ../Manifold_Master_Updated_Consumables.xlsx
"""
from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import openpyxl
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.finance.models import TaxCode
from apps.inventory.management.commands.update_stock_details_xlsx import (
    _normalize_unit,
    _parse_decimal,
    desc_tokens,
    display_name,
    normalize_name,
    size_signature,
)
from apps.inventory.models import Item, ItemBaseGroup, ItemGroup, ItemGroupMembership

SIZE_RE = re.compile(r'[–-]\s*([^–-]+)$')
WAY_RE = re.compile(r'\b([24]-Way)\b', re.I)
GENERIC_EXTRA_TOKENS = frozenset({'pipe'})
TOKEN_ALIASES = {
    'valves': 'valve',
    'pipes': 'pipe',
    'adaptor': 'adapter',
    'adapters': 'adapter',
    'conduits': 'conduit',
    'duplicate': '',
}


def _cell(value) -> str:
    if value is None:
        return ''
    return str(value).strip()


def _short_package_label(base_name: str) -> str:
    way = ''
    match = WAY_RE.search(base_name or '')
    if match:
        way = match.group(1)
    size = ''
    match = SIZE_RE.search(base_name or '')
    if match:
        size = match.group(1).strip()
    return ' '.join(p for p in (way, size) if p)


def _unique_sub_name(sub_name: str, base_name: str, used_on_multiple_bases: bool) -> str:
    name = (sub_name or '').strip()[:200]
    if not used_on_multiple_bases:
        return name
    label = _short_package_label(base_name)
    if not label:
        return name
    candidate = f'{name} ({label})'
    return candidate[:200]


def _item_display_name(desc: str, size: str, thick: str) -> str:
    name = display_name(desc, size)
    thick = _cell(thick)
    if thick and thick.lower() not in name.lower():
        name = f'{name} {thick}'.strip()
    return name[:200]


def _is_service_name(name: str) -> bool:
    n = normalize_name(name)
    return n.startswith('supply and') or n.startswith('supply &')


def _tokens(value: str) -> set[str]:
    tokens = set()
    for word in desc_tokens(value):
        alias = TOKEN_ALIASES.get(word, word)
        if alias:
            tokens.add(alias)
    return tokens


def _schedule_signature(value: str) -> tuple[str, ...]:
    text = normalize_name(value)
    return tuple(re.findall(r'\bsch(?:edule)?\s*(\d+)', text))


def _way_signature(value: str) -> str:
    text = normalize_name(value)
    match = re.search(r'\b(\d+)\s*way\b', text)
    return match.group(1) if match else ''


def _spec_signature(value: str) -> tuple[str, ...]:
    """Inch/mm plus cm, kg, and bar so 90 cm ≠ 100 cm and 30–60 kg ≠ 150 kg."""
    text = normalize_name(value)
    parts = list(size_signature(value))
    unit_pat = r'(kg(?:\s*/\s*h(?:r)?)?|cm|mbar|bar)'
    text = re.sub(
        rf'(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s*{unit_pat}\b',
        r'\1 \3 \2 \3',
        text,
    )
    for match in re.finditer(r'(\d+(?:\.\d+)?(?:\s*x\s*\d+(?:\.\d+)?)+)\s*mm\b', text):
        for number in re.findall(r'\d+(?:\.\d+)?', match.group(1)):
            parts.append(f'{number}mm')
    for match in re.finditer(rf'(\d+(?:\.\d+)?)\s*{unit_pat}\b', text):
        number, unit = match.group(1), re.sub(r'\s+', '', match.group(2))
        if unit.startswith('kg'):
            unit = 'kg'
        parts.append(f'{number}{unit}')
    return tuple(parts)


def _read_workbook(path: Path):
    """Return (base_groups, sub_groups, item_lines).

    base_groups: [(code, name), ...] in first-seen order
    sub_groups: [(base_code, sub_code, sub_name, sort_order), ...]
    item_lines: list of dicts with bcode, scode, sname, desc, size, thick, unit, qty
    """
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    sheet_name = 'Master Sheet' if 'Master Sheet' in wb.sheetnames else wb.sheetnames[0]
    ws = wb[sheet_name]
    rows = ws.iter_rows(values_only=True)
    header = next(rows, None)
    if not header:
        wb.close()
        raise CommandError(f'{path} has no header row.')

    header_map = {_cell(h).lower(): i for i, h in enumerate(header) if h}
    try:
        i_bcode = header_map['base group code']
        i_bname = header_map['base group']
        i_scode = header_map['sub group code']
        i_sname = header_map['sub group']
    except KeyError as exc:
        wb.close()
        raise CommandError(f'Missing column {exc} in {sheet_name}.') from exc

    i_desc = header_map.get('item description')
    i_size = header_map.get('size / specification') or header_map.get('size')
    i_thick = header_map.get('thickness')
    i_unit = header_map.get('unit')
    i_qty = header_map.get('quantity')

    bases = []
    bases_seen = set()
    subs = []
    subs_seen = set()
    lines = []
    for row in rows:
        if not row:
            continue
        bcode = _cell(row[i_bcode] if i_bcode < len(row) else None)
        bname = _cell(row[i_bname] if i_bname < len(row) else None)
        scode = _cell(row[i_scode] if i_scode < len(row) else None)
        sname = _cell(row[i_sname] if i_sname < len(row) else None)
        if not bname or not sname:
            continue
        if bcode not in bases_seen:
            bases.append((bcode, bname[:200]))
            bases_seen.add(bcode)
        key = (bcode, scode, sname)
        if key not in subs_seen:
            subs_seen.add(key)
            try:
                sort_order = max(int(scode) - 1, 0)
            except (TypeError, ValueError):
                sort_order = len(subs)
            subs.append((bcode, scode, sname, sort_order))

        desc = _cell(row[i_desc] if i_desc is not None and i_desc < len(row) else None)
        if not desc:
            continue
        size = _cell(row[i_size] if i_size is not None and i_size < len(row) else None)
        thick = _cell(row[i_thick] if i_thick is not None and i_thick < len(row) else None)
        unit_raw = row[i_unit] if i_unit is not None and i_unit < len(row) else None
        qty_raw = row[i_qty] if i_qty is not None and i_qty < len(row) else None
        qty = _parse_decimal(qty_raw)
        if qty is None:
            qty = Decimal('1.00')
        lines.append({
            'bcode': bcode,
            'scode': scode,
            'sname': sname,
            'desc': desc,
            'size': size,
            'thick': thick,
            'unit': _normalize_unit(unit_raw),
            'qty': qty,
            'name': _item_display_name(desc, size, thick),
        })
    wb.close()
    return bases, subs, lines


def _pick_unique(candidates: list[Item]) -> Item | None:
    products = [item for item in candidates if item.item_type != 'service']
    pool = products or candidates
    if len({item.pk for item in pool}) == 1:
        return pool[0]
    return None


def _find_item(row: dict, catalog: list) -> tuple[Item | None, str]:
    target = normalize_name(row['name'])
    t_tokens = _tokens(row['name'])
    t_size = _spec_signature(row['size'] or row['thick'] or row['name'])
    t_sch = _schedule_signature(row['name'])
    t_way = _way_signature(row['name'])
    excel_is_service = _is_service_name(row['name'])

    exact = [item for item, key, *_rest in catalog if key == target]
    picked = _pick_unique(exact)
    if picked:
        return picked, 'exact'
    if exact and not picked:
        cleaned = [item for item in exact if 'duplicate' not in item.name.lower()]
        picked = _pick_unique(cleaned)
        if picked:
            return picked, 'exact'

    scored = []
    for item, key, i_tokens, i_size, i_sch, i_way in catalog:
        if not excel_is_service and (_is_service_name(item.name) or item.item_type == 'service'):
            continue
        if t_size:
            if not i_size or t_size != i_size:
                continue
        if t_sch:
            if not i_sch or t_sch != i_sch:
                continue
        if t_way and i_way != t_way:
            continue
        if not t_tokens or not i_tokens:
            continue
        excel_extra = t_tokens - i_tokens
        if excel_extra:
            continue
        overlap = len(t_tokens & i_tokens) / len(t_tokens)
        reverse = len(t_tokens & i_tokens) / len(i_tokens)
        if overlap < 0.75 or reverse < 0.45:
            continue
        extra = i_tokens - t_tokens
        size_bonus = 1 if (t_size and i_size == t_size) else 0
        scored.append((size_bonus, overlap, reverse, extra, item, i_tokens))
    if not scored:
        return None, 'none'
    scored.sort(key=lambda x: (-x[0], -x[1], -x[2], len(x[3])))

    empty_extra = [s[4] for s in scored if not s[3]]
    picked = _pick_unique(empty_extra)
    if picked:
        return picked, 'token'

    generic_extra = [s[4] for s in scored if s[3] <= GENERIC_EXTRA_TOKENS]
    picked = _pick_unique(generic_extra)
    if picked:
        return picked, 'token'

    # Same spec listed twice in the catalog (e.g. "... # Duplicate").
    same_spec = [s[4] for s in scored if s[1] >= 0.99 and s[3] <= {'duplicate'}]
    cleaned = [item for item in same_spec if 'duplicate' not in item.name.lower()]
    picked = _pick_unique(cleaned) or _pick_unique(same_spec)
    if picked:
        return picked, 'token'

    # Several branded variants of a generic Excel name — create a BOM item instead.
    return None, 'ambiguous'


class Command(BaseCommand):
    help = 'Create item base groups, sub-groups, and items from the manifold consumables Excel.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--file',
            default='',
            help='Path to Manifold_Master_Updated_Consumables.xlsx',
        )
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument(
            '--skip-items',
            action='store_true',
            help='Create groups only; do not match/create items or memberships.',
        )
        parser.add_argument(
            '--reset-memberships',
            action='store_true',
            help='Remove existing items from these sub-groups before linking Excel rows.',
        )

    def handle(self, *args, **options):
        path = Path(options['file']).expanduser() if options['file'] else Path()
        if not options['file']:
            candidates = [
                Path.cwd() / 'Manifold_Master_Updated_Consumables.xlsx',
                Path.cwd().parent / 'Manifold_Master_Updated_Consumables.xlsx',
                Path('/home/gearup/Work/alnajah/Manifold_Master_Updated_Consumables.xlsx'),
            ]
            path = next((p for p in candidates if p.is_file()), candidates[0])
        if not path.is_file():
            raise CommandError(f'File not found: {path}')

        bases, subs, lines = _read_workbook(path)
        if not bases:
            raise CommandError('No base groups found in the spreadsheet.')

        name_bases = defaultdict(set)
        for bcode, _scode, sname, _sort in subs:
            name_bases[sname].add(bcode)
        multi = {name for name, codes in name_bases.items() if len(codes) > 1}

        base_by_code = {code: name for code, name in bases}
        dry = options['dry_run']
        skip_items = options['skip_items']
        created_bases = 0
        created_subs = updated_subs = 0

        self.stdout.write(f'Reading {path}')
        self.stdout.write(
            f'Base groups: {len(bases)}  Sub-groups: {len(subs)}  Item lines: {len(lines)}'
        )
        if dry:
            self.stdout.write(self.style.WARNING('Dry run — no changes saved.'))

        tax_code = TaxCode.objects.filter(code='VAT5', is_active=True).first()
        if not tax_code:
            tax_code = TaxCode.objects.filter(rate=Decimal('5.00'), is_active=True).first()
        if not tax_code and not dry and not skip_items:
            raise CommandError('VAT 5% tax code (VAT5) not found. Run seed_tax_codes first.')

        catalog = []
        for item in Item.objects.filter(is_active=True):
            catalog.append((
                item,
                normalize_name(item.name),
                _tokens(item.name),
                _spec_signature(item.name),
                _schedule_signature(item.name),
                _way_signature(item.name),
            ))

        stats = {
            'matched_exact': 0,
            'matched_token': 0,
            'created': 0,
            'reused_created': 0,
            'memberships_created': 0,
            'memberships_updated': 0,
            'ambiguous': 0,
        }
        created_names = []
        unmatched_samples = []
        ambiguous_samples = []
        item_cache: dict[str, Item] = {}

        with transaction.atomic():
            base_objs = {}
            for code, name in bases:
                obj = ItemBaseGroup.objects.filter(name__iexact=name).first()
                if obj:
                    if obj.name != name:
                        obj.name = name
                        if not dry:
                            obj.save(update_fields=['name'])
                else:
                    if not dry:
                        obj = ItemBaseGroup.objects.create(name=name)
                    else:
                        obj = ItemBaseGroup(name=name)
                    created_bases += 1
                base_objs[code] = obj
                self.stdout.write(f'  BASE {code}: {name}')

            group_objs = {}
            for bcode, scode, sname, sort_order in subs:
                base_obj = base_objs[bcode]
                unique_name = _unique_sub_name(
                    sname, base_by_code[bcode], sname in multi
                )
                obj = ItemGroup.objects.filter(name__iexact=unique_name).first()
                if obj:
                    changed = False
                    if obj.base_group_id != getattr(base_obj, 'pk', None) and not dry:
                        obj.base_group = base_obj
                        changed = True
                    if obj.base_group_sort_order != sort_order:
                        obj.base_group_sort_order = sort_order
                        changed = True
                    if changed and not dry:
                        obj.save(update_fields=['base_group', 'base_group_sort_order'])
                    if changed:
                        updated_subs += 1
                else:
                    if not dry:
                        obj = ItemGroup.objects.create(
                            name=unique_name,
                            base_group=base_obj,
                            base_group_sort_order=sort_order,
                        )
                    else:
                        obj = ItemGroup(
                            name=unique_name,
                            base_group=base_obj,
                            base_group_sort_order=sort_order,
                        )
                    created_subs += 1
                group_objs[(bcode, scode, sname)] = obj
                self.stdout.write(f'    {bcode}-{scode}  {unique_name}')

            if options['reset_memberships'] and not skip_items:
                group_ids = [g.pk for g in group_objs.values() if getattr(g, 'pk', None)]
                deleted, _ = ItemGroupMembership.objects.filter(group_id__in=group_ids).delete()
                self.stdout.write(f'Reset memberships: removed {deleted}.')

            if not skip_items:
                sort_by_group: dict[int | str, int] = defaultdict(int)
                for line in lines:
                    group = group_objs.get((line['bcode'], line['scode'], line['sname']))
                    if group is None or (not dry and not group.pk):
                        continue
                    cache_key = normalize_name(line['name'])
                    item = item_cache.get(cache_key)
                    kind = 'cache'
                    if item is None:
                        item, kind = _find_item(line, catalog)
                        if kind == 'ambiguous':
                            stats['ambiguous'] += 1
                            if len(ambiguous_samples) < 20:
                                ambiguous_samples.append(line['name'])
                            item = None
                        if item is None:
                            existing = Item.objects.filter(
                                name__iexact=line['name'], is_active=True
                            ).first()
                            if existing:
                                item = existing
                                kind = 'exact'
                            else:
                                item = Item(
                                    name=line['name'],
                                    description=line['desc'],
                                    item_type='product',
                                    status='active',
                                    unit=line['unit'] or 'pcs',
                                    tax_code=tax_code,
                                )
                                if not dry:
                                    item.save()
                                catalog.append((
                                    item,
                                    normalize_name(item.name),
                                    _tokens(item.name),
                                    _spec_signature(item.name),
                                    _schedule_signature(item.name),
                                    _way_signature(item.name),
                                ))
                                stats['created'] += 1
                                created_names.append(line['name'])
                                kind = 'created'
                        if kind == 'exact':
                            stats['matched_exact'] += 1
                        elif kind == 'token':
                            stats['matched_token'] += 1
                        item_cache[cache_key] = item
                    else:
                        stats['reused_created'] += 1

                    if dry and not getattr(item, 'pk', None):
                        group_key = group.name
                    else:
                        group_key = group.pk or group.name
                    sort_by_group[group_key] += 1
                    sort_order = sort_by_group[group_key]
                    if dry and not getattr(item, 'pk', None):
                        stats['memberships_created'] += 1
                        continue
                    membership, mem_created = ItemGroupMembership.objects.get_or_create(
                        group=group,
                        item=item,
                        defaults={
                            'default_quantity': line['qty'],
                            'sort_order': sort_order,
                        },
                    )
                    if mem_created:
                        stats['memberships_created'] += 1
                    else:
                        changed = False
                        if membership.default_quantity != line['qty']:
                            membership.default_quantity = line['qty']
                            changed = True
                        if membership.sort_order != sort_order:
                            membership.sort_order = sort_order
                            changed = True
                        if changed:
                            membership.save(update_fields=['default_quantity', 'sort_order'])
                            stats['memberships_updated'] += 1

            if dry:
                transaction.set_rollback(True)

        self.stdout.write(
            self.style.SUCCESS(
                f'Base groups created {created_bases}, already present {len(bases) - created_bases}. '
                f'Sub-groups created {created_subs}, updated {updated_subs}.'
            )
        )
        if skip_items:
            return
        unique_skus = len({normalize_name(line['name']) for line in lines})
        self.stdout.write(
            self.style.SUCCESS(
                f'Item lines {len(lines)} ({unique_skus} unique names). '
                f'Matched exact {stats["matched_exact"]}, token {stats["matched_token"]}, '
                f'created {stats["created"]}, reused across groups {stats["reused_created"]}. '
                f'Memberships created {stats["memberships_created"]}, '
                f'updated {stats["memberships_updated"]}, ambiguous {stats["ambiguous"]}.'
            )
        )
        if created_names:
            self.stdout.write('Created items (unique names):')
            for name in created_names[:40]:
                self.stdout.write(f'  + {name}')
            extra = len(created_names) - 40
            if extra > 0:
                self.stdout.write(f'  ... and {extra} more')
        if ambiguous_samples:
            self.stdout.write(self.style.WARNING('Ambiguous (created as new items):'))
            for name in ambiguous_samples:
                self.stdout.write(f'  ? {name}')
        if unmatched_samples:
            self.stdout.write('Unmatched samples:')
            for name in unmatched_samples:
                self.stdout.write(f'  - {name}')
