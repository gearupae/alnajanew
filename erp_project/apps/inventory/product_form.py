"""Product form: shared details once, then one card per brand, each with
size rows carrying their own prices and stock. Saves a Product and one
Item (variant) per size row; new rows can take an opening qty, booked as a
stock adjustment exactly like the Stock Adjustment screen."""
from __future__ import annotations

import re
from collections import OrderedDict
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.core.utils import PermissionChecker

from .models import Category, Item, Product, Stock, StockMovement, StorageLocation, Warehouse

ROW_FIELDS = (
    'id', 'size', 'purchase_price', 'selling_price', 'min_price', 'min_type',
    'max_price', 'max_type', 'minimum_stock', 'opening_qty', 'opening_wh', 'barcode', 'remove',
)
_ROW_RE = re.compile(r'^b-(\d+)-v-(\d+)-(\w+)$')
_CARD_RE = re.compile(r'^b-(\d+)-(brand|storage_master|storage_location)$')
ZERO = Decimal('0')


def _dec(raw, label, errors, allow_blank=True):
    raw = (raw or '').strip().replace(',', '')
    if not raw:
        return None if allow_blank else ZERO
    try:
        value = Decimal(raw)
    except InvalidOperation:
        errors.append(f'{label}: "{raw}" is not a number.')
        return None
    if value < 0:
        errors.append(f'{label}: cannot be negative.')
        return None
    return value.quantize(Decimal('0.01'))


def _cards_from_db(product):
    """Brand cards for an existing product (active variants only)."""
    variants = list(
        product.variants.filter(is_active=True)
        .select_related('storage_location_master')
        .order_by('brand', 'size', 'item_code')
    )
    stock = {}
    for st in Stock.objects.filter(item__in=variants).select_related('warehouse'):
        if st.quantity:
            stock.setdefault(st.item_id, []).append((st.warehouse.name, st.quantity))
    cards = OrderedDict()
    for v in variants:
        key = (v.brand or '').strip().casefold()
        card = cards.setdefault(key, {
            'brand': v.brand or '',
            'storage_master': v.storage_location_master_id or '',
            'storage_location': v.storage_location or '',
            'rows': [],
        })
        wh = stock.get(v.pk, [])
        card['rows'].append({
            'id': v.pk, 'item_code': v.item_code, 'size': v.size,
            'purchase_price': v.purchase_price, 'selling_price': v.selling_price,
            'min_price': v.minimum_selling_price, 'min_type': v.minimum_selling_price_type,
            'max_price': v.maximum_selling_price, 'max_type': v.maximum_selling_price_type,
            'minimum_stock': v.minimum_stock, 'barcode': v.barcode or '',
            'status': v.status, 'current_qty': sum((q for _, q in wh), ZERO), 'stock_by_wh': wh,
        })
    return list(cards.values())


def _cards_from_post(post):
    cards = {}
    for key, value in post.items():
        m = _CARD_RE.match(key)
        if m:
            cards.setdefault(int(m.group(1)), {'rows': {}})[m.group(2)] = value.strip()
            continue
        m = _ROW_RE.match(key)
        if m and m.group(3) in ROW_FIELDS:
            card = cards.setdefault(int(m.group(1)), {'rows': {}})
            card['rows'].setdefault(int(m.group(2)), {})[m.group(3)] = value.strip()
    out = []
    for bi in sorted(cards):
        c = cards[bi]
        out.append({
            'brand': c.get('brand', ''),
            'storage_master': c.get('storage_master', ''),
            'storage_location': c.get('storage_location', ''),
            'rows': [c['rows'][vi] for vi in sorted(c['rows'])],
        })
    return out


def _row_is_blank(row):
    return not row.get('id') and not any(
        (row.get(f) or '').strip() for f in ('size', 'purchase_price', 'selling_price', 'min_price',
                                            'max_price', 'opening_qty', 'barcode')
    )


def _apply_opening_stock(item, warehouse, qty, user):
    """Same path as the Stock Adjustment screen: adjustment (+), approval if configured."""
    from apps.settings_app.models import ApprovalConfiguration
    from .inventory_approval_rules import adjustment_approval_enabled, user_is_adjustment_approver

    movement = StockMovement.objects.create(
        item=item, warehouse=warehouse, movement_type='adjustment_plus',
        adjustment_reason='correction', source='manual', quantity=qty,
        unit_cost=item.purchase_price or ZERO, reference=f'Opening stock {item.item_code}',
        notes='Opening stock entered on the product form', movement_date=date.today(), created_by=user,
    )
    if adjustment_approval_enabled() and not user_is_adjustment_approver(user):
        movement.approval_status = 'pending'
        movement.submitted_by = user
        movement.save(update_fields=['approval_status', 'submitted_by'])
        ApprovalConfiguration.notify_approver(movement, 'inventory_adjustment')
        return 'pending'
    movement.execute(user=user)
    return 'applied'


@login_required
def product_form(request, pk=None):
    user = request.user
    perm = 'edit' if pk else 'create'
    if not (user.is_superuser or PermissionChecker.has_permission(user, 'inventory', perm)):
        return HttpResponseForbidden('Permission denied.')
    product = get_object_or_404(Product, pk=pk) if pk else None
    first = product.variants.filter(is_active=True).order_by('pk').first() if product else None

    from apps.finance.models import TaxCode

    shared = {
        'name': product.name if product else '',
        'category': (product.category_id or (first.category_id if first else '')) if product else '',
        'unit': (product.unit or (first.unit if first else '')) if product else 'pcs',
        'tax_code': (first.tax_code_id if first else '') if product else '',
        'description': product.description if product else '',
    }
    cards = _cards_from_db(product) if product else [
        {'brand': '', 'storage_master': '', 'storage_location': '', 'rows': [{}]}]
    errors = []

    if request.method == 'POST':
        post = request.POST
        shared = {k: (post.get(k) or '').strip() for k in shared}
        cards = _cards_from_post(post)
        result = _save(request, product, shared, cards, errors)
        if result is not None:
            return redirect('inventory:product_detail', pk=result.pk)
        # Re-render with the posted values; keep current stock info for existing rows.
        if product:
            info = {r['id']: r for c in _cards_from_db(product) for r in c['rows']}
            for c in cards:
                for r in c['rows']:
                    if r.get('id') and str(r['id']).isdigit() and int(r['id']) in info:
                        old = info[int(r['id'])]
                        r.update({k: old[k] for k in ('item_code', 'current_qty', 'stock_by_wh', 'status')})

    return render(request, 'inventory/product_form.html', {
        'title': f'Edit product: {product.name}' if product else 'New product',
        'product': product,
        'shared': shared,
        'cards': cards,
        'errors': errors,
        'categories': Category.objects.filter(is_active=True).order_by('name'),
        'tax_codes': TaxCode.objects.filter(is_active=True).order_by('code'),
        'storage_locations': StorageLocation.objects.filter(is_active=True).order_by('name'),
        'warehouses': Warehouse.objects.filter(is_active=True, status='active').order_by('name'),
        'bound_types': Item.SELLING_PRICE_BOUND_TYPE_CHOICES,
    })


def _save(request, product, shared, cards, errors):
    """Validate and save. Returns the Product, or None with errors filled."""
    from apps.finance.models import TaxCode

    name = shared['name']
    if not name:
        errors.append('Product name is required.')
    elif Product.objects.filter(name__iexact=name).exclude(pk=getattr(product, 'pk', None)).exists():
        errors.append(f'A product named "{name}" already exists — open it and add the brand or size there.')
    category = Category.objects.filter(pk=shared['category']).first() if str(shared['category']).isdigit() else None
    tax_code = TaxCode.objects.filter(pk=shared['tax_code']).first() if str(shared['tax_code']).isdigit() else None
    unit = (shared['unit'] or 'pcs')[:20]

    existing = {v.pk: v for v in product.variants.filter(is_active=True)} if product else {}
    warehouses = {str(w.pk): w for w in Warehouse.objects.filter(is_active=True, status='active')}
    locations = {str(s.pk): s for s in StorageLocation.objects.filter(is_active=True)}
    bound_types = {k for k, _ in Item.SELLING_PRICE_BOUND_TYPE_CHOICES}

    plan, seen = [], set()
    for ci, card in enumerate(cards, start=1):
        brand = card['brand'][:100] if card.get('brand') else ''
        rows = [r for r in card['rows'] if not _row_is_blank(r)]
        if not rows:
            continue
        label = f'Brand card {ci}' + (f' ({brand})' if brand else '')
        if not brand:
            errors.append(f'{label}: brand is required.')
        storage = locations.get(str(card.get('storage_master') or ''))
        for ri, row in enumerate(rows, start=1):
            rlabel = f'{label}, size row {ri}' + (f' ({row.get("size")})' if row.get('size') else '')
            item = None
            if row.get('id'):
                item = existing.get(int(row['id'])) if str(row['id']).isdigit() else None
                if item is None:
                    errors.append(f'{rlabel}: this variant no longer belongs to the product.')
                    continue
            removing = row.get('remove') in ('1', 'on')
            if removing:
                if item and Stock.objects.filter(item=item, quantity__gt=0).exists():
                    errors.append(f'{rlabel}: {item.item_code} still has stock — move or adjust it before removing.')
                plan.append(('remove', item, None))
                continue
            size = (row.get('size') or '')[:120]
            key = (brand.casefold(), size.casefold())
            if key in seen:
                errors.append(f'{rlabel}: {brand} {size or "(no size)"} is listed twice.')
            seen.add(key)
            values = {
                'purchase_price': _dec(row.get('purchase_price'), f'{rlabel} purchase price', errors, False),
                'selling_price': _dec(row.get('selling_price'), f'{rlabel} selling price', errors, False),
                'minimum_selling_price': _dec(row.get('min_price'), f'{rlabel} min selling', errors, False),
                'maximum_selling_price': _dec(row.get('max_price'), f'{rlabel} max selling', errors, False),
                'minimum_stock': _dec(row.get('minimum_stock'), f'{rlabel} min stock', errors, False),
                'minimum_selling_price_type': row.get('min_type') if row.get('min_type') in bound_types else 'amount',
                'maximum_selling_price_type': row.get('max_type') if row.get('max_type') in bound_types else 'amount',
            }
            opening = None
            if not item:
                qty = _dec(row.get('opening_qty'), f'{rlabel} opening qty', errors)
                if qty:
                    wh = warehouses.get(row.get('opening_wh') or '')
                    if not wh:
                        errors.append(f'{rlabel}: choose the warehouse for the opening qty.')
                    opening = (wh, qty)
            plan.append(('save', item, {
                'brand': brand, 'size': size, 'barcode': (row.get('barcode') or '')[:100] or None,
                'storage': storage, 'storage_location': (card.get('storage_location') or '')[:200],
                'values': values, 'opening': opening,
            }))
    if not any(op == 'save' for op, _, _ in plan):
        errors.append('Add at least one brand with one size.')
    if errors:
        return None

    try:
        return _write(request, product, name, category, unit, tax_code, shared, plan, errors)
    except _Rollback:
        return None


class _Rollback(Exception):
    pass


def _write(request, product, name, category, unit, tax_code, shared, plan, errors):
    from apps.settings_app.models import ApprovalConfiguration
    from .inventory_approval_rules import item_creation_approval_enabled, user_is_item_approver

    user = request.user
    created, opened, pending_stock = [], 0, 0
    needs_approval = item_creation_approval_enabled() and not user_is_item_approver(user)
    with transaction.atomic():
        if product is None:
            product = Product(created_by=user)
        product.updated_by = user
        product.name = name[:200]
        product.category = category
        product.unit = unit
        product.description = shared['description']
        product.save()
        for op, item, data in plan:
            if op == 'remove':
                if item:
                    item.is_active = False
                    item.status = 'inactive'
                    item.save(update_fields=['is_active', 'status', 'updated_at'])
                continue
            is_new = item is None
            if is_new:
                item = Item(item_type='product', submitted_by=user, submitted_at=timezone.now(), created_by=user)
            item.updated_by = user
            item.product = product
            item_name = f'{product.name} {data["size"]}'.strip()
            taken = Item.objects.filter(name__iexact=item_name, is_active=True)
            if item.pk:
                taken = taken.exclude(pk=item.pk)
            if taken.exists() and data['brand']:
                item_name = f'{item_name} {data["brand"]}'
            item.name = item_name[:200]
            item.size = data['size']
            item.brand = data['brand']
            item.category = category
            item.unit = unit
            item.tax_code = tax_code
            item.barcode = data['barcode'] or ''
            item.storage_location_master = data['storage']
            item.storage_location = data['storage_location']
            for field, value in data['values'].items():
                setattr(item, field, value)
            where = f'{data["brand"]} {data["size"] or "(no size)"}'
            try:
                item.clean()
            except ValidationError as exc:
                for msgs in exc.message_dict.values():
                    errors.extend(f'{where}: {m}' for m in msgs)
            if is_new:
                if needs_approval:
                    item.status = 'pending_approval'
                else:
                    item.status = 'active'
                    item.approved_by = user
                    item.approved_at = timezone.now()
            if errors:
                continue
            item.save()
            if is_new:
                created.append(item)
                if needs_approval:
                    ApprovalConfiguration.notify_approver(item, 'inventory_item')
                if data['opening']:
                    wh, qty = data['opening']
                    try:
                        status = _apply_opening_stock(item, wh, qty, user)
                    except ValidationError as exc:
                        errors.extend(f'{where} opening qty: {m}' for m in exc.messages)
                        continue
                    if status == 'pending':
                        pending_stock += 1
                    else:
                        opened += 1
        if errors:
            raise _Rollback

    msg = f'Product "{product.name}" saved'
    if created:
        msg += f' — {len(created)} new variant(s)'
        if needs_approval:
            msg += ' sent for approval'
    if opened:
        msg += f', opening stock added for {opened}'
    if pending_stock:
        msg += f', {pending_stock} opening stock adjustment(s) awaiting approval'
    messages.success(request, msg + '.')
    return product
