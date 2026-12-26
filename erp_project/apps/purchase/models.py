"""
Purchase Models - Vendors, Purchase Requests, Purchase Orders, Vendor Bills
All bill postings create journal entries in accounting as single source of truth.

VAT LOGIC (Tax Code Driven - SAP/Oracle Standard):
- VAT is ALWAYS derived from a TaxCode (no hard-coded percentages)
- No Tax Code = No VAT (Out of Scope)
- Tax Code classification preserved for VAT reporting: Standard, Zero Rated, Exempt, Out of Scope
"""
from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
from decimal import Decimal, ROUND_HALF_UP
from apps.core.models import BaseModel
from apps.core.utils import generate_number


class Vendor(BaseModel):
    """
    Vendor/Supplier model.
    """
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('inactive', 'Inactive'),
    ]
    
    vendor_number = models.CharField(max_length=50, unique=True, editable=False)
    name = models.CharField(max_length=200)
    contact_person = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, default='United Arab Emirates')
    trn = models.CharField(max_length=20, blank=True, verbose_name='Tax Registration Number (TRN)',
                          help_text='UAE VAT TRN for B2B transactions')
    website = models.URLField(blank=True, max_length=500)
    trn_document = models.FileField(
        upload_to='purchase/vendor_documents/%Y/%m/',
        blank=True,
        max_length=500,
        verbose_name='TRN document',
        help_text='Optional. VAT/TRN certificate (PDF or image).',
    )
    trade_license_document = models.FileField(
        upload_to='purchase/vendor_documents/%Y/%m/',
        blank=True,
        max_length=500,
        verbose_name='Trade license',
        help_text='Optional. Trade license (PDF or image).',
    )
    payment_terms = models.CharField(max_length=50, blank=True, default='Net 30')
    credit_limit = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    notes = models.TextField(blank=True)
    
    class Meta:
        ordering = ['name']
    
    def __str__(self):
        return f"{self.vendor_number} - {self.name}"
    
    def save(self, *args, **kwargs):
        if not self.vendor_number:
            self.vendor_number = generate_number('VENDOR', Vendor, 'vendor_number')
        super().save(*args, **kwargs)


class PurchaseRequest(BaseModel):
    """
    Purchase Request (PR) model.
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('returned', 'Returned for Revision'),
        ('converted', 'Converted to PO'),
    ]
    
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('urgent', 'Urgent'),
    ]
    
    pr_number = models.CharField(max_length=50, unique=True, editable=False)
    date = models.DateField()
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='purchase_requests'
    )
    required_by_date = models.DateField(null=True, blank=True)
    department = models.ForeignKey(
        'hr.Department',
        on_delete=models.PROTECT,
        related_name='purchase_requests',
        null=True,
        blank=True
    )
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default='medium')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_requests',
    )
    service_request = models.ForeignKey(
        'service_request.ServiceRequest',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_requests',
        help_text='Optional source service request (create only).',
    )
    notes = models.TextField(blank=True)
    
    # Calculated
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    # Rejection/return comments from approver
    rejection_reason = models.TextField(blank=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return self.pr_number
    
    def save(self, *args, **kwargs):
        if not self.pr_number:
            self.pr_number = generate_number('PURCHASE_REQUEST', PurchaseRequest, 'pr_number')
        super().save(*args, **kwargs)
    
    def calculate_total(self):
        self.total_amount = sum(item.total for item in self.items.all())
        self.save(update_fields=['total_amount'])


class PurchaseRequestItem(models.Model):
    """
    Line items for purchase requests.
    """
    UNIT_CHOICES = [
        ('pcs', 'Pcs'),
        ('box', 'Box'),
        ('kg', 'Kg'),
        ('ltr', 'Ltr'),
        ('set', 'Set'),
        ('other', 'Other'),
    ]

    purchase_request = models.ForeignKey(
        PurchaseRequest,
        on_delete=models.CASCADE,
        related_name='items'
    )
    inventory_item = models.ForeignKey(
        'inventory.Item',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_request_lines',
    )
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))
    unit = models.CharField(max_length=20, choices=UNIT_CHOICES, default='pcs')
    estimated_price = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    class Meta:
        ordering = ['id']
    
    @property
    def inventory_display_name(self):
        if not self.inventory_item_id:
            return ''
        inv = self.inventory_item
        return f'{inv.item_code} — {inv.name}'

    def effective_line_description(self):
        """Custom description, or inventory label for service-only / legacy rows."""
        custom = (self.description or '').strip()
        if self.inventory_item_id:
            inv_label = f'{self.inventory_item.item_code} - {self.inventory_item.name}'
            return custom or inv_label
        return custom

    def save(self, *args, **kwargs):
        self.total = (self.quantity * self.estimated_price).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        super().save(*args, **kwargs)


class PurchaseRequestAttachment(models.Model):
    """Attachments for purchase requests (files + optional vendor quote fields)."""
    purchase_request = models.ForeignKey(
        PurchaseRequest,
        on_delete=models.CASCADE,
        related_name='attachments'
    )
    file = models.FileField(upload_to='purchase_request_attachments/%Y/%m/', blank=True, null=True)
    filename = models.CharField(max_length=255, blank=True)
    vendor_ref = models.ForeignKey(
        Vendor,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_request_quotes',
    )
    vendor = models.CharField(max_length=500, blank=True, default='')
    total_price = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Quoted total from vendor (optional, free text workflow)',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    
    class Meta:
        ordering = ['-uploaded_at']

    @property
    def vendor_display(self):
        if self.vendor_ref_id:
            return self.vendor_ref.name
        return self.vendor or '—'


class PurchaseOrder(BaseModel):
    """
    Purchase Order (PO) model.
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('confirmed', 'Confirmed'),
        ('partial_received', 'Partially Received'),
        ('received', 'Received'),
        ('cancelled', 'Cancelled'),
    ]
    APPROVAL_STATUS_CHOICES = [
        ('none', 'Not submitted'),
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    
    po_number = models.CharField(max_length=50, unique=True, editable=False)
    purchase_request = models.ForeignKey(
        PurchaseRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_orders'
    )
    service_request = models.ForeignKey(
        'service_request.ServiceRequest',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_orders'
    )
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.PROTECT,
        related_name='purchase_orders'
    )
    project = models.ForeignKey(
        'projects.Project',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_orders',
        help_text='If set, costs from bills linked to this PO can be charged to this project.',
    )
    order_date = models.DateField()
    expected_delivery_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    approval_status = models.CharField(
        max_length=20,
        choices=APPROVAL_STATUS_CHOICES,
        default='none',
        help_text='When purchase order approval is configured, draft POs must be approved before confirm or send.',
    )
    approval_submitted_at = models.DateTimeField(null=True, blank=True)
    approval_submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_order_approval_submissions',
    )
    approval_rejection_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    terms_and_conditions = models.TextField(
        blank=True,
        help_text='Terms and conditions printed on the purchase order PDF.',
    )
    prepared_by = models.CharField(
        max_length=200,
        blank=True,
        help_text='Name printed under Prepared by on the purchase order PDF.',
    )
    prepared_by_signature = models.ImageField(
        upload_to='po_signatures/',
        blank=True,
        null=True,
        help_text='Prepared-by signature image.',
    )
    approved_by_name = models.CharField(
        max_length=200,
        blank=True,
        help_text='Name printed under Approved by on the purchase order PDF.',
    )
    approved_by_signature = models.ImageField(
        upload_to='po_signatures/',
        blank=True,
        null=True,
        help_text='Approved-by signature image.',
    )

    prices_include_vat = models.BooleanField(
        default=False,
        help_text='If true, unit prices on line items include VAT',
    )

    DISCOUNT_TYPE_CHOICES = [
        ('none', 'None'),
        ('percent', 'Percentage'),
        ('amount', 'Fixed amount'),
    ]
    discount_type = models.CharField(
        max_length=20,
        choices=DISCOUNT_TYPE_CHOICES,
        default='none',
    )
    discount_value = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    discount_applied = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Last calculated discount amount on subtotal (excl. VAT)',
    )
    round_off = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Adjustment applied to grand total (e.g. fils rounding)',
    )

    # Amounts
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.po_number} - {self.vendor.name}"
    
    def save(self, *args, **kwargs):
        from apps.core.html_text import html_to_plain_breaks

        if not self.po_number:
            self.po_number = generate_number('PURCHASE_ORDER', PurchaseOrder, 'po_number')
        if self.terms_and_conditions:
            self.terms_and_conditions = html_to_plain_breaks(self.terms_and_conditions)
        super().save(*args, **kwargs)

    def effective_terms_and_conditions(self):
        """PO terms if set, otherwise the current default template."""
        from .po_terms import po_terms_for_pdf

        return po_terms_for_pdf(self)
    
    def compute_discount_amount(self, subtotal: Decimal) -> Decimal:
        subtotal = subtotal if isinstance(subtotal, Decimal) else Decimal(str(subtotal or '0'))
        if self.discount_type == 'percent' and self.discount_value > 0:
            return (subtotal * self.discount_value / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if self.discount_type == 'amount' and self.discount_value > 0:
            return min(self.discount_value, subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return Decimal('0.00')

    @staticmethod
    def allocate_line_discounts(items, subtotal: Decimal, discount_amt: Decimal) -> list:
        if not items or discount_amt <= 0 or subtotal <= 0:
            return [Decimal('0.00')] * len(items)
        allocations = []
        remaining = discount_amt
        last_idx = len(items) - 1
        for idx, item in enumerate(items):
            if idx == last_idx:
                allocations.append(remaining.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
                continue
            share = (discount_amt * item.total / subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            allocations.append(share)
            remaining -= share
        return allocations

    def discounted_line_amounts(self, items=None):
        items = list(items if items is not None else self.items.all())
        subtotal = sum((item.total for item in items), Decimal('0.00'))
        discount_amt = self.compute_discount_amount(subtotal)
        allocations = self.allocate_line_discounts(items, subtotal, discount_amt)
        result = []
        for item, line_disc in zip(items, allocations):
            line_net = (item.total - line_disc).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            line_vat = (line_net * item.vat_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            result.append((line_net, line_vat))
        return result, subtotal, discount_amt

    def calculate_totals(self):
        items = list(self.items.all())
        line_amounts, subtotal, discount_amt = self.discounted_line_amounts(items)
        vat_sum = sum((lv for _, lv in line_amounts), Decimal('0.00'))
        round_off = self.round_off if self.round_off is not None else Decimal('0.00')
        self.subtotal = subtotal
        self.discount_applied = discount_amt
        self.vat_amount = vat_sum
        self.total_amount = (
            subtotal - discount_amt + vat_sum + round_off
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.save(update_fields=[
            'subtotal', 'vat_amount', 'total_amount', 'discount_applied',
        ])


class PurchaseOrderItem(models.Model):
    """
    Line items for purchase orders.
    Supports both VAT-exclusive and VAT-inclusive pricing.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - vat_rate is computed from tax_code.rate (read-only, for display)
    - No tax_code = Out of Scope (0% VAT)
    """
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.CASCADE,
        related_name='items'
    )
    inventory_item = models.ForeignKey(
        'inventory.Item',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_order_lines',
    )
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))
    unit_price = models.DecimalField(max_digits=15, decimal_places=2)
    
    # Tax Code - source of truth for VAT (SAP/Oracle Standard)
    tax_code = models.ForeignKey(
        'finance.TaxCode',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='purchase_order_items',
        help_text='Tax Code determines VAT rate. No selection = Out of Scope (0%)'
    )
    
    # Computed VAT rate from tax_code (read-only, for display/reporting)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    is_vat_inclusive = models.BooleanField(default=False, help_text='If true, unit_price includes VAT')
    
    # Calculated
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    quantity_received = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Cumulative quantity received against this PO line (goods receipt)',
    )

    class Meta:
        ordering = ['id']

    @property
    def quantity_remaining(self):
        """Qty still to receive for this line."""
        ordered = self.quantity or Decimal('0')
        got = self.quantity_received or Decimal('0')
        return (ordered - got).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def quantity_billed(self, exclude_bill_id=None):
        from .po_billing import quantity_billed_for_po_item
        return quantity_billed_for_po_item(self.pk, exclude_bill_id=exclude_bill_id)

    def quantity_billable(self, exclude_bill_id=None):
        from .po_billing import quantity_billable_for_po_item
        return quantity_billable_for_po_item(self, exclude_bill_id=exclude_bill_id)

    def save(self, *args, **kwargs):
        if self.inventory_item_id:
            inv = self.inventory_item
            default_desc = f"{inv.item_code} - {inv.name}"[:500]
            if not (self.description or '').strip():
                self.description = default_desc

        # Derive VAT rate from Tax Code (No Tax Code = 0%)
        if self.tax_code:
            self.vat_rate = self.tax_code.rate
        else:
            self.vat_rate = Decimal('0.00')
        
        gross = self.quantity * self.unit_price
        
        if self.is_vat_inclusive and self.vat_rate > 0:
            # VAT-inclusive: Back-calculate net amount and VAT
            divisor = 1 + (self.vat_rate / 100)
            self.total = (gross / divisor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.vat_amount = (gross - self.total).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            # VAT-exclusive: Standard calculation
            self.total = gross
            self.vat_amount = (self.total * (self.vat_rate / 100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        
        super().save(*args, **kwargs)


class PurchaseOrderReceipt(BaseModel):
    """
    Header for one goods-receipt event against a PO (may include multiple lines).
    """
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.CASCADE,
        related_name='goods_receipts',
    )
    warehouse = models.ForeignKey(
        'inventory.Warehouse',
        on_delete=models.PROTECT,
        related_name='purchase_goods_receipts',
    )
    received_on = models.DateField(
        help_text='Receipt date recorded on stock movements',
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'GRN {self.pk} — {self.purchase_order.po_number}'


class PurchaseOrderReceiptLine(models.Model):
    """Lines recorded on a single goods receipt."""
    receipt = models.ForeignKey(
        PurchaseOrderReceipt,
        on_delete=models.CASCADE,
        related_name='lines',
    )
    purchase_order_item = models.ForeignKey(
        PurchaseOrderItem,
        on_delete=models.CASCADE,
        related_name='receipt_lines',
    )
    quantity_received = models.DecimalField(max_digits=15, decimal_places=2)
    unit_price = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        help_text='Unit cost captured at receive time',
    )

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.receipt_id}: {self.purchase_order_item_id} × {self.quantity_received}'


class ItemPurchaseReceiptHistory(BaseModel):
    """
    Audit trail of inventory purchased via PO receives — shown on item detail.
    """
    item = models.ForeignKey(
        'inventory.Item',
        on_delete=models.CASCADE,
        related_name='purchase_receipt_history',
    )
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.PROTECT,
        related_name='item_purchase_histories',
    )
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.CASCADE,
        related_name='item_purchase_histories',
    )
    purchase_order_item = models.ForeignKey(
        PurchaseOrderItem,
        on_delete=models.CASCADE,
        related_name='item_purchase_histories',
    )
    receipt = models.ForeignKey(
        PurchaseOrderReceipt,
        on_delete=models.CASCADE,
        related_name='item_histories',
    )
    quantity = models.DecimalField(max_digits=15, decimal_places=2)
    unit_price = models.DecimalField(max_digits=15, decimal_places=2)
    po_number = models.CharField(max_length=50)
    stock_movement = models.ForeignKey(
        'inventory.StockMovement',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='po_receipt_histories',
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Item purchase receipt histories'

    def __str__(self):
        return f'{self.item.item_code}: {self.po_number} +{self.quantity}'


class VendorBill(BaseModel):
    """
    Vendor Bill model.
    Posts to Accounting: Debit Expense/Asset, Debit VAT Recoverable, Credit AP
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('posted', 'Posted'),  # Posted to accounting
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('partial', 'Partially Paid'),
        ('overdue', 'Overdue'),
    ]

    DISCOUNT_TYPE_CHOICES = [
        ('none', 'None'),
        ('percent', 'Percentage'),
        ('amount', 'Fixed amount'),
    ]
    
    bill_number = models.CharField(max_length=50, unique=True, editable=False)
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bills'
    )
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.PROTECT,
        related_name='bills'
    )
    project = models.ForeignKey(
        'projects.Project',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vendor_bills',
        help_text='If set, bill totals count toward this project after posting (see Projects → Expenses).',
    )
    vendor_invoice_number = models.CharField(max_length=100, blank=True)
    bill_date = models.DateField()
    due_date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    notes = models.TextField(blank=True)
    
    discount_type = models.CharField(
        max_length=20,
        choices=DISCOUNT_TYPE_CHOICES,
        default='none',
    )
    discount_value = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    discount_applied = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Last calculated discount amount on subtotal (excl. VAT)',
    )
    round_off = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Adjustment applied to grand total (e.g. fils rounding)',
    )

    # Amounts
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    paid_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    goods_received = models.BooleanField(
        default=False,
        help_text=(
            "If True, this bill is for goods already received into inventory. "
            "Posting will debit GRN Clearing (2010) instead of Expense to close "
            "the 3-way match: PO → GRN → Bill."
        ),
    )

    # Link to accounting journal entry (single source of truth)
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vendor_bills'
    )
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.bill_number} - {self.vendor.name}"
    
    def save(self, *args, **kwargs):
        if not self.bill_number:
            self.bill_number = generate_number('BILL', VendorBill, 'bill_number')
        self.ensure_project_from_purchase_order()
        super().save(*args, **kwargs)

    def ensure_project_from_purchase_order(self):
        """Copy project from linked PO when bill.project is empty."""
        if self.project_id or not self.purchase_order_id:
            return
        po = self.purchase_order
        if po is None:
            po = PurchaseOrder.objects.filter(pk=self.purchase_order_id).only('project_id').first()
        if po and po.project_id:
            self.project_id = po.project_id
    
    @property
    def balance(self):
        return self.total_amount - self.paid_amount

    def compute_discount_amount(self, subtotal: Decimal) -> Decimal:
        subtotal = subtotal if isinstance(subtotal, Decimal) else Decimal(str(subtotal or '0'))
        if self.discount_type == 'percent' and self.discount_value > 0:
            return (subtotal * self.discount_value / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if self.discount_type == 'amount' and self.discount_value > 0:
            return min(self.discount_value, subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return Decimal('0.00')

    @staticmethod
    def allocate_line_discounts(items, subtotal: Decimal, discount_amt: Decimal) -> list[Decimal]:
        if not items or discount_amt <= 0 or subtotal <= 0:
            return [Decimal('0.00')] * len(items)
        allocations: list[Decimal] = []
        remaining = discount_amt
        last_idx = len(items) - 1
        for idx, item in enumerate(items):
            if idx == last_idx:
                allocations.append(remaining.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
                continue
            share = (discount_amt * item.total / subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            allocations.append(share)
            remaining -= share
        return allocations

    def discounted_line_amounts(self, items=None):
        items = list(items if items is not None else self.items.all())
        subtotal = sum((item.total for item in items), Decimal('0.00'))
        discount_amt = self.compute_discount_amount(subtotal)
        allocations = self.allocate_line_discounts(items, subtotal, discount_amt)
        result = []
        for item, line_disc in zip(items, allocations):
            line_net = (item.total - line_disc).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            line_vat = (line_net * item.vat_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            result.append((line_net, line_vat))
        return result, subtotal, discount_amt

    def net_expense_amount(self) -> Decimal:
        round_off = self.round_off if self.round_off is not None else Decimal('0.00')
        return (self.subtotal - self.discount_applied + round_off).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def calculate_totals(self):
        items = list(self.items.all())
        line_amounts, subtotal, discount_amt = self.discounted_line_amounts(items)
        vat_sum = sum((lv for _, lv in line_amounts), Decimal('0.00'))
        round_off = self.round_off if self.round_off is not None else Decimal('0.00')
        self.subtotal = subtotal
        self.discount_applied = discount_amt
        self.vat_amount = vat_sum
        self.total_amount = (
            subtotal - discount_amt + vat_sum + round_off
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.save(update_fields=[
            'subtotal', 'vat_amount', 'total_amount', 'discount_applied',
        ])
    
    def _expense_debit_lines(self, default_expense):
        """Split the net expense across each line's chosen GL account.

        Lines with no account fall back to ``default_expense``. The bill-level
        round-off is added to the default account's bucket. Returns a list of
        ``(account, description, debit_amount)`` that sums to
        ``net_expense_amount()`` so the journal balances.
        """
        from collections import OrderedDict

        items = list(self.items.select_related('account').all())
        line_amounts, _subtotal, _discount = self.discounted_line_amounts(items)

        buckets = OrderedDict()  # account_pk -> [account, amount]
        for item, (line_net, _line_vat) in zip(items, line_amounts):
            acc = item.account or default_expense
            if acc.pk not in buckets:
                buckets[acc.pk] = [acc, Decimal('0.00')]
            buckets[acc.pk][1] += line_net

        round_off = self.round_off if self.round_off is not None else Decimal('0.00')
        if round_off:
            if default_expense.pk not in buckets:
                buckets[default_expense.pk] = [default_expense, Decimal('0.00')]
            buckets[default_expense.pk][1] += round_off

        result = []
        for acc, amount in buckets.values():
            amount = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if amount == 0:
                continue
            label = 'Expense' if acc.pk == default_expense.pk else acc.name
            result.append((acc, f"{label} - {self.bill_number}", amount))

        if not result:
            # Safety net (e.g. a zero-value edge): keep the original single line.
            result.append(
                (default_expense, f"Expense - {self.bill_number}", self.net_expense_amount())
            )
        return result

    def post_to_accounting(self, user=None):
        """
        Post bill to accounting — creates journal entry.

        Two modes based on goods_received flag:

        A) goods_received=True  (bill for inventory already received via GRN):
           Dr GRN Clearing (2010)   ← closes the liability created by Stock In
           Dr VAT Recoverable       ← if applicable
           Cr Accounts Payable      ← recognizes vendor liability

        B) goods_received=False (service / direct expense bill):
           Dr Expense Account       ← direct P&L hit
           Dr VAT Recoverable       ← if applicable
           Cr Accounts Payable      ← recognizes vendor liability
        """
        from apps.finance.models import JournalEntry, JournalEntryLine, AccountMapping, FiscalYear

        if self.status != 'draft':
            raise ValidationError("Only draft bills can be posted.")

        self.ensure_project_from_purchase_order()
        if self.project_id and self.pk:
            VendorBill.objects.filter(pk=self.pk, project_id__isnull=True).update(
                project_id=self.project_id
            )

        if self.total_amount <= 0:
            raise ValidationError("Bill amount must be greater than zero.")

        FiscalYear.validate_posting_allowed(self.bill_date)

        if self.goods_received and not self.purchase_order:
            raise ValidationError(
                "A goods-received bill must be linked to a Purchase Order. "
                "Set the PO reference or uncheck 'Goods Received'."
            )

        ap_account = AccountMapping.require_account(
            'vendor_bill_payable',
            not_configured_message=(
                'Accounts Payable account not configured in Account Mapping.'
            ),
        )

        if self.goods_received:
            # GRN-matched bill: Dr GRN Clearing, Cr AP (closes GRN liability from stock-in).
            # Per-line accounts do not apply here — inventory value sits in GRN Clearing.
            grn_account = AccountMapping.require_account(
                'inventory_grn_clearing',
                not_configured_message=AccountMapping.GRN_CLEARING_NOT_CONFIGURED,
            )
            debit_lines = [
                (grn_account, f"GRN Clearing - {self.bill_number}", self.net_expense_amount())
            ]
        else:
            default_expense = AccountMapping.require_account('vendor_bill_expense')
            if not default_expense:
                raise ValidationError(
                    "Expense account not configured. "
                    "Expected account 5000 or set up 'vendor_bill_expense' in Finance → Account Mapping."
                )
            # One debit per distinct GL account chosen on the lines (blank = default).
            debit_lines = self._expense_debit_lines(default_expense)

        vat_account = AccountMapping.require_account('vendor_bill_vat')

        journal = JournalEntry.objects.create(
            date=self.bill_date,
            reference=self.bill_number,
            description=f"Vendor Bill: {self.bill_number} - {self.vendor.name}",
            entry_type='standard',
            source_module='purchase',
        )

        for _acc, _desc, _amt in debit_lines:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=_acc,
                description=_desc,
                debit=_amt,
                credit=Decimal('0.00'),
            )

        if self.vat_amount > 0:
            if not vat_account:
                raise ValidationError(
                    "VAT Recoverable account not configured. "
                    "Set up 'vendor_bill_vat' (Input VAT Recoverable) in Finance → Account Mapping."
                )
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f"Input VAT - {self.bill_number}",
                debit=self.vat_amount,
                credit=Decimal('0.00'),
            )

        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ap_account,
            description=f"AP - {self.vendor.name}",
            debit=Decimal('0.00'),
            credit=self.total_amount,
        )

        journal.calculate_totals()
        journal.post(user)

        self.journal_entry = journal
        self.status = 'posted'
        self.save(update_fields=['journal_entry', 'status'])

        self._sync_linked_project_expense(user=user)

        # Apply any vendor advances selected on the create screen (no VAT on
        # vendor advances; moves AP against Advance-to-Vendor).
        try:
            from apps.advances.pending import apply_pending_vendor_applications
            self._advance_apply_result = apply_pending_vendor_applications(self, user=user)
        except Exception:
            self._advance_apply_result = ([], [])

        return journal

    def _sync_linked_project_expense(self, user=None):
        """
        When a bill is posted with a project, create/update a ProjectExpense line
        for budget and overview totals. Uses this bill's journal entry only (no second posting).
        """
        if not self.project_id:
            return None
        from apps.projects.models import ProjectExpense

        notes = (self.notes or '').strip()
        desc = notes[:500] if notes else f'Vendor bill {self.bill_number}'
        inv_ref = (self.vendor_invoice_number or '')[:100] or self.bill_number[:100]

        expense, created = ProjectExpense.objects.get_or_create(
            vendor_bill=self,
            defaults={
                'project_id': self.project_id,
                'vendor': self.vendor,
                'category': 'other',
                'description': desc,
                'expense_date': self.bill_date,
                'amount': self.net_expense_amount(),
                'vat_amount': self.vat_amount,
                'status': 'posted',
                'posted': True,
                'journal_entry': self.journal_entry,
                'invoice_reference': inv_ref,
            },
        )
        if not created:
            expense.project_id = self.project_id
            expense.vendor = self.vendor
            expense.description = desc
            expense.expense_date = self.bill_date
            expense.amount = self.net_expense_amount()
            expense.vat_amount = self.vat_amount
            expense.journal_entry = self.journal_entry
            expense.invoice_reference = inv_ref
            expense.status = 'posted'
            expense.posted = True
            expense.save()

        self.project.update_totals()
        return expense

    def update_project_assignment(self, project, user=None):
        """
        Reassign project on a non-draft bill without changing accounting entries.
        Keeps linked ProjectExpense and project totals in sync.
        """
        if self.status == 'draft':
            raise ValidationError('Draft bills can be edited on the full bill form.')

        from apps.projects.models import Project, ProjectExpense

        old_project_id = self.project_id
        new_project_id = project.pk if project else None
        if old_project_id == new_project_id:
            return

        self.project = project
        self.save(update_fields=['project', 'updated_at'])

        if project:
            self._sync_linked_project_expense(user=user)
        else:
            ProjectExpense.objects.filter(vendor_bill=self).delete()

        if old_project_id and old_project_id != new_project_id:
            try:
                Project.objects.get(pk=old_project_id).update_totals()
            except Project.DoesNotExist:
                pass

    def reverse_posting(self, user=None, reason=''):
        """
        Reverse a posted vendor bill (SAP/Oracle compliant).

        Creates a mirror reversal journal entry that backs out every line of
        the original posting — expense / GRN clearing, Input VAT Recoverable
        and Accounts Payable — so VAT and all GL effects are fully reverted.
        Nothing is hard-deleted: the original and the reversal journals both
        remain for the audit trail. The bill itself is released back to
        'draft' (by JournalEntry.reverse) so it can be corrected and
        re-posted, or deleted.

        Guard rails:
          * draft bills have nothing to reverse;
          * bills with recorded payments must have the payment reversed first;
          * bills with posted debit notes must have those reversed first.
        """
        if self.status == 'draft':
            raise ValidationError("Draft bills are not posted; there is nothing to reverse.")
        if not self.journal_entry_id:
            raise ValidationError("This bill has no accounting entry to reverse.")
        if self.journal_entry.status == 'reversed':
            raise ValidationError("This bill's accounting entry has already been reversed.")
        if self.paid_amount and self.paid_amount > 0:
            raise ValidationError(
                "This bill has recorded payment(s). Reverse or cancel the payment "
                "before reversing the bill."
            )
        if DebitNote.posted_total_for_bill(self) > 0:
            raise ValidationError(
                "This bill has posted debit note(s) against it. Reverse the debit "
                "note(s) before reversing the bill."
            )

        return self.journal_entry.reverse(
            user=user,
            reason=reason or f"Reversal of vendor bill {self.bill_number}",
        )


class VendorBillAttachment(models.Model):
    """Files linked to a vendor bill (e.g. scanned vendor invoice, GRN)."""

    vendor_bill = models.ForeignKey(
        VendorBill,
        on_delete=models.CASCADE,
        related_name='attachments',
    )
    file = models.FileField(upload_to='vendor_bill_attachments/%Y/%m/')
    filename = models.CharField(
        max_length=255,
        blank=True,
        help_text='Original filename for display',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.filename or (self.file.name if self.file else str(self.pk))


class VendorBillItem(models.Model):
    """
    Line items for vendor bills.
    Supports both VAT-exclusive and VAT-inclusive pricing.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - vat_rate is computed from tax_code.rate (read-only, for display)
    - No tax_code = Out of Scope (0% VAT)
    """
    bill = models.ForeignKey(
        VendorBill,
        on_delete=models.CASCADE,
        related_name='items'
    )
    purchase_order_item = models.ForeignKey(
        PurchaseOrderItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vendor_bill_lines',
        help_text='PO line this bill row bills against (partial billing by received qty).',
    )
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))
    unit_price = models.DecimalField(max_digits=15, decimal_places=2)
    
    # Tax Code - source of truth for VAT (SAP/Oracle Standard)
    tax_code = models.ForeignKey(
        'finance.TaxCode',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='vendor_bill_items',
        help_text='Tax Code determines VAT rate. No selection = Out of Scope (0%)'
    )

    # Expense/GL account this line posts to. Blank = fall back to the mapped
    # default (vendor_bill_expense) at posting time. Ignored for goods-received
    # (GRN) bills, which post to GRN Clearing regardless.
    account = models.ForeignKey(
        'finance.Account',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='vendor_bill_items',
        help_text='GL account this line is booked to. Leave blank to use the default expense account.',
    )
    
    # Computed VAT rate from tax_code (read-only, for display/reporting)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    is_vat_inclusive = models.BooleanField(default=False, help_text='If true, unit_price includes VAT')
    
    # Calculated
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    class Meta:
        ordering = ['id']
    
    def save(self, *args, **kwargs):
        # Derive VAT rate from Tax Code (No Tax Code = 0%)
        if self.tax_code:
            self.vat_rate = self.tax_code.rate
        else:
            self.vat_rate = Decimal('0.00')
        
        gross = self.quantity * self.unit_price
        
        if self.is_vat_inclusive and self.vat_rate > 0:
            # VAT-inclusive: Back-calculate net amount and VAT
            divisor = 1 + (self.vat_rate / 100)
            self.total = (gross / divisor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.vat_amount = (gross - self.total).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            # VAT-exclusive: Standard calculation
            self.total = gross
            self.vat_amount = (self.total * (self.vat_rate / 100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        
        super().save(*args, **kwargs)


# ============ PURCHASE CREDIT NOTE ============

class PurchaseCreditNote(BaseModel):
    """
    Purchase Credit Note - reverses all or part of a vendor bill.
    Accounting:
        Cr Expense / Asset
        Cr VAT Input
        Dr Accounts Payable
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('posted', 'Posted'),
        ('cancelled', 'Cancelled'),
    ]
    
    REASON_CHOICES = [
        ('return', 'Goods Returned'),
        ('discount', 'Discount Received'),
        ('error', 'Bill Error'),
        ('cancelled', 'Order Cancelled'),
        ('other', 'Other'),
    ]
    
    credit_note_number = models.CharField(max_length=50, unique=True, editable=False)
    bill = models.ForeignKey(
        VendorBill,
        on_delete=models.PROTECT,
        related_name='credit_notes'
    )
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.PROTECT,
        related_name='purchase_credit_notes'
    )
    date = models.DateField()
    vendor_credit_note_ref = models.CharField(max_length=100, blank=True, help_text="Vendor's credit note reference")
    reason = models.CharField(max_length=20, choices=REASON_CHOICES, default='return')
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    
    # Amounts
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    # Accounting link
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_credit_notes'
    )
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.credit_note_number} - {self.vendor.name}"
    
    def save(self, *args, **kwargs):
        if not self.credit_note_number:
            self.credit_note_number = generate_number('PCN', PurchaseCreditNote, 'credit_note_number')
        if not self.vendor_id and self.bill_id:
            self.vendor = self.bill.vendor
        super().save(*args, **kwargs)
    
    def calculate_totals(self):
        """Calculate totals from items."""
        items = self.items.all()
        self.subtotal = sum(item.total for item in items)
        self.vat_amount = sum(item.vat_amount for item in items)
        self.total_amount = self.subtotal + self.vat_amount
        self.save(update_fields=['subtotal', 'vat_amount', 'total_amount'])
    
    def post_to_accounting(self, user=None):
        """
        Post credit note to accounting - reverses bill posting.
        Cr Expense (reverses expense)
        Cr VAT Input (reverses VAT recoverable)
        Dr Accounts Payable
        """
        from apps.finance.models import JournalEntry, JournalEntryLine, AccountMapping, FiscalYear

        if self.status != 'draft':
            raise ValidationError("Only draft credit notes can be posted.")

        FiscalYear.validate_posting_allowed(self.date)

        if self.total_amount <= 0:
            raise ValidationError("Credit note amount must be greater than zero.")
        
        # Validate against original bill
        if self.total_amount > self.bill.total_amount:
            raise ValidationError("Credit note cannot exceed original bill amount.")
        
        # Get accounts
        ap_account = AccountMapping.require_account('vendor_bill_payable')
        expense_account = AccountMapping.require_account('vendor_bill_expense')
        vat_account = AccountMapping.require_account('vendor_bill_vat')
        
        if not ap_account:
            raise ValidationError("Accounts Payable account not configured.")
        if not expense_account:
            raise ValidationError("Expense account not configured.")
        
        # Create journal entry
        journal = JournalEntry.objects.create(
            date=self.date,
            reference=self.credit_note_number,
            description=f"Purchase Credit Note: {self.credit_note_number} - {self.vendor.name} (Ref: {self.bill.bill_number})",
            entry_type='standard',
            source_module='purchase',
        )
        
        # Debit Accounts Payable (reduces what we owe)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ap_account,
            description=f"AP Reduction - {self.vendor.name}",
            debit=self.total_amount,
            credit=Decimal('0.00'),
        )
        
        # Credit Expense (reverses expense)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=expense_account,
            description=f"Expense Reversal - {self.credit_note_number}",
            debit=Decimal('0.00'),
            credit=self.subtotal,
        )
        
        # Credit VAT Input (reverses VAT recoverable)
        if self.vat_amount > 0 and vat_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f"VAT Reversal - {self.credit_note_number}",
                debit=Decimal('0.00'),
                credit=self.vat_amount,
            )
        
        journal.calculate_totals()
        journal.post(user)
        
        # Update credit note
        self.journal_entry = journal
        self.status = 'posted'
        self.save()
        
        # Update bill paid amount (credit note reduces payable)
        self.bill.paid_amount += self.total_amount
        if self.bill.paid_amount >= self.bill.total_amount:
            self.bill.status = 'paid'
        elif self.bill.paid_amount > 0:
            self.bill.status = 'partial'
        self.bill.save(update_fields=['paid_amount', 'status'])
        
        return journal


class PurchaseCreditNoteItem(models.Model):
    """
    Line items for purchase credit notes.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - vat_rate is computed from tax_code.rate (read-only, for display)
    - No tax_code = Out of Scope (0% VAT)
    """
    credit_note = models.ForeignKey(
        PurchaseCreditNote,
        on_delete=models.CASCADE,
        related_name='items'
    )
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))
    unit_price = models.DecimalField(max_digits=15, decimal_places=2)
    
    # Tax Code - source of truth for VAT (SAP/Oracle Standard)
    tax_code = models.ForeignKey(
        'finance.TaxCode',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='purchase_credit_note_items',
        help_text='Tax Code determines VAT rate. No selection = Out of Scope (0%)'
    )
    
    # Computed VAT rate from tax_code (read-only, for display/reporting)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    
    # Calculated
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    class Meta:
        ordering = ['id']
    
    def save(self, *args, **kwargs):
        if self.tax_code:
            self.vat_rate = self.tax_code.rate
        else:
            self.vat_rate = Decimal('0.00')

        self.total = self.quantity * self.unit_price
        self.vat_amount = self.total * (self.vat_rate / 100)
        super().save(*args, **kwargs)


# ============ DEBIT NOTES (Vendor Bill reduction) ============

class DebitNote(BaseModel):
    """
    Debit Note — records vendor Tax Credit Note against an original Vendor Bill.
    Reverses AP and input VAT per FTA Art. 63 (period = vendor credit note date).
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('posted', 'Posted'),
    ]

    REASON_CHOICES = [
        ('goods_returned', 'Goods Returned'),
        ('overbilled', 'Overbilled'),
        ('pricing_error', 'Pricing Error'),
        ('vat_error', 'VAT Error'),
        ('supply_cancelled', 'Supply Cancelled'),
        ('other', 'Other'),
    ]

    DEBITABLE_BILL_STATUSES = ('posted', 'paid', 'partial', 'overdue', 'pending')

    number = models.CharField(max_length=50, unique=True, editable=False)
    original_bill = models.ForeignKey(
        VendorBill,
        on_delete=models.PROTECT,
        related_name='debit_notes',
    )
    issue_date = models.DateField()
    vendor_credit_note_ref = models.CharField(max_length=100)
    vendor_credit_note_date = models.DateField()
    reason = models.CharField(max_length=30, choices=REASON_CHOICES, default='goods_returned')
    reason_description = models.TextField(blank=True)
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.PROTECT,
        related_name='debit_notes',
    )
    vendor_trn = models.CharField(max_length=20, blank=True)
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    remaining_bill_value = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Bill balance remaining after this debit note is posted.',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='debit_notes',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_debit_notes',
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.number} - {self.vendor.name}"

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = generate_number(
                'DEBIT_NOTE',
                DebitNote,
                'number',
                year=self.issue_date.year if self.issue_date else None,
            )
        if self.original_bill_id and not self.vendor_id:
            self.vendor = self.original_bill.vendor
        if self.original_bill_id and not self.vendor_trn:
            self.vendor_trn = (self.original_bill.vendor.trn or '')[:20]
        super().save(*args, **kwargs)

    @classmethod
    def posted_total_for_bill(cls, bill, exclude_pk=None):
        qs = cls.objects.filter(original_bill=bill, status='posted')
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        return qs.aggregate(total=models.Sum('total'))['total'] or Decimal('0.00')

    def calculate_totals(self):
        lines = self.lines.all()
        self.subtotal = sum(line.line_total for line in lines)
        self.vat_amount = sum(line.line_vat for line in lines)
        self.total = self.subtotal + self.vat_amount
        self._update_remaining_bill_value()
        self.save(update_fields=['subtotal', 'vat_amount', 'total', 'remaining_bill_value'])

    def _update_remaining_bill_value(self):
        prior_posted = self.posted_total_for_bill(self.original_bill, exclude_pk=self.pk if self.pk else None)
        if self.status == 'posted':
            self.remaining_bill_value = self.original_bill.total_amount - prior_posted - self.total
        else:
            self.remaining_bill_value = self.original_bill.total_amount - prior_posted - self.total

    def clean_bill_eligibility(self):
        bill = self.original_bill
        if bill.status not in self.DEBITABLE_BILL_STATUSES:
            raise ValidationError('Debit notes can only be created against posted vendor bills.')
        if not bill.is_active:
            raise ValidationError('Cannot debit an inactive vendor bill.')

    def validate_totals(self):
        self.clean_bill_eligibility()
        if self.total <= 0:
            raise ValidationError('Debit note amount must be greater than zero.')
        prior_posted = self.posted_total_for_bill(self.original_bill, exclude_pk=self.pk)
        if prior_posted + self.total > self.original_bill.total_amount:
            raise ValidationError(
                f'Total debited amount (AED {prior_posted + self.total:,.2f}) cannot exceed '
                f'original bill total (AED {self.original_bill.total_amount:,.2f}).'
            )
        max_allowed = min(
            self.original_bill.balance,
            self.original_bill.total_amount - prior_posted,
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if self.total > max_allowed:
            raise ValidationError(
                f'Debit note amount AED {self.total:,.2f} exceeds remaining payable balance '
                f'AED {max_allowed:,.2f}.'
            )
        if self.remaining_bill_value < 0:
            raise ValidationError('Debit note exceeds the remaining bill value.')

    @property
    def stock_return_pending(self):
        return (
            self.status == 'posted'
            and self.reason == 'goods_returned'
            and self.original_bill.goods_received
        )

    def _get_credit_account(self):
        from apps.finance.models import AccountMapping, AccountType

        purchase_return = AccountMapping.get_account_or_default('purchase_return', None)
        if purchase_return:
            return purchase_return

        bill = self.original_bill
        if bill.goods_received:
            inventory_account = AccountMapping.get_account_or_default('inventory_asset', None)
            if inventory_account:
                return inventory_account

        if bill.journal_entry_id:
            vat_account = AccountMapping.require_account('vendor_bill_vat')
            debit_lines = bill.journal_entry.lines.filter(debit__gt=0)
            if vat_account:
                debit_lines = debit_lines.exclude(account=vat_account)
            debit_line = debit_lines.first()
            if debit_line:
                return debit_line.account

        return AccountMapping.require_account('vendor_bill_expense')

    def post_to_accounting(self, user=None):
        from apps.finance.models import JournalEntry, JournalEntryLine, AccountMapping, FiscalYear

        if self.status != 'approved':
            raise ValidationError('Only approved debit notes can be posted.')
        if self.reason == 'other' and not (self.reason_description or '').strip():
            raise ValidationError('Reason description is required when reason is Other.')

        self.validate_totals()
        FiscalYear.validate_posting_allowed(self.vendor_credit_note_date)

        ap_account = AccountMapping.require_account('vendor_bill_payable')
        vat_account = AccountMapping.require_account('vendor_bill_vat')
        credit_account = self._get_credit_account()

        if not ap_account:
            raise ValidationError('Accounts Payable account not configured.')
        if not credit_account:
            raise ValidationError('Purchase return / expense account not configured.')
        if self.vat_amount > 0 and not vat_account:
            raise ValidationError('VAT Recoverable account not configured.')

        narration = (
            f"Debit Note {self.number} — Vendor CN {self.vendor_credit_note_ref} "
            f"(Bill {self.original_bill.bill_number})"
        )

        journal = JournalEntry.objects.create(
            date=self.vendor_credit_note_date,
            reference=self.number,
            description=narration,
            entry_type='standard',
            source_module='purchase_debit_note',
        )

        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ap_account,
            description=f"AP Reduction — {self.vendor.name}",
            debit=self.total,
            credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=credit_account,
            description=f"Purchase Return — {self.number}",
            debit=Decimal('0.00'),
            credit=self.subtotal,
        )
        if self.vat_amount > 0 and vat_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f"Input VAT Reversal — {self.number}",
                debit=Decimal('0.00'),
                credit=self.vat_amount,
            )

        journal.calculate_totals()
        journal.post(user)

        self.journal_entry = journal
        self.status = 'posted'
        self._update_remaining_bill_value()
        self.save()

        bill = self.original_bill
        bill.paid_amount += self.total
        if bill.paid_amount >= bill.total_amount:
            bill.status = 'paid'
        elif bill.paid_amount > 0:
            bill.status = 'partial'
        bill.save(update_fields=['paid_amount', 'status'])

        return journal


class DebitNoteLine(models.Model):
    """Line items for purchase debit notes."""

    debit_note = models.ForeignKey(
        DebitNote,
        on_delete=models.CASCADE,
        related_name='lines',
    )
    bill_line = models.ForeignKey(
        VendorBillItem,
        on_delete=models.PROTECT,
        related_name='debit_note_lines',
    )
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))
    unit_price = models.DecimalField(max_digits=15, decimal_places=2)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    line_vat = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    line_total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        ordering = ['id']

    @classmethod
    def posted_quantity_for_bill_line(cls, bill_line, exclude_debit_note_pk=None):
        qs = cls.objects.filter(
            bill_line=bill_line,
            debit_note__status='posted',
        )
        if exclude_debit_note_pk:
            qs = qs.exclude(debit_note_id=exclude_debit_note_pk)
        return qs.aggregate(total=models.Sum('quantity'))['total'] or Decimal('0.00')

    @classmethod
    def remaining_quantity(cls, bill_line, exclude_debit_note_pk=None):
        debited = cls.posted_quantity_for_bill_line(bill_line, exclude_debit_note_pk)
        return bill_line.quantity - debited

    def clean(self):
        remaining = self.remaining_quantity(self.bill_line, exclude_debit_note_pk=self.debit_note_id)
        if self.quantity > remaining:
            raise ValidationError(
                f'Quantity cannot exceed remaining debitable quantity ({remaining}) for this bill line.'
            )
        if self.quantity <= 0:
            raise ValidationError('Quantity must be greater than zero.')

    def save(self, *args, **kwargs):
        self.description = self.description or self.bill_line.description
        self.unit_price = self.bill_line.unit_price
        self.vat_rate = self.bill_line.vat_rate
        self.line_total = self.quantity * self.unit_price
        self.line_vat = self.line_total * (self.vat_rate / Decimal('100'))
        super().save(*args, **kwargs)


# ============ EXPENSE CLAIMS ============
# Employee expense reimbursement - posts to accounting on approval

class ExpenseClaim(BaseModel):
    """
    Employee expense claims - moved from Finance to Purchase module.
    Acts as a purchase transaction (employee as vendor).
    
    Accounting on APPROVAL:
    Dr  Expense Account (per line item)
    Dr  VAT Recoverable (if applicable, with receipt)
    Cr  Employee Payable (liability)
    
    Accounting on PAYMENT:
    Dr  Employee Payable
    Cr  Bank / Cash Account
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('paid', 'Paid'),
        ('reversed', 'Reversed'),
    ]

    claim_number = models.CharField(max_length=50, unique=True, editable=False)
    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='purchase_expense_claims'
    )
    project = models.ForeignKey(
        'projects.Project',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expense_claims',
        help_text='Optional project this claim relates to.',
    )
    claim_date = models.DateField()
    description = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    
    # Totals
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_vat = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    # Approval workflow
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_purchase_claims'
    )
    approved_date = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)
    
    # Journal entry created on approval
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_expense_claims'
    )
    
    # Payment journal entry
    payment_journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expense_claim_payments'
    )
    
    # Bank account for payment
    paid_from_bank = models.ForeignKey(
        'finance.BankAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    # Credit card used for payment (alternative to paid_from_bank)
    paid_from_card = models.ForeignKey(
        'finance.CreditCard',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='expense_claim_payments',
    )
    paid_date = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=100, blank=True)

    # Cheque instrument details (when paid by cheque from a bank account)
    cheque_number = models.CharField(max_length=100, blank=True, default='')
    cheque_bank = models.CharField(max_length=200, blank=True, default='')
    cheque_date = models.DateField(null=True, blank=True)

    # Cheque clearing (post-now-clear-later): a cheque payment posts to a
    # clearing account (PDC Issued) on the payment date, then a separate
    # clearing entry moves it to the bank when the cheque is presented/cleared.
    cheque_cleared = models.BooleanField(default=False)
    cheque_clear_date = models.DateField(null=True, blank=True)
    cheque_clearing_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    # Reversal tracking (set when a paid claim is reversed/voided)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reversed_purchase_claims'
    )
    reversed_date = models.DateTimeField(null=True, blank=True)
    reversal_reason = models.TextField(blank=True)

    class Meta:
        ordering = ['-claim_date', '-created_at']
    
    def __str__(self):
        return f"{self.claim_number} - {self.employee.get_full_name()}"
    
    def save(self, *args, **kwargs):
        if not self.claim_number:
            self.claim_number = generate_number('EXP-CLM', ExpenseClaim, 'claim_number')
        super().save(*args, **kwargs)
    
    def calculate_totals(self):
        """Calculate totals from items."""
        items = self.items.all()
        self.total_amount = sum(item.amount + item.vat_amount for item in items)
        self.total_vat = sum(item.vat_amount for item in items)
        self.save(update_fields=['total_amount', 'total_vat'])

    @property
    def display_description(self):
        """Best available description for lists.

        The claim-level ``description`` is optional and usually left blank
        (detail is entered per line item), so fall back to the line-item
        descriptions, then to the category summary.
        """
        own = (self.description or '').strip()
        if own:
            return own
        line_descs = [
            d.strip()
            for d in self.items.values_list('description', flat=True)
            if d and d.strip()
        ]
        if line_descs:
            # De-duplicate while keeping order.
            seen = []
            for d in line_descs:
                if d not in seen:
                    seen.append(d)
            return ', '.join(seen)
        return self.category_summary

    @property
    def category_summary(self):
        """Distinct expense categories on this claim, as display labels, for lists."""
        mapping = dict(ExpenseClaimItem.CATEGORY_CHOICES)
        seen = []
        for code in self.items.values_list('category', flat=True):
            label = mapping.get(code, code)
            if label and label not in seen:
                seen.append(label)
        return ', '.join(seen)
    
    def post_approval_journal(self, user=None):
        """
        Post journal entry on approval.
        Uses Account Mapping (SAP/Oracle-style Account Determination) for account selection.
        
        Dr  Expense Account (for each line)
        Dr  VAT Recoverable (if applicable)
        Cr  Employee Payable (liability)
        """
        from apps.finance.models import JournalEntry, JournalEntryLine, Account, AccountType, AccountMapping
        
        if self.status != 'approved':
            raise ValidationError("Only approved claims can be posted to accounting.")
        
        if self.journal_entry:
            raise ValidationError("Journal entry already exists for this claim.")
        
        # Get Employee Payable account using Account Mapping (SAP/Oracle standard)
        employee_payable = AccountMapping.require_account('expense_claim_payable')
        if not employee_payable:
            employee_payable = Account.objects.filter(
                account_type=AccountType.LIABILITY, is_active=True, name__icontains='payable'
            ).first()
        if not employee_payable:
            raise ValidationError(
                "Employee Payable account not configured. "
                "Please set up Account Mapping in Finance → Account Mapping."
            )
        
        # Get VAT Recoverable account using Account Mapping
        vat_recoverable = AccountMapping.require_account('expense_claim_vat')
        if not vat_recoverable:
            vat_recoverable = Account.objects.filter(
                account_type=AccountType.ASSET, is_active=True, code__startswith='13'
            ).first()
        
        # Get default expense account using Account Mapping
        default_expense = AccountMapping.require_account('expense_claim_expense')
        if not default_expense:
            default_expense = Account.objects.filter(
                account_type=AccountType.EXPENSE, is_active=True
            ).first()
        
        if not default_expense:
            raise ValidationError(
                "Expense account not configured. "
                "Please set up Account Mapping in Finance → Account Mapping."
            )
        
        # Create journal entry
        journal = JournalEntry.objects.create(
            date=self.claim_date,
            reference=self.claim_number,
            description=f"Expense Claim: {self.claim_number} - {self.employee.get_full_name()}",
            entry_type='standard',
            source_module='expense_claim',
        )
        
        total_expense = Decimal('0.00')
        total_vat = Decimal('0.00')
        
        # Debit each expense line to appropriate account
        # Each line can have its own expense account, fallback to default
        for item in self.items.all():
            expense_account = item.expense_account or default_expense
            
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=expense_account,
                description=f"{item.get_category_display()}: {item.description}",
                debit=item.amount,
                credit=Decimal('0.00'),
            )
            total_expense += item.amount
            
            # Input VAT recoverable whenever the line has a VAT amount (from
            # its tax code). Receipt is for records/audit, not a VAT gate.
            if item.vat_amount > 0 and vat_recoverable:
                JournalEntryLine.objects.create(
                    journal_entry=journal,
                    account=vat_recoverable,
                    description=f"Input VAT - {item.description}",
                    debit=item.vat_amount,
                    credit=Decimal('0.00'),
                )
                total_vat += item.vat_amount
        
        # Credit Employee Payable (total including VAT if claimed)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=employee_payable,
            description=f"Employee Payable - {self.employee.get_full_name()}",
            debit=Decimal('0.00'),
            credit=total_expense + total_vat,
        )
        
        journal.calculate_totals()
        journal.post(user)
        
        self.journal_entry = journal
        self.save(update_fields=['journal_entry'])
        
        return journal
    
    def post_payment_journal(self, bank_account=None, payment_date=None, reference='', user=None, credit_card=None,
                             cheque_number='', cheque_bank='', cheque_date=None):
        """
        Post journal entry on payment.
        Uses Account Mapping (SAP/Oracle-style Account Determination) for account selection.

        Dr  Employee Payable
        Cr  Bank / Cash account   (when paid from a bank/cash account)
          or
        Cr  Credit Card liability (when paid on a company credit card)

        Exactly one funds source must be supplied: `bank_account` OR `credit_card`.
        Paying on a credit card credits the card's LIABILITY account (what the
        company now owes the card issuer) instead of reducing a cash/bank asset.
        """
        from apps.finance.models import JournalEntry, JournalEntryLine, AccountMapping

        if self.status != 'approved':
            raise ValidationError("Only approved claims can be paid.")

        if self.payment_journal_entry:
            raise ValidationError("Payment journal already exists for this claim.")

        if bool(bank_account) == bool(credit_card):
            raise ValidationError("Select exactly one payment source: a bank/cash account or a credit card.")

        # Resolve the funds (credit) account and a human-readable label.
        if credit_card:
            if not credit_card.gl_account:
                raise ValidationError("Credit card has no linked GL account.")
            funds_account = credit_card.gl_account
            funds_label = f"Paid on card {credit_card}"
        else:
            if not bank_account.gl_account:
                raise ValidationError("Bank account has no linked GL account.")
            if cheque_number:
                # Cheque issued: hold in a clearing account (PDC Issued) until
                # the cheque is presented/cleared against the bank.
                funds_account = AccountMapping.get_account_or_default('cheque_clearing_outbound', '2050')
                if not funds_account:
                    raise ValidationError('Cheque clearing account (PDC Issued, 2050) is not configured.')
                funds_label = f"Cheque {cheque_number} issued to {self.employee.get_full_name()} (pending clearing)"
            else:
                funds_account = bank_account.gl_account
                funds_label = f"Payment to {self.employee.get_full_name()}"

        # Clear the same payable that was credited on approval.
        employee_payable = AccountMapping.get_account('expense_claim_clear', raise_error=False)
        if not employee_payable:
            employee_payable = AccountMapping.require_account('expense_claim_payable')

        payment_amount = self.total_amount

        # Create journal entry
        journal = JournalEntry.objects.create(
            date=payment_date,
            reference=reference or f"PAY-{self.claim_number}",
            description=f"Payment: Expense Claim {self.claim_number} - {self.employee.get_full_name()}",
            entry_type='standard',
            source_module='payment',
        )

        # Debit Employee Payable (clear liability)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=employee_payable,
            description=f"Clear Employee Payable - {self.employee.get_full_name()}",
            debit=payment_amount,
            credit=Decimal('0.00'),
        )

        # Credit funds account (Bank/Cash asset, or Credit Card liability)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_account,
            description=funds_label,
            debit=Decimal('0.00'),
            credit=payment_amount,
        )

        journal.calculate_totals()
        journal.post(user)

        self.payment_journal_entry = journal
        self.paid_from_bank = bank_account
        self.paid_from_card = credit_card
        self.paid_date = payment_date
        self.payment_reference = reference
        # Cheque instrument details (only meaningful for a bank cheque payment)
        if bank_account and cheque_number:
            self.cheque_number = cheque_number
            self.cheque_bank = cheque_bank
            self.cheque_date = cheque_date
        else:
            self.cheque_number = ''
            self.cheque_bank = ''
            self.cheque_date = None
        self.status = 'paid'
        self.save(update_fields=[
            'payment_journal_entry', 'paid_from_bank', 'paid_from_card',
            'paid_date', 'payment_reference', 'status',
            'cheque_number', 'cheque_bank', 'cheque_date',
        ])

        return journal

    @property
    def paid_by_cheque(self):
        return bool(self.cheque_number and self.paid_from_bank_id)

    def clear_cheque(self, clear_date, user=None):
        """Move a cleared (presented) cheque from the clearing account to the bank.
            Dr PDC Issued (clearing) → total_amount
            Cr Bank                  → total_amount
        """
        from apps.finance.models import (
            Account, JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )
        if not self.paid_by_cheque:
            raise ValidationError('Only cheque payments can be cleared.')
        if self.status != 'paid':
            raise ValidationError('Pay the claim before clearing the cheque.')
        if self.cheque_cleared:
            raise ValidationError('This cheque has already been cleared.')
        if not clear_date:
            raise ValidationError('Select the date the cheque cleared.')
        if not self.paid_from_bank or not self.paid_from_bank.gl_account:
            raise ValidationError('The payment bank account has no linked GL account.')

        FiscalYear.validate_posting_allowed(clear_date)
        clearing_account = AccountMapping.get_account_or_default('cheque_clearing_outbound', '2050')
        if not clearing_account:
            raise ValidationError('Cheque clearing account (PDC Issued, 2050) is not configured.')
        bank_gl = self.paid_from_bank.gl_account
        Account.ensure_accounts_leaf_for_posting([
            ('cheque clearing', clearing_account),
            ('bank account', bank_gl),
        ])

        journal = JournalEntry.objects.create(
            date=clear_date,
            reference=f'CLR-{self.claim_number}',
            description=f'Cheque cleared: {self.cheque_number} — {self.employee.get_full_name()}',
            entry_type='standard',
            source_module='payment',
            source_id=self.pk,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=clearing_account,
            description=f'Clear cheque {self.cheque_number} — {self.employee.get_full_name()}',
            debit=self.total_amount, credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=bank_gl,
            description=f'Cheque {self.cheque_number} presented from {self.paid_from_bank.name}',
            debit=Decimal('0.00'), credit=self.total_amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.cheque_cleared = True
        self.cheque_clear_date = clear_date
        self.cheque_clearing_journal = journal
        self.save(update_fields=['cheque_cleared', 'cheque_clear_date', 'cheque_clearing_journal'])
        return journal

    def reverse_claim(self, user=None, reason=''):
        """
        Fully reverse a PAID expense claim by backing out BOTH posted journals
        so the General Ledger is completely unwound:

          Payment journal reversal:   Dr Bank / Cr Employee Payable
              -> cash returns, payable restored
          Approval journal reversal:  Cr Expense + Cr Input VAT / Dr Employee Payable
              -> expense removed, INPUT VAT reversed, payable cleared

        Net effect across both reversals: bank made whole, expense and input VAT
        backed out, and Employee Payable nets back to zero.

        Both reversal entries are posted via JournalEntry.reverse(), which mirrors
        the lines (swapping Dr/Cr, VAT line included) and links each reversal to its
        original through JournalEntry.reversal_of for a full audit trail. That method
        also blocks reversal when the original date sits in a filed/locked VAT period
        (use a Credit Note there instead) and when the period/fiscal year is closed.

        The claim then moves to the terminal 'reversed' status. Everything runs in
        one atomic block, so if either journal cannot be reversed nothing changes.
        """
        from django.db import transaction
        from django.utils import timezone

        if self.status != 'paid':
            raise ValidationError("Only paid claims can be reversed.")

        default_reason = reason or f"Reversal of expense claim {self.claim_number}"

        with transaction.atomic():
            # Unwind the payment first (bank/payable), then the approval
            # (expense + input VAT + payable). Order is not critical because both
            # post inside this atomic block, but it reads cleanly.
            if self.payment_journal_entry and self.payment_journal_entry.status == 'posted':
                self.payment_journal_entry.reverse(user=user, reason=default_reason)

            if self.journal_entry and self.journal_entry.status == 'posted':
                self.journal_entry.reverse(user=user, reason=default_reason)

            self.status = 'reversed'
            self.reversed_by = user
            self.reversed_date = timezone.now()
            self.reversal_reason = reason
            self.save(update_fields=[
                'status', 'reversed_by', 'reversed_date', 'reversal_reason'
            ])

        return self


class ExpenseClaimItem(models.Model):
    """
    Individual expense items within a claim.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - VAT is calculated whenever a tax code is selected
    - No tax_code = Out of Scope (0% VAT)
    - has_receipt records whether a receipt/tax invoice was attached (audit),
      and no longer gates the VAT amount
    """
    CATEGORY_CHOICES = [
        ('travel', 'Travel'),
        ('meals', 'Meals & Entertainment'),
        ('accommodation', 'Accommodation'),
        ('transport', 'Transport'),
        ('office', 'Office Supplies'),
        ('communication', 'Communication'),
        ('other', 'Other'),
    ]
    
    expense_claim = models.ForeignKey(
        ExpenseClaim,
        on_delete=models.CASCADE,
        related_name='items'
    )
    date = models.DateField()
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES)
    description = models.CharField(max_length=500)
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    
    # Tax Code - source of truth for VAT (SAP/Oracle Standard)
    tax_code = models.ForeignKey(
        'finance.TaxCode',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='expense_claim_items',
        help_text='Tax Code determines VAT rate. No selection = Out of Scope (0%)'
    )
    
    # Computed VAT amount from tax_code (whenever a tax code is selected)
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    has_receipt = models.BooleanField(default=False)
    receipt = models.FileField(upload_to='expense_receipts/', blank=True, null=True)
    is_non_deductible = models.BooleanField(default=False, help_text="Non-deductible for Corporate Tax")
    
    # Account to post to
    expense_account = models.ForeignKey(
        'finance.Account',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='purchase_expense_items'
    )
    
    class Meta:
        ordering = ['date']
    
    def __str__(self):
        return f"{self.category} - {self.amount}"
    
    def save(self, *args, **kwargs):
        # Derive VAT amount from the Tax Code (No Tax Code = Out of Scope = 0%).
        # VAT is calculated whenever a tax code is selected; the receipt is kept
        # for records/audit and no longer gates the VAT amount.
        if self.tax_code:
            self.vat_amount = (self.amount * (self.tax_code.rate / 100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            self.vat_amount = Decimal('0.00')
        super().save(*args, **kwargs)


# ============ RECURRING EXPENSES ============
# System-generated periodic expenses (rent, utilities, subscriptions, etc.)

class RecurringExpense(BaseModel):
    """
    Recurring Expense setup for periodic expenses.
    Auto-generates expense transactions and posts to accounting.
    
    Examples: Rent, Utilities, Subscriptions, AMC/Maintenance, Insurance
    
    On each cycle execution:
    Dr  Expense Account
    Dr  VAT Recoverable (if applicable)
    Cr  Accounts Payable / Bank (based on configuration)
    """
    FREQUENCY_CHOICES = [
        ('monthly', 'Monthly'),
        ('quarterly', 'Quarterly'),
        ('semi_annual', 'Semi-Annual'),
        ('yearly', 'Yearly'),
    ]
    
    PAYMENT_MODE_CHOICES = [
        ('ap', 'Create Payable (AP)'),
        ('bank', 'Direct Bank Payment'),
    ]
    
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('paused', 'Paused'),
        ('completed', 'Completed'),
    ]
    
    name = models.CharField(max_length=200, help_text="E.g., Office Rent, Internet Subscription")
    vendor = models.ForeignKey(
        Vendor,
        on_delete=models.PROTECT,
        related_name='recurring_expenses'
    )
    expense_account = models.ForeignKey(
        'finance.Account',
        on_delete=models.PROTECT,
        related_name='recurring_expenses',
        help_text="Expense account to debit"
    )
    tax_code = models.ForeignKey(
        'finance.TaxCode',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="VAT Tax Code"
    )
    
    # Amount
    amount = models.DecimalField(max_digits=15, decimal_places=2, help_text="Amount excluding VAT")
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    # Schedule
    frequency = models.CharField(max_length=20, choices=FREQUENCY_CHOICES, default='monthly')
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, help_text="Leave blank for indefinite")
    next_run_date = models.DateField(help_text="Next date to generate expense")
    
    # Payment configuration
    payment_mode = models.CharField(max_length=20, choices=PAYMENT_MODE_CHOICES, default='ap')
    bank_account = models.ForeignKey(
        'finance.BankAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Required if payment mode is Direct Bank"
    )
    
    # Auto-post
    auto_post = models.BooleanField(default=True, help_text="Auto-post journal entry when created")
    
    # Status
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    
    # Tracking
    description = models.TextField(blank=True)
    last_run_date = models.DateField(null=True, blank=True)
    total_generated = models.IntegerField(default=0, help_text="Number of expenses generated")
    
    class Meta:
        ordering = ['name']
    
    def __str__(self):
        return f"{self.name} - {self.vendor.name} ({self.get_frequency_display()})"
    
    def save(self, *args, **kwargs):
        # Calculate total with VAT
        if self.tax_code and self.tax_code.rate > 0:
            self.vat_amount = self.amount * (self.tax_code.rate / 100)
        self.total_amount = self.amount + self.vat_amount
        
        # Set next_run_date if not set
        if not self.next_run_date:
            self.next_run_date = self.start_date
        
        super().save(*args, **kwargs)
    
    def get_next_date(self, from_date):
        """Calculate the next run date based on frequency."""
        from dateutil.relativedelta import relativedelta
        
        if self.frequency == 'monthly':
            return from_date + relativedelta(months=1)
        elif self.frequency == 'quarterly':
            return from_date + relativedelta(months=3)
        elif self.frequency == 'semi_annual':
            return from_date + relativedelta(months=6)
        elif self.frequency == 'yearly':
            return from_date + relativedelta(years=1)
        return from_date
    
    def execute(self, user=None):
        """
        Execute the recurring expense - SAP/Oracle Standard Implementation.
        
        IMPORTANT: Recurring Expense is a TEMPLATE only.
        It generates a VendorBill document that follows normal approval → posting flow.
        The generated document then uses Account Mapping for posting to ledger.
        
        Returns the created RecurringExpenseLog or None if skipped.
        """
        from apps.finance.models import AccountingPeriod, AccountingSettings
        from datetime import date
        
        # Check if active
        if self.status != 'active':
            return None
        
        # Check end date
        if self.end_date and self.next_run_date > self.end_date:
            self.status = 'completed'
            self.save(update_fields=['status'])
            return None
        
        # Check if period is locked (only if auto_post is enabled)
        if self.auto_post:
            period = AccountingPeriod.objects.filter(
                start_date__lte=self.next_run_date,
                end_date__gte=self.next_run_date,
                is_active=True
            ).first()
            
            if period and period.is_locked:
                # Log failure - cannot post to locked period
                log = RecurringExpenseLog.objects.create(
                    recurring_expense=self,
                    execution_date=date.today(),
                    expense_date=self.next_run_date,
                    status='failed',
                    error_message=f"Period {period.name} is locked. Cannot post.",
                )
                return log
        
        # Calculate due date based on vendor terms
        due_date = self.next_run_date + timedelta(days=self.vendor.payment_terms or 30)
        
        # Generate a VendorBill document (SAP/Oracle Standard)
        # The VendorBill follows normal approval → posting flow
        vendor_bill = VendorBill.objects.create(
            vendor=self.vendor,
            vendor_invoice_number=f"REC-{self.pk}-{self.total_generated + 1}",
            bill_date=self.next_run_date,
            due_date=due_date,
            status='draft',  # IMPORTANT: Always starts as draft
            notes=f"Auto-generated from Recurring Expense: {self.name}",
        )
        
        # Create bill item with Tax Code
        VendorBillItem.objects.create(
            bill=vendor_bill,
            description=f"{self.name} - {self.next_run_date.strftime('%B %Y')}",
            quantity=Decimal('1.00'),
            unit_price=self.amount,
            tax_code=self.tax_code,  # Tax Code determines VAT
        )
        
        # Calculate bill totals
        vendor_bill.calculate_totals()
        
        # Store reference to generated bill
        journal_entry = None
        
        # Auto-post if enabled (check both recurring expense setting and global settings)
        if self.auto_post:
            # Check global settings
            accounting_settings = AccountingSettings.get_settings()
            if accounting_settings.auto_post_vendor_bill:
                try:
                    # Post the bill to accounting - this follows normal VendorBill posting flow
                    # which uses Account Mapping for account determination
                    journal_entry = vendor_bill.post_to_accounting(user)
                except Exception as e:
                    log = RecurringExpenseLog.objects.create(
                        recurring_expense=self,
                        execution_date=date.today(),
                        expense_date=self.next_run_date,
                        status='failed',
                        error_message=f"Bill created but failed to post: {str(e)}",
                        vendor_bill=vendor_bill,
                    )
                    return log
        
        # Create success log
        log = RecurringExpenseLog.objects.create(
            recurring_expense=self,
            execution_date=date.today(),
            expense_date=self.next_run_date,
            status='success',
            vendor_bill=vendor_bill,
            journal_entry=journal_entry,
            amount=vendor_bill.total_amount,
        )
        
        # Update recurring expense
        self.last_run_date = self.next_run_date
        self.next_run_date = self.get_next_date(self.next_run_date)
        self.total_generated += 1
        
        # Check if completed after this run
        if self.end_date and self.next_run_date > self.end_date:
            self.status = 'completed'
        
        self.save(update_fields=['last_run_date', 'next_run_date', 'total_generated', 'status'])
        
        return log


class RecurringExpenseLog(models.Model):
    """
    Log of recurring expense executions for audit trail.
    
    SAP/Oracle Standard: Recurring expenses generate VendorBill documents.
    The journal_entry is created when the VendorBill is posted (not directly).
    """
    STATUS_CHOICES = [
        ('success', 'Success'),
        ('failed', 'Failed'),
        ('skipped', 'Skipped'),
    ]
    
    recurring_expense = models.ForeignKey(
        RecurringExpense,
        on_delete=models.CASCADE,
        related_name='logs'
    )
    execution_date = models.DateField()
    expense_date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    error_message = models.TextField(blank=True)
    
    # Generated VendorBill (SAP/Oracle: template generates document)
    vendor_bill = models.ForeignKey(
        'VendorBill',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recurring_expense_logs'
    )
    
    # Journal Entry (set when VendorBill is posted)
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-execution_date', '-created_at']
    
    def __str__(self):
        return f"{self.recurring_expense.name} - {self.expense_date} ({self.status})"

