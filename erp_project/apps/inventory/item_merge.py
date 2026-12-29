"""Merge one inventory item into another (duplicate clean-up).

Everything that referenced the source item is re-pointed to the target, the
source's stock is ADDED to the target per warehouse, and the source item is
deactivated (never deleted). Figures on documents are not touched. Each merge
writes an ItemMergeLog row.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Item, ItemGroupMembership, ItemMergeLog, ItemSerialNumber, Stock

PRICE_FIELDS = (
    'purchase_price', 'selling_price', 'minimum_selling_price', 'maximum_selling_price',
)
# Relations handled specially (unique constraints / audit log itself).
_SPECIAL = {Stock, ItemGroupMembership, ItemSerialNumber, ItemMergeLog}


def _append_code(existing, code):
    codes = [c.strip() for c in (existing or '').split(',') if c.strip()]
    if code and code not in codes:
        codes.append(code)
    return ', '.join(codes)


def merge_items(source, target, user=None, note=''):
    """Merge ``source`` into ``target``. Returns the ItemMergeLog."""
    if source.pk == target.pk:
        raise ValidationError('Cannot merge an item into itself.')
    with transaction.atomic():
        source = Item.objects.select_for_update().get(pk=source.pk)
        target = Item.objects.select_for_update().get(pk=target.pk)
        if not source.is_active:
            raise ValidationError(f'{source.item_code} is already inactive/merged.')
        if source.item_type != target.item_type:
            raise ValidationError('Cannot merge a service into a product (or vice versa).')

        # 1. Stock: add source qty into target per warehouse.
        stock_moved = {}
        for st in Stock.objects.select_for_update().filter(item=source):
            if st.quantity:
                tgt, _ = Stock.objects.select_for_update().get_or_create(
                    item=target, warehouse=st.warehouse, defaults={'quantity': Decimal('0.00')},
                )
                tgt.quantity = (tgt.quantity or Decimal('0.00')) + st.quantity
                tgt.save(update_fields=['quantity'])
                stock_moved[st.warehouse.name] = str(st.quantity)
            st.quantity = Decimal('0.00')
            st.save(update_fields=['quantity'])

        # 2. Group memberships: keep one per group.
        target_groups = set(
            ItemGroupMembership.objects.filter(item=target).values_list('group_id', flat=True)
        )
        refs = {}
        for m in ItemGroupMembership.objects.filter(item=source):
            if m.group_id in target_groups:
                m.delete()  # target already in this group (estimate template unchanged)
            else:
                m.item = target
                m.save(update_fields=['item'])
                target_groups.add(m.group_id)
            refs['inventory.ItemGroupMembership'] = refs.get('inventory.ItemGroupMembership', 0) + 1

        # 3. Serial numbers (unique item + model_number).
        taken = set(ItemSerialNumber.objects.filter(item=target).values_list('model_number', flat=True))
        for sn in ItemSerialNumber.objects.filter(item=source):
            if sn.model_number in taken:
                raise ValidationError(
                    f'Serial/model {sn.model_number} exists on both items; resolve it before merging.'
                )
            sn.item = target
            sn.save(update_fields=['item'])
            refs['inventory.ItemSerialNumber'] = refs.get('inventory.ItemSerialNumber', 0) + 1

        # 4. Every other FK to Item: re-point (figures untouched).
        for rel in Item._meta.related_objects:
            model = rel.related_model
            if model in _SPECIAL or rel.many_to_many or not rel.field.concrete:
                continue
            n = model._base_manager.filter(**{rel.field.name: source}).update(**{rel.field.name: target})
            if n:
                key = f'{model._meta.label}.{rel.field.name}'
                refs[key] = refs.get(key, 0) + n

        # 5. Target: fill zero prices / blank brand from source; remember old code.
        changed = ['legacy_codes']
        for f in PRICE_FIELDS:
            if not getattr(target, f) and getattr(source, f):
                setattr(target, f, getattr(source, f))
                changed.append(f)
        if not target.brand and source.brand:
            target.brand = source.brand
            changed.append('brand')
        target.legacy_codes = _append_code(target.legacy_codes, source.item_code)
        for c in (source.legacy_codes or '').split(','):
            target.legacy_codes = _append_code(target.legacy_codes, c.strip())
        target.save(update_fields=changed)

        source.is_active = False
        source.status = 'inactive'
        source.save(update_fields=['is_active', 'status'])

        return ItemMergeLog.objects.create(
            source_item=source, target_item=target,
            source_code=source.item_code, source_name=source.name[:200],
            stock_moved=stock_moved, references_moved=refs, note=note[:300],
            merged_by=user if (user and user.is_authenticated) else None,
        )
