"""
Create a purchase order from an existing vendor bill that has no PO,
then link that same bill so goods can be received without a second bill.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.inventory.models import Item
from apps.inventory.picker import picker_label

from .models import PurchaseOrder, PurchaseOrderItem, VendorBill, VendorBillItem
from .po_billing import po_has_received_items
from .po_terms import default_po_terms_body


def bill_can_create_po(bill: VendorBill) -> bool:
    if not bill or not getattr(bill, 'is_active', True):
        return False
    if bill.purchase_order_id:
        return False
    return bill.items.exists()


def match_inventory_for_description(description: str):
    """Best-effort inventory match from a bill line description."""
    desc = (description or '').strip()
    if not desc:
        return None

    qs = Item.usable()
    for sep in (' - ', ' — ', ' – '):
        if sep in desc:
            code = desc.split(sep, 1)[0].strip()
            item = qs.filter(item_code__iexact=code).first()
            if item:
                return item

    item = qs.filter(item_code__iexact=desc).first()
    if item:
        return item
    return qs.filter(name__iexact=desc).first()


def bill_po_line_rows(bill: VendorBill):
    rows = []
    for line in bill.items.all().order_by('id'):
        matched = match_inventory_for_description(line.description)
        rows.append({
            'bill_item': line,
            'matched_item': matched,
            'matched_item_id': matched.pk if matched else '',
            'matched_item_label': picker_label(matched) if matched else '',
        })
    return rows


def _inventory_item_from_post(raw_id):
    try:
        pk = int(raw_id)
    except (TypeError, ValueError):
        return None
    return Item.usable().filter(pk=pk).first()


@transaction.atomic
def create_po_from_vendor_bill(bill: VendorBill, line_item_ids: dict, user=None):
    """
    Create a PO from bill lines and link the existing bill.

    line_item_ids: {bill_item_id: inventory_item_id}
    """
    bill = (
        VendorBill.objects.select_for_update(of=('self',))
        .select_related('vendor', 'project')
        .prefetch_related('items')
        .get(pk=bill.pk)
    )
    if not bill_can_create_po(bill):
        raise ValidationError('This bill already has a purchase order, or it has no lines.')

    lines = list(bill.items.all().order_by('id'))
    if not lines:
        raise ValidationError('Add at least one bill line before creating a purchase order.')

    mapped = []
    errors = []
    for line in lines:
        inv = _inventory_item_from_post(line_item_ids.get(line.pk) or line_item_ids.get(str(line.pk)))
        if not inv:
            errors.append(f'Select an inventory item for "{line.description}".')
            continue
        mapped.append((line, inv))
    if errors:
        raise ValidationError(errors)

    prepared_by = ''
    if user is not None:
        prepared_by = (user.get_full_name() or '').strip() or user.username

    po = PurchaseOrder(
        vendor=bill.vendor,
        project=bill.project,
        order_date=bill.bill_date or timezone.now().date(),
        status='draft',
        notes=f'Created from vendor bill {bill.bill_number}. Existing bill is linked; do not create another bill.',
        terms_and_conditions=default_po_terms_body(),
        prepared_by=prepared_by,
        prices_include_vat=any(line.is_vat_inclusive for line, _inv in mapped),
        discount_type=bill.discount_type or 'none',
        discount_value=bill.discount_value or Decimal('0.00'),
        round_off=bill.round_off or Decimal('0.00'),
    )
    if user is not None:
        po.created_by = user
    po.save()

    for line, inv in mapped:
        po_line = PurchaseOrderItem.objects.create(
            purchase_order=po,
            inventory_item=inv,
            description=line.description,
            quantity=line.quantity,
            unit_price=line.unit_price,
            tax_code=line.tax_code,
            is_vat_inclusive=line.is_vat_inclusive,
        )
        VendorBillItem.objects.filter(pk=line.pk).update(purchase_order_item=po_line)

    po.calculate_totals()
    bill.purchase_order = po
    bill.save(update_fields=['purchase_order', 'updated_at'])
    return po


def reclass_posted_expense_bill_to_grn(bill: VendorBill, user=None):
    """Move a posted expense bill onto GRN Clearing after goods are received."""
    from apps.finance.models import AccountMapping, FiscalYear, JournalEntry, JournalEntryLine

    if bill.status == 'draft' or bill.goods_received:
        return None
    if not bill.journal_entry_id or bill.journal_entry.status == 'reversed':
        return None

    net = bill.net_expense_amount()
    if net <= 0:
        bill.goods_received = True
        bill.save(update_fields=['goods_received', 'updated_at'])
        return None

    FiscalYear.validate_posting_allowed(timezone.now().date())
    grn_account = AccountMapping.require_account(
        'inventory_grn_clearing',
        not_configured_message=AccountMapping.GRN_CLEARING_NOT_CONFIGURED,
    )
    default_expense = AccountMapping.require_account('vendor_bill_expense')
    credit_lines = bill._expense_debit_lines(default_expense)

    journal = JournalEntry.objects.create(
        date=timezone.now().date(),
        reference=bill.bill_number,
        description=f'GRN match for vendor bill {bill.bill_number}',
        entry_type='standard',
        source_module='purchase',
    )
    JournalEntryLine.objects.create(
        journal_entry=journal,
        account=grn_account,
        description=f'GRN Clearing - {bill.bill_number}',
        debit=net,
        credit=Decimal('0.00'),
    )
    for account, _desc, amount in credit_lines:
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=account,
            description=f'Reclass expense - {bill.bill_number}',
            debit=Decimal('0.00'),
            credit=amount,
        )
    journal.calculate_totals()
    journal.post(user)
    bill.goods_received = True
    bill.save(update_fields=['goods_received', 'updated_at'])
    return journal


def sync_linked_bills_after_receipt(po: PurchaseOrder, user=None):
    """After goods receipt, mark linked bills as GRN-matched. Never create a new bill."""
    if not po_has_received_items(po):
        return []

    updated = []
    bills = VendorBill.objects.filter(
        purchase_order=po,
        is_active=True,
    ).select_related('journal_entry')
    for bill in bills:
        if bill.status == 'draft':
            if not bill.goods_received:
                bill.goods_received = True
                bill.save(update_fields=['goods_received', 'updated_at'])
            updated.append(bill)
            continue
        if not bill.goods_received:
            reclass_posted_expense_bill_to_grn(bill, user=user)
            updated.append(bill)
    return updated
