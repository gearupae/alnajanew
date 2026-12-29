"""Stock side of a sales invoice.

Posting an invoice issues its product lines from inventory; services never touch stock.

- Invoice without a project: stock movement "out", source Sales Invoice, reference = invoice number.
- Invoice linked to a project: goods leave stock through project deliveries. Quantity already
  delivered and not yet invoiced covers the lines; only the rest is delivered on posting, so
  the same goods are never deducted twice.

Reversing the invoice journal returns what the invoice itself issued. Project deliveries stay
in place (the goods are still on site) and cover the invoice when it is posted again.
"""
from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

ZERO = Decimal('0.00')


def _fmt(qty) -> str:
    return f'{Decimal(qty):,.2f}'.rstrip('0').rstrip('.')


def _invoice_movements(invoice_numbers, item=None):
    from apps.inventory.models import StockMovement

    qs = StockMovement.objects.filter(reference__in=invoice_numbers, stock_applied=True)
    return qs.filter(item=item) if item is not None else qs


def _net_issued(invoice_numbers, item) -> Decimal:
    """Quantity invoices issued directly from stock (out − returned)."""
    qs = _invoice_movements(invoice_numbers, item)
    out = qs.filter(source='sales', movement_type='out').aggregate(q=Sum('quantity'))['q'] or ZERO
    back = qs.filter(source='return', movement_type='in').aggregate(q=Sum('quantity'))['q'] or ZERO
    return out - back


def _delivered_not_invoiced(invoice, project, item) -> Decimal:
    """Units on the project that no other posted invoice of the project has billed."""
    from apps.projects.item_delivery import project_item_delivered_qty
    from .models import Invoice, InvoiceItem

    others = (
        Invoice.objects.filter(project_links__project=project, project_links__is_active=True, is_active=True)
        .exclude(pk=invoice.pk)
        .exclude(status__in=[*Invoice.PRE_ACCOUNTING_STATUSES, 'cancelled'])
        .distinct()
    )
    numbers = list(others.values_list('invoice_number', flat=True))
    billed = InvoiceItem.objects.filter(
        invoice__invoice_number__in=numbers, inventory_item=item,
    ).aggregate(q=Sum('quantity'))['q'] or ZERO
    from_deliveries = max(ZERO, billed - _net_issued(numbers, item))
    return max(ZERO, project_item_delivered_qty(project, item) - from_deliveries)


def invoice_stock_requirements(invoice) -> list[dict]:
    """[{item, required, to_issue, available}] — one row per product on the invoice."""
    from apps.inventory.serial_stock import item_available_qty
    from .invoice_project_link import get_invoice_project

    totals = OrderedDict()
    for line in invoice.items.select_related('inventory_item').order_by('pk'):
        item = line.inventory_item
        if item is None or item.item_type != 'product' or line.quantity <= 0:
            continue
        totals.setdefault(item.pk, [item, ZERO])[1] += line.quantity

    project = get_invoice_project(invoice)
    warehouse = None if project else invoice.pos_warehouse
    rows = []
    for item, required in totals.values():
        covered = _delivered_not_invoiced(invoice, project, item) if project else ZERO
        rows.append({
            'item': item,
            'required': required,
            'to_issue': max(ZERO, required - covered),
            'available': item_available_qty(item, warehouse=warehouse),
        })
    return rows


def invoice_stock_shortages(invoice, requirements=None) -> list[str]:
    """One plain sentence per product that cannot be issued in full."""
    rows = invoice_stock_requirements(invoice) if requirements is None else requirements
    return [
        f'{r["item"].item_code} {r["item"].name}: needs {_fmt(r["to_issue"])}, '
        f'in stock {_fmt(r["available"])}, short by {_fmt(r["to_issue"] - r["available"])}.'
        for r in rows if r['to_issue'] > r['available']
    ]


@transaction.atomic
def issue_invoice_stock(invoice, user=None) -> list:
    """Deduct the invoice's products from stock, or raise listing every shortage."""
    from apps.inventory.models import Stock, StockMovement
    from apps.projects.item_delivery import deliver_items_to_project
    from .invoice_project_link import get_invoice_project

    # Lock the stock rows first so two postings cannot both use the last units.
    item_ids = list(invoice.items.filter(inventory_item__item_type='product').values_list('inventory_item_id', flat=True))
    list(Stock.objects.select_for_update().filter(item_id__in=item_ids).order_by('pk'))

    rows = [r for r in invoice_stock_requirements(invoice) if r['to_issue'] > 0]
    shortages = invoice_stock_shortages(invoice, rows)
    if shortages:
        raise ValidationError(['Not enough stock to post this invoice. Nothing was posted.', *shortages])

    project = get_invoice_project(invoice)
    movements = []
    for row in rows:
        item, needed = row['item'], row['to_issue']
        if project:
            deliver_items_to_project(project, item, needed, invoice.invoice_date, user)
            continue
        if item.track_by_serial:
            raise ValidationError(
                f'{item.name} is tracked by model number. Link the invoice to a project and deliver it there first.'
            )
        stocks = Stock.objects.filter(
            item=item, quantity__gt=0, warehouse__is_active=True,
        ).select_related('warehouse').order_by('-quantity', 'pk')
        if invoice.pos_warehouse_id:
            stocks = stocks.filter(warehouse_id=invoice.pos_warehouse_id)
        for stock in stocks:
            qty = min(needed, stock.quantity)
            unit_cost = item.get_issue_unit_cost(stock.warehouse)
            movement = StockMovement.objects.create(
                item=item,
                warehouse=stock.warehouse,
                movement_type='out',
                source='sales',
                quantity=qty,
                unit_cost=unit_cost,
                reference=invoice.invoice_number,
                notes=f'Sold to {invoice.customer.name}',
                movement_date=invoice.invoice_date,
                created_by=user,
            )
            movement.execute(user=user, allow_zero_cost=unit_cost <= 0)
            movements.append(movement)
            needed -= qty
            if needed <= 0:
                break
    return movements


@transaction.atomic
def return_invoice_stock(invoice, user=None) -> list:
    """Put back what this invoice issued and has not already returned (invoice reversed)."""
    from apps.inventory.models import StockMovement

    net = OrderedDict()
    for m in _invoice_movements([invoice.invoice_number]).select_related('item', 'warehouse').order_by('pk'):
        sign = {('sales', 'out'): 1, ('return', 'in'): -1}.get((m.source, m.movement_type))
        if sign:
            key = (m.item_id, m.warehouse_id, m.unit_cost)
            net.setdefault(key, [m, ZERO])[1] += sign * m.quantity
    returned = []
    for source, qty in net.values():
        if qty <= 0:
            continue
        movement = StockMovement.objects.create(
            item=source.item,
            warehouse=source.warehouse,
            movement_type='in',
            source='return',
            quantity=qty,
            unit_cost=source.unit_cost,
            reference=invoice.invoice_number,
            notes=f'Invoice {invoice.invoice_number} reversed',
            movement_date=timezone.localdate(),
            created_by=user,
        )
        movement.execute(user=user, allow_zero_cost=source.unit_cost <= 0)
        returned.append(movement)
    return returned
