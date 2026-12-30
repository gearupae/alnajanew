"""
Purchase order goods receipt: inventory stock-in, audit trails, PO status sync.
"""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.inventory.models import Item, ItemSerialNumber, StockMovement, Warehouse
from apps.inventory.quantity import parse_quantity
from apps.inventory.serial_stock import sync_serial_stock_mirror, validate_model_numbers_for_receive

from .models import (
    PurchaseOrder,
    PurchaseOrderItem,
    PurchaseOrderReceipt,
    PurchaseOrderReceiptLine,
    ItemPurchaseReceiptHistory,
)


def purchase_order_can_receive(po: PurchaseOrder) -> bool:
    if not getattr(po, 'is_active', True):
        return False
    if po.status in ('cancelled', 'received', 'draft'):
        return False
    return po.status in ('sent', 'confirmed', 'partial_received')


def _parse_decimal(raw):
    if raw is None:
        return Decimal('0')
    s = str(raw).strip().replace(',', '.')
    if not s:
        return Decimal('0')
    try:
        return Decimal(s)
    except InvalidOperation as exc:
        raise ValidationError(f'Invalid number: {raw!r}') from exc


def sync_po_receive_status(po_id: int):
    """Set PO status to received / partial_received from cumulative quantities."""
    po = PurchaseOrder.objects.prefetch_related('items').get(pk=po_id)
    lines = list(po.items.all())
    if not lines:
        return
    has_positive_order = any((ln.quantity or Decimal('0')) > 0 for ln in lines)
    if not has_positive_order:
        return
    all_done = True
    any_recv = False
    for ln in lines:
        recv = (ln.quantity_received or Decimal('0')).quantize(Decimal('0.01'))
        ordq = (ln.quantity or Decimal('0')).quantize(Decimal('0.01'))
        if recv > 0:
            any_recv = True
        if recv < ordq:
            all_done = False
    if all_done:
        PurchaseOrder.objects.filter(pk=po.pk).update(status='received')
    elif any_recv:
        PurchaseOrder.objects.filter(pk=po.pk).update(status='partial_received')


@transaction.atomic
def process_goods_receipt(po_id: int, warehouse_pk: int, received_on, notes: str, line_payloads: list, user):
    """
    line_payloads: list of dicts with keys:
      purchase_order_item_id (int), qty_raw, unit_price_raw,
      model_numbers (optional list of str for serial-tracked lines)

    Raises ValidationError on business validation failures.
    """
    po = (
        PurchaseOrder.objects.select_for_update()
        .select_related('vendor')
        .prefetch_related('items')
        .get(pk=po_id)
    )
    if not purchase_order_can_receive(po):
        raise ValidationError('This purchase order cannot receive goods (wrong status or inactive).')

    wh = (
        Warehouse.objects.select_for_update()
        .filter(pk=warehouse_pk, is_active=True, status='active')
        .first()
    )
    if not wh:
        raise ValidationError('Select a valid active warehouse.')

    lines_by_id = {
        ln.pk: ln
        for ln in PurchaseOrderItem.objects.select_for_update(of=('self',))
        .filter(purchase_order_id=po.pk)
    }

    validated = []
    errors = []

    for raw in line_payloads:
        lid = raw.get('purchase_order_item_id')
        try:
            lid = int(lid)
        except (TypeError, ValueError):
            errors.append(f'Invalid line id: {lid!r}')
            continue
        po_line = lines_by_id.get(lid)
        if not po_line:
            errors.append(f'Unknown PO line id {lid}.')
            continue

        try:
            qty_now = parse_quantity(
                raw.get('qty_raw'), label=f'Line "{po_line.description[:60]}"', allow_zero=True,
            )
            unit_price = _parse_decimal(raw.get('unit_price_raw')).quantize(Decimal('0.01'))
        except ValidationError as exc:
            errors.extend(exc.messages if hasattr(exc, 'messages') else [str(exc)])
            continue

        inv = po_line.inventory_item
        if qty_now > 0 and inv and inv.requires_whole_quantity():
            if qty_now != qty_now.to_integral_value():
                errors.append(
                    f'Line "{po_line.description[:80]}": quantity must be a whole number '
                    f'for items measured in {inv.unit or "pcs"}.'
                )
                continue
            qty_now = Item.normalize_quantity(inv, qty_now)

        if qty_now < 0:
            errors.append(f'Line "{po_line.description[:60]}": quantity cannot be negative.')
            continue
        if unit_price < 0:
            errors.append(f'Line "{po_line.description[:60]}": unit price cannot be negative.')
            continue

        received_so_far = (po_line.quantity_received or Decimal('0')).quantize(Decimal('0.01'))
        ordered = (po_line.quantity or Decimal('0')).quantize(Decimal('0.01'))
        remaining = (ordered - received_so_far).quantize(Decimal('0.01'))

        if qty_now > remaining:
            errors.append(
                f'Line "{po_line.description[:80]}": cannot receive {qty_now} — '
                f'only {remaining} remaining ({received_so_far} already received of {ordered}).'
            )
            continue

        if qty_now > 0 and not po_line.inventory_item_id:
            errors.append(
                f'Line "{po_line.description[:80]}": link an inventory item on the PO line before receiving stock.'
            )
            continue

        model_numbers = raw.get('model_numbers') or []
        if qty_now > 0 and inv and inv.track_by_serial:
            if qty_now != qty_now.to_integral_value():
                errors.append(
                    f'Line "{po_line.description[:80]}": serial-tracked items require whole-number quantities.'
                )
                continue
            try:
                model_numbers = validate_model_numbers_for_receive(
                    inv,
                    model_numbers,
                    qty_expected=int(qty_now),
                )
            except ValidationError as exc:
                errors.extend(exc.messages if hasattr(exc, 'messages') else [str(exc)])
                continue

        validated.append((po_line, qty_now, unit_price, model_numbers))

    if errors:
        raise ValidationError(errors)

    total_qty = sum(t[1] for t in validated)
    if total_qty <= 0:
        raise ValidationError('Enter at least one quantity greater than zero to receive.')

    receipt = PurchaseOrderReceipt.objects.create(
        purchase_order=po,
        warehouse=wh,
        received_on=received_on,
        notes=(notes or '').strip(),
    )

    for po_line, qty_now, unit_price, model_numbers in validated:
        if qty_now <= 0:
            continue

        inv = po_line.inventory_item
        receipt_line = PurchaseOrderReceiptLine.objects.create(
            receipt=receipt,
            purchase_order_item=po_line,
            quantity_received=qty_now,
            unit_price=unit_price,
        )

        if inv.track_by_serial:
            for mn in model_numbers:
                ItemSerialNumber.objects.create(
                    item=inv,
                    model_number=mn,
                    receipt_line=receipt_line,
                    warehouse=wh,
                    date_received=received_on,
                    status=ItemSerialNumber.STATUS_AVAILABLE,
                    created_by=user,
                )
            sync_serial_stock_mirror(inv, wh)
            ItemPurchaseReceiptHistory.objects.create(
                item=inv,
                vendor=po.vendor,
                purchase_order=po,
                purchase_order_item=po_line,
                receipt=receipt,
                quantity=qty_now,
                unit_price=unit_price,
                po_number=po.po_number,
                stock_movement=None,
            )
        else:
            movement = StockMovement(
                item=inv,
                warehouse=wh,
                movement_type='in',
                source='purchase',
                quantity=qty_now,
                unit_cost=unit_price,
                reference=po.po_number,
                notes=f'Goods receipt #{receipt.pk} — {po.po_number}',
                movement_date=received_on,
            )
            movement.save()
            movement.execute(user=user)

            ItemPurchaseReceiptHistory.objects.create(
                item=inv,
                vendor=po.vendor,
                purchase_order=po,
                purchase_order_item=po_line,
                receipt=receipt,
                quantity=qty_now,
                unit_price=unit_price,
                po_number=po.po_number,
                stock_movement=movement,
            )

        po_line.quantity_received = (
            (po_line.quantity_received or Decimal('0')) + qty_now
        ).quantize(Decimal('0.01'))
        po_line.save(update_fields=['quantity_received'])

    sync_po_receive_status(po.pk)
    return receipt
