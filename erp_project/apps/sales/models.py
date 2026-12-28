"""
Sales Models - Estimates and Invoices
All invoice postings create journal entries in accounting as single source of truth.

VAT LOGIC (Tax Code Driven - SAP/Oracle Standard):
- VAT is ALWAYS derived from a TaxCode (no hard-coded percentages)
- No Tax Code = No VAT (Out of Scope)
- Tax Code classification preserved for VAT reporting: Standard, Zero Rated, Exempt, Out of Scope
"""
import uuid

from django.db import models, transaction
from django.conf import settings
from django.core.exceptions import ValidationError
from decimal import Decimal, ROUND_HALF_UP
from apps.core.models import BaseModel
from apps.core.utils import generate_number
from apps.crm.models import Customer
from apps.sales.estimate_numbering import generate_quotation_number


class Estimate(BaseModel):
    """
    Sales estimate (formerly quotation).
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('under_negotiation', 'Under Negotiation'),
        ('quotation_won', 'Quot Won'),
        ('quotation_lost', 'Quot Lost'),
    ]

    #: Estimates allowed to convert to invoice / project (won or internally approved).
    FOLLOW_ON_STATUSES = frozenset({'quotation_won'})

    EDIT_APPROVAL_STATUS_CHOICES = [
        ('none', 'No pending edit review'),
        ('pending', 'Pending edit approval'),
        ('rejected', 'Edit rejected'),
    ]

    DISCOUNT_TYPE_CHOICES = [
        ('none', 'None'),
        ('percent', 'Percentage'),
        ('amount', 'Fixed amount'),
    ]

    SCOPE_CHOICES = [
        ('amc', 'AMC'),
        ('snag', 'Snag'),
        ('amc_fitout', 'AMC Fitout'),
        ('fitout', 'Fitout'),
        ('project', 'Project'),
        ('amc_certification', 'AMC Certification'),
        ('fitout_certification', 'Fitout Certification'),
    ]

    OCCUPANCY_TYPE_CHOICES = [
        ('residential', 'Residential'),
        ('villa', 'Villa'),
        ('commercial', 'Commercial'),
        ('labour_accommodation', 'Labour Accommodation'),
        ('restaurants', 'Restaurants'),
        ('factories_industries', 'Factories/Industries'),
    ]

    TYPE_OF_WORK_CHOICES = [
        ('installation_with_amc', 'Installation with AMC'),
        ('installation_without_amc', 'Installation without AMC'),
        ('amc', 'AMC'),
        ('maintenance', 'Maintenance'),
        ('direct_sale', 'Direct Sale'),
    ]

    LEGACY_SCOPE_OF_WORK_CHOICES = [
        ('two_way_manifold', '2 Way Manifold System'),
        ('four_way_manifold', '4 Way Manifold System'),
        ('central_tank', 'Central Tank System'),
        ('rectification', 'Rectification Work'),
        ('fitout', 'Fitout'),
    ]
    
    estimate_number = models.CharField(max_length=50, unique=True, editable=False)
    customer = models.ForeignKey(
        Customer, 
        on_delete=models.PROTECT, 
        related_name='estimates'
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_estimates',
    )
    prepared_by = models.CharField(max_length=200, blank=True, help_text='Name shown on estimate document')
    document_title = models.CharField(
        max_length=100,
        default='QUOTATION',
        help_text='Heading shown on the quotation PDF title bar',
    )
    project = models.ForeignKey(
        'projects.Project',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estimates',
    )
    scope = models.JSONField(default=list, blank=True, help_text='Legacy scope tags (deprecated)')
    type_of_occupancy = models.CharField(
        max_length=40,
        blank=True,
        default='',
        choices=OCCUPANCY_TYPE_CHOICES,
        verbose_name='Type of occupancy',
    )
    type_of_work = models.CharField(
        max_length=40,
        blank=True,
        default='',
        choices=TYPE_OF_WORK_CHOICES,
        verbose_name='Type of work',
    )
    scope_of_work = models.CharField(
        max_length=200,
        blank=True,
        default='',
        verbose_name='Scope of work',
        help_text='Inventory base group name (main group).',
    )
    date = models.DateField()
    valid_until = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    edit_approval_status = models.CharField(
        max_length=20,
        choices=EDIT_APPROVAL_STATUS_CHOICES,
        default='none',
        help_text='When approval is configured for estimates, edits from non-approvers queue here.',
    )
    edit_approval_submitted_at = models.DateTimeField(null=True, blank=True)
    edit_approval_submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estimate_edit_approval_submissions',
    )
    edit_approval_rejection_reason = models.TextField(blank=True)
    revision_count = models.PositiveIntegerField(
        default=0,
        help_text='Increments when resubmitted for approval after an edit rejection (R1, R2, … on PDF).',
    )
    approval_requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estimate_status_approval_requests',
        help_text='User who last sent the estimate for status approval (Sent).',
    )
    awaiting_resubmit_revision = models.BooleanField(
        default=False,
        help_text='Set when status is rejected; next Mark as Sent bumps revision (R1, R2, …).',
    )
    rejection_reason = models.TextField(
        blank=True,
        help_text='Reason given when the approver rejected this estimate.',
    )
    notes = models.TextField(blank=True, help_text='Internal notes (optional)')
    client_note = models.TextField(blank=True, help_text='Note for the client (shown on estimate)')
    terms_and_conditions = models.TextField(blank=True)

    discount_type = models.CharField(
        max_length=20, choices=DISCOUNT_TYPE_CHOICES, default='none',
    )
    discount_value = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    authorized_signature = models.ImageField(
        upload_to='estimate_signatures/', blank=True, null=True,
        help_text='Authorized signatory image',
    )
    customer_signature = models.ImageField(
        upload_to='estimate_signatures/', blank=True, null=True,
        help_text='Customer signature image (e.g. scan)',
    )
    show_rates_on_pdf = models.BooleanField(
        default=False,
        help_text='If off, PDF shows description and quantity only; totals still show VAT and amount.',
    )
    show_group_totals_on_pdf = models.BooleanField(
        default=False,
        help_text='If on, PDF shows each group heading and a subtotal after its line items.',
    )
    show_brand_name_on_pdf = models.BooleanField(
        default=True,
        help_text='If on, PDF shows the inventory item brand name on each line.',
    )
    show_stamp_on_pdf = models.BooleanField(
        default=True,
        help_text='If on, the company stamp from Settings is printed on the quotation PDF.',
    )
    prices_include_vat = models.BooleanField(
        default=False,
        help_text='If true, entered line rates are VAT-inclusive; VAT is back-calculated.',
    )
    round_off = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Adjustment applied to grand total (e.g. fils rounding)',
    )

    # Calculated fields
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    discount_applied = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text='Last calculated discount amount on subtotal (excl. VAT)',
    )
    public_view_token = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        help_text='Secret token for the customer-facing quotation URL (no login).',
    )
    public_view_count = models.PositiveIntegerField(
        default=0,
        help_text='Number of times the public quotation link was opened.',
    )
    created_client_ip = models.CharField(
        max_length=45,
        blank=True,
        default='',
        help_text='Client IP when this quotation was created (public views from same IP are not counted).',
    )

    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.display_estimate_number} - {self.customer.name}"

    @property
    def revision_label(self):
        """Revision suffix after resubmit post-rejection, e.g. R1."""
        if self.revision_count and self.revision_count > 0:
            return f'R{self.revision_count}'
        return ''

    @property
    def display_estimate_number(self):
        """Quotation / PDF number including revision suffix when applicable."""
        base = self.estimate_number
        label = self.revision_label
        return f'{base}-{label}' if label else base

    def allows_public_view(self):
        """Draft quotations are not shared via the public link."""
        return self.is_active and self.status != 'draft'

    def build_public_view_url(self, request):
        from django.urls import reverse

        if not self.public_view_token:
            return ''
        return request.build_absolute_uri(
            reverse('estimate_public_view', kwargs={'token': self.public_view_token})
        )

    @property
    def display_proforma_number(self):
        return f'PI-{self.display_estimate_number}'

    @property
    def proforma_vat_rate_percent(self):
        from apps.sales.proforma_calculation import resolve_proforma_vat_rate_percent

        return resolve_proforma_vat_rate_percent(self)

    @property
    def proforma_billed_total(self):
        from apps.sales.proforma_calculation import proforma_billed_sums

        return proforma_billed_sums(self)[1]

    @property
    def proforma_remaining_total(self):
        from apps.sales.proforma_calculation import proforma_billing_limits

        return proforma_billing_limits(self)['remaining_total']

    @property
    def proforma_remaining_subtotal(self):
        from apps.sales.proforma_calculation import proforma_billing_limits

        return proforma_billing_limits(self)['remaining_subtotal']

    @property
    def proforma_max_percent(self):
        from apps.sales.proforma_calculation import proforma_billing_limits

        return proforma_billing_limits(self)['max_percent']
    
    def save(self, *args, **kwargs):
        if not self.estimate_number:
            self.estimate_number = generate_quotation_number(
                exclude_pk=self.pk if self.pk else None
            )
        super().save(*args, **kwargs)
    
    def project_budget(self) -> Decimal:
        """
        Proposed project budget when converting this quotation.

        Sum of each line's base unit price (``unit_price`` — inventory selling price
        on the estimate) × quantity, excluding profit markup and VAT.
        """
        total = Decimal('0.00')
        for line in self.items.select_related('inventory_item'):
            base = line.unit_price or Decimal('0')
            if base <= 0 and line.inventory_item_id:
                base = line.inventory_item.selling_price or Decimal('0')
            qty = line.quantity or Decimal('0')
            total += (base * qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def total_cost(self) -> Decimal:
        """Alias for :meth:`project_budget` (historical name)."""
        return self.project_budget()

    def discount_applied_incl_vat(self) -> Decimal:
        """Total discount impact on the grand total (excl. VAT portion + VAT reduction)."""
        if not self.discount_applied or self.discount_applied <= 0:
            return Decimal('0.00')
        items = list(self.items.all())
        if not items:
            return Decimal('0.00')
        vat_without_discount = sum(
            (item.total * item.vat_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            for item in items
        )
        vat_reduction = (vat_without_discount - (self.vat_amount or Decimal('0.00'))).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        return (self.discount_applied + vat_reduction).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def compute_discount_amount(self, subtotal: Decimal) -> Decimal:
        """Discount applied to subtotal (excl. VAT) before tax."""
        subtotal = subtotal if isinstance(subtotal, Decimal) else Decimal(str(subtotal or '0'))
        if self.discount_type == 'percent' and self.discount_value > 0:
            return (subtotal * self.discount_value / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if self.discount_type == 'amount' and self.discount_value > 0:
            return min(self.discount_value, subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return Decimal('0.00')

    @staticmethod
    def allocate_line_discounts(items, subtotal: Decimal, discount_amt: Decimal) -> list[Decimal]:
        """Split header discount across lines proportionally (last line takes rounding remainder)."""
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
        """
        Per-line net (excl. VAT) and VAT after header discount.
        Returns list of (line_net, line_vat) aligned with items.
        """
        items = list(items if items is not None else self.items.all())
        for item in items:
            item.save()
        subtotal = sum((item.total for item in items), Decimal('0.00'))
        discount_amt = self.compute_discount_amount(subtotal)
        allocations = self.allocate_line_discounts(items, subtotal, discount_amt)
        result = []
        for item, line_disc in zip(items, allocations):
            line_net = (item.total - line_disc).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if self.prices_include_vat and item.vat_rate > 0:
                from .vat_pricing import split_line_amounts

                gross_after_disc = (
                    line_net * (Decimal('1') + item.vat_rate / Decimal('100'))
                ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                line_net, line_vat = split_line_amounts(
                    gross_after_disc, item.vat_rate, True
                )
            else:
                line_vat = (line_net * item.vat_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            result.append((line_net, line_vat))
        return result, subtotal, discount_amt

    def build_vat_summary(self) -> dict:
        """VAT breakdown by rate after discount (for PDF / reports)."""
        line_amounts, _, _ = self.discounted_line_amounts()
        items = list(self.items.all())
        summary: dict[float, dict] = {}
        for item, (line_net, line_vat) in zip(items, line_amounts):
            rate = float(item.vat_rate)
            if rate not in summary:
                summary[rate] = {'taxable': Decimal('0.00'), 'vat': Decimal('0.00')}
            summary[rate]['taxable'] += line_net
            summary[rate]['vat'] += line_vat
        return {
            rate: {'taxable': float(vals['taxable']), 'vat': float(vals['vat'])}
            for rate, vals in summary.items()
        }

    def calculate_totals(self):
        """Calculate subtotal, discount (excl. VAT), VAT on discounted net, and grand total."""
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
        self.save(update_fields=['subtotal', 'vat_amount', 'total_amount', 'discount_applied'])

    @property
    def scope_display_labels(self):
        """Human-readable work classification (new fields + legacy scope)."""
        labels = []
        if self.type_of_occupancy:
            labels.append(self.get_type_of_occupancy_display())
        if self.type_of_work:
            labels.append(self.get_type_of_work_display())
        if self.scope_of_work:
            labels.append(self.scope_of_work_label)
        if labels:
            return labels
        if not self.scope:
            return []
        legacy = dict(self.SCOPE_CHOICES)
        return [legacy.get(code, code) for code in self.scope]

    @property
    def scope_of_work_label(self):
        if not self.scope_of_work:
            return ''
        legacy = dict(self.LEGACY_SCOPE_OF_WORK_CHOICES)
        return legacy.get(self.scope_of_work, self.scope_of_work)

    @property
    def has_work_classification(self) -> bool:
        return bool(self.type_of_occupancy or self.type_of_work or self.scope_of_work)

    @property
    def allows_follow_on_conversion(self) -> bool:
        """True when the estimate may be converted to an invoice or project (quotation won only)."""
        return self.status in self.FOLLOW_ON_STATUSES

    def active_invoices(self):
        """Invoices created from this estimate (excluding cancelled)."""
        return self.invoices.exclude(status='cancelled')

    @property
    def primary_invoice(self):
        """Most recent non-cancelled invoice linked to this estimate, if any."""
        return self.active_invoices().order_by('-created_at').first()

    @property
    def has_invoice(self) -> bool:
        return self.active_invoices().exists()

    @property
    def can_create_invoice_from_estimate(self) -> bool:
        """One sales invoice per estimate; use proforma on won quotes for partial billing."""
        return self.allows_follow_on_conversion and not self.has_invoice

    def allows_edit_by(self, user) -> bool:
        from apps.sales.approval_rules import user_can_edit_estimate

        return user_can_edit_estimate(user, self)


class EstimateRevisionSnapshot(models.Model):
    """Frozen copy of an estimate before a revision bump (R1, R2, …)."""

    estimate = models.ForeignKey(
        Estimate,
        on_delete=models.CASCADE,
        related_name='revision_snapshots',
    )
    revision_number = models.PositiveIntegerField(
        default=0,
        help_text='revision_count at snapshot time (0 = original before R1).',
    )
    revision_label = models.CharField(
        max_length=10,
        blank=True,
        help_text='Empty for original; R1, R2, … for revisions.',
    )
    status_at_snapshot = models.CharField(max_length=20, blank=True)
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    snapshot_data = models.JSONField(default=dict, blank=True)
    pdf_file = models.FileField(upload_to='estimate_revisions/', blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estimate_revision_snapshots_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['revision_number', 'created_at']
        verbose_name = 'Estimate revision snapshot'
        verbose_name_plural = 'Estimate revision snapshots'

    def __str__(self):
        return f'{self.estimate.estimate_number} {self.display_title}'

    @property
    def display_title(self):
        if self.revision_number and self.revision_number > 0:
            return f'R{self.revision_number}'
        return 'Original'

    @property
    def display_number(self):
        base = self.estimate.estimate_number
        if self.revision_label:
            return f'{base}-{self.revision_label}'
        return base

    def get_status_at_snapshot_display(self):
        return dict(Estimate.STATUS_CHOICES).get(self.status_at_snapshot, self.status_at_snapshot)


class EstimateProformaInvoice(models.Model):
    """Partial proforma invoice generated from a won quotation (advance / milestone billing)."""

    CHARGE_TYPE_CHOICES = [
        ('percent', 'Percentage of quotation subtotal'),
        ('amount', 'Fixed amount (excl. VAT)'),
    ]

    estimate = models.ForeignKey(
        Estimate,
        on_delete=models.CASCADE,
        related_name='proforma_invoices',
    )
    proforma_number = models.CharField(max_length=80, unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    charge_type = models.CharField(max_length=20, choices=CHARGE_TYPE_CHOICES)
    charge_value = models.DecimalField(max_digits=15, decimal_places=2)
    line_subtotal = models.DecimalField(max_digits=15, decimal_places=2)
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2)
    total_amount = models.DecimalField(max_digits=15, decimal_places=2)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estimate_proforma_invoices_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.proforma_number

    @classmethod
    def allocate_number(cls, estimate) -> str:
        seq = cls.objects.filter(estimate=estimate).count() + 1
        return f'PI-{estimate.display_estimate_number}-{seq:02d}'


class EstimateItem(models.Model):
    """
    Line items for estimates.
    Supports both VAT-exclusive and VAT-inclusive pricing.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - vat_rate is computed from tax_code.rate (read-only, for display)
    - No tax_code = Out of Scope (0% VAT)
    """
    estimate = models.ForeignKey(
        Estimate, 
        on_delete=models.CASCADE, 
        related_name='items'
    )
    group_name = models.CharField(max_length=200, blank=True, help_text='Section / group heading')
    group_qty_multiplier = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('1.00'),
        help_text='Multiplied with line qty for all items sharing this group name.',
    )
    sort_order = models.PositiveIntegerField(default=0)
    inventory_item = models.ForeignKey(
        'inventory.Item',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estimate_lines',
    )
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1.00'))
    unit_price = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        help_text='Base price per unit (before profit).',
    )
    PROFIT_TYPE_CHOICES = [
        ('none', 'None'),
        ('percent', 'Percent'),
        ('amount', 'Amount'),
    ]
    profit_type = models.CharField(max_length=20, choices=PROFIT_TYPE_CHOICES, default='none')
    profit_value = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Per unit: % markup on base, or AED added to base (not total for the whole line).',
    )
    rate = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text='Selling price per unit after profit: Base + profit (AED) or Base × (1 + profit%).',
    )
    
    # Tax Code - source of truth for VAT (SAP/Oracle Standard)
    tax_code = models.ForeignKey(
        'finance.TaxCode',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='estimate_items',
        help_text='Tax Code determines VAT rate. No selection = Out of Scope (0%)'
    )
    
    # Computed VAT rate from tax_code (read-only, for display/reporting)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    is_vat_inclusive = models.BooleanField(default=False, help_text='If true, rate includes VAT')
    
    # Calculated
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    class Meta:
        ordering = ['sort_order', 'id']
    
    def __str__(self):
        return f"{self.description} - {self.quantity}"

    @property
    def effective_quantity(self):
        mult = self.group_qty_multiplier if self.group_qty_multiplier else Decimal('1')
        return (self.quantity * mult).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def compute_rate(self):
        """
        Unit selling price after profit (per unit).
        - none: rate = base
        - percent: rate = base × (1 + profit% / 100)  e.g. base 10 + 100% → 20
        - amount: rate = base + profit (AED per unit)  e.g. base 10 + 100 AED → 110
        """
        base = self.unit_price or Decimal('0')
        pv = self.profit_value or Decimal('0')
        if self.profit_type == 'percent':
            return (base * (Decimal('1') + pv / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if self.profit_type == 'amount':
            return (base + pv).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return base.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    
    def save(self, *args, **kwargs):
        from .vat_pricing import line_uses_inclusive_pricing, split_line_amounts

        self.rate = self.compute_rate()
        # Derive VAT rate from Tax Code (No Tax Code = 0%)
        if self.tax_code:
            self.vat_rate = self.tax_code.rate
        else:
            self.vat_rate = Decimal('0.00')

        gross = self.quantity * self.rate
        inclusive = line_uses_inclusive_pricing(self)
        self.total, self.vat_amount = split_line_amounts(gross, self.vat_rate, inclusive)

        super().save(*args, **kwargs)


class Invoice(BaseModel):
    """
    Sales Invoice model.
    Posts to Accounting: Debit AR, Credit Sales, Credit VAT Payable
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('pending_approval', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('posted', 'Posted'),  # Posted to accounting
        ('sent', 'Sent'),
        ('paid', 'Paid'),
        ('partial', 'Partially Paid'),
        ('overdue', 'Overdue'),
        ('cancelled', 'Cancelled'),
    ]
    PRE_ACCOUNTING_STATUSES = frozenset({
        'draft', 'pending_approval', 'approved', 'rejected',
    })
    POSTABLE_STATUSES = frozenset({'draft', 'approved'})
    APPROVAL_STATUS_CHOICES = [
        ('none', 'Not submitted'),
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    
    invoice_number = models.CharField(max_length=50, unique=True, editable=False)
    estimate = models.ForeignKey(
        Estimate, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name='invoices'
    )
    customer = models.ForeignKey(
        Customer, 
        on_delete=models.PROTECT, 
        related_name='invoices'
    )
    invoice_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    approval_status = models.CharField(
        max_length=20,
        choices=APPROVAL_STATUS_CHOICES,
        default='none',
        help_text='When tax invoice approval is configured, draft invoices must be approved before posting.',
    )
    approval_submitted_at = models.DateTimeField(null=True, blank=True)
    approval_submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoice_approval_submissions',
    )
    approval_rejection_reason = models.TextField(blank=True)
    document_title = models.CharField(
        max_length=100,
        default='TAX INVOICE',
        help_text='Heading shown on the invoice PDF title bar',
    )
    SOURCE_CHOICES = [
        ('standard', 'Standard'),
        ('pos', 'Point of sale'),
    ]
    source = models.CharField(
        max_length=20,
        choices=SOURCE_CHOICES,
        default='standard',
        help_text='How this invoice was created (standard sales vs POS).',
    )
    pos_payment_method = models.CharField(
        max_length=30,
        default='cash',
        help_text='Payment method when created from POS (cash, card, etc.).',
    )
    pos_location = models.CharField(max_length=500, blank=True, default='')
    pos_salesperson_name = models.CharField(max_length=200, blank=True, default='')
    pos_salesperson = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pos_invoices',
        db_column='pos_salesperson_id',
    )
    pos_warehouse = models.ForeignKey(
        'inventory.Warehouse',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pos_invoices',
        db_column='pos_warehouse_id',
    )
    pos_whatsapp_phone = models.CharField(max_length=30, blank=True, default='')
    pos_whatsapp_shared = models.BooleanField(default=False)
    pos_whatsapp_shared_at = models.DateTimeField(null=True, blank=True)
    pos_whatsapp_shared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices_whatsapp_shared',
        db_column='pos_whatsapp_shared_by_id',
    )
    notes = models.TextField(blank=True)
    show_stamp_on_pdf = models.BooleanField(
        default=True,
        help_text='If true, the company stamp from Settings is printed on the invoice PDF.',
    )
    terms_and_conditions = models.TextField(
        blank=True,
        help_text='Terms and conditions printed on the invoice PDF.',
    )
    prepared_by = models.CharField(
        max_length=200,
        blank=True,
        help_text='Name printed under Prepared by on the invoice PDF.',
    )
    prepared_by_signature = models.ImageField(
        upload_to='invoice_signatures/',
        blank=True,
        null=True,
        help_text='Prepared-by signature image.',
    )
    approved_by_name = models.CharField(
        max_length=200,
        blank=True,
        help_text='Name printed under Approved by on the invoice PDF.',
    )
    approved_by_signature = models.ImageField(
        upload_to='invoice_signatures/',
        blank=True,
        null=True,
        help_text='Approved-by signature image.',
    )
    prices_include_vat = models.BooleanField(
        default=False,
        help_text='If true, entered unit prices are VAT-inclusive; VAT is back-calculated.',
    )

    discount_type = models.CharField(
        max_length=20,
        choices=Estimate.DISCOUNT_TYPE_CHOICES,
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
    
    # Link to accounting journal entry (single source of truth)
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sales_invoices'
    )
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.invoice_number} - {self.customer.name}"
    
    def save(self, *args, **kwargs):
        from apps.core.html_text import html_to_plain_breaks

        if not self.invoice_number:
            from .invoice_numbering import generate_sales_invoice_number

            self.invoice_number = generate_sales_invoice_number(
                self.invoice_date,
                exclude_pk=self.pk,
            )
        if self.terms_and_conditions:
            self.terms_and_conditions = html_to_plain_breaks(self.terms_and_conditions)
        super().save(*args, **kwargs)

    def effective_terms_and_conditions(self):
        """Invoice terms if set, otherwise the current default template."""
        from .invoice_terms import invoice_terms_for_pdf

        return invoice_terms_for_pdf(self)
    
    @property
    def balance(self):
        """Calculate outstanding balance."""
        return self.total_amount - self.paid_amount

    def compute_discount_amount(self, subtotal: Decimal) -> Decimal:
        """Discount applied to subtotal (excl. VAT) before tax."""
        subtotal = subtotal if isinstance(subtotal, Decimal) else Decimal(str(subtotal or '0'))
        if self.discount_type == 'percent' and self.discount_value > 0:
            return (subtotal * self.discount_value / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if self.discount_type == 'amount' and self.discount_value > 0:
            return min(self.discount_value, subtotal).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return Decimal('0.00')

    @staticmethod
    def allocate_line_discounts(items, subtotal: Decimal, discount_amt: Decimal) -> list[Decimal]:
        """Split header discount across lines proportionally (last line takes rounding remainder)."""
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
        """
        Per-line net (excl. VAT) and VAT after header discount.
        Returns list of (line_net, line_vat) aligned with items.
        """
        items = list(items if items is not None else self.items.all())
        for item in items:
            item.save()
        subtotal = sum((item.total for item in items), Decimal('0.00'))
        discount_amt = self.compute_discount_amount(subtotal)
        allocations = self.allocate_line_discounts(items, subtotal, discount_amt)
        result = []
        for item, line_disc in zip(items, allocations):
            line_net = (item.total - line_disc).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if self.prices_include_vat and item.vat_rate > 0:
                from .vat_pricing import split_line_amounts

                gross_after_disc = (
                    line_net * (Decimal('1') + item.vat_rate / Decimal('100'))
                ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                line_net, line_vat = split_line_amounts(
                    gross_after_disc, item.vat_rate, True
                )
            else:
                line_vat = (line_net * item.vat_rate / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            result.append((line_net, line_vat))
        return result, subtotal, discount_amt

    def build_vat_summary(self) -> dict:
        """VAT breakdown by rate after discount (for PDF / reports)."""
        line_amounts, _, _ = self.discounted_line_amounts()
        items = list(self.items.all())
        summary: dict[float, dict] = {}
        for item, (line_net, line_vat) in zip(items, line_amounts):
            rate = float(item.vat_rate)
            if rate not in summary:
                summary[rate] = {'taxable': Decimal('0.00'), 'vat': Decimal('0.00')}
            summary[rate]['taxable'] += line_net
            summary[rate]['vat'] += line_vat
        return {
            rate: {'taxable': float(vals['taxable']), 'vat': float(vals['vat'])}
            for rate, vals in summary.items()
        }
    
    def calculate_totals(self):
        """Calculate subtotal, discount, VAT, round-off, and grand total from items."""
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
    
    def _income_credit_lines(self, default_sales, fold_vat_into_default=False):
        """Split net sales across each line's chosen revenue account.

        Lines with no account fall back to ``default_sales``. Round-off (and, if
        there is no VAT account, the VAT amount) is added to the default
        account's bucket. Returns ``(account, description, credit_amount)``
        summing to net sales (plus VAT when folded in) so the journal balances.
        """
        from collections import OrderedDict

        items = list(self.items.select_related('account').all())
        line_amounts, _subtotal, _discount = self.discounted_line_amounts(items)

        buckets = OrderedDict()  # account_pk -> [account, amount]
        for item, (line_net, _line_vat) in zip(items, line_amounts):
            acc = item.account or default_sales
            if acc.pk not in buckets:
                buckets[acc.pk] = [acc, Decimal('0.00')]
            buckets[acc.pk][1] += line_net

        round_off = self.round_off if self.round_off is not None else Decimal('0.00')
        extra = round_off + (self.vat_amount if fold_vat_into_default else Decimal('0.00'))
        if extra:
            if default_sales.pk not in buckets:
                buckets[default_sales.pk] = [default_sales, Decimal('0.00')]
            buckets[default_sales.pk][1] += extra

        result = []
        for acc, amount in buckets.values():
            amount = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if amount == 0:
                continue
            label = 'Sales' if acc.pk == default_sales.pk else acc.name
            result.append((acc, f"{label} - {self.invoice_number}", amount))

        if not result:
            net_sales = (
                self.subtotal - self.discount_applied
                + (self.round_off if self.round_off is not None else Decimal('0.00'))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            result.append((default_sales, f"Sales - {self.invoice_number}", net_sales))
        return result

    @transaction.atomic
    def post_to_accounting(self, user=None):
        """
        Post invoice to accounting and issue its products from stock, all or nothing.
        Uses Account Mapping (SAP/Oracle-style Account Determination) for account selection.
        
        Debit: Accounts Receivable (full amount)
        Credit: Sales Revenue (subtotal)
        Credit: VAT Payable (VAT amount)
        """
        from apps.finance.models import JournalEntry, JournalEntryLine, Account, AccountType, AccountMapping, FiscalYear

        # Lock the row: a double click must not post or deduct stock twice.
        current = Invoice.objects.select_for_update().filter(pk=self.pk).values_list('status', flat=True).first()
        if self.status not in self.POSTABLE_STATUSES or current not in self.POSTABLE_STATUSES:
            raise ValidationError("Only draft or approved invoices can be posted.")

        FiscalYear.validate_posting_allowed(self.invoice_date)

        if self.total_amount <= 0:
            raise ValidationError("Invoice amount must be greater than zero.")

        from .invoice_stock import issue_invoice_stock
        issue_invoice_stock(self, user=user)
        
        # Get accounts using Account Mapping (SAP/Oracle standard)
        # Fallback to hardcoded codes for backward compatibility
        try:
            ar_account = AccountMapping.require_posting_account(
                'sales_invoice_receivable',
                context='sales invoice receivable',
            )
        except ValidationError:
            ar_account = Account.objects.filter(
                account_type=AccountType.ASSET, is_active=True, name__icontains='receivable'
            ).first()
            if not ar_account:
                ar_account = Account.objects.filter(
                    account_type=AccountType.ASSET, is_active=True
                ).first()
            if not ar_account:
                raise ValidationError(
                    "Accounts Receivable account not configured. "
                    "Please set up Account Mapping in Finance → Account Mapping."
                )
            ar_account = Account.resolve_for_posting(
                ar_account,
                transaction_type='sales_invoice_receivable',
                context='sales invoice receivable',
            )

        try:
            sales_account = AccountMapping.require_posting_account(
                'sales_invoice_revenue',
                context='sales invoice revenue',
            )
        except ValidationError:
            sales_account = Account.objects.filter(
                account_type=AccountType.INCOME, is_active=True, name__icontains='sales'
            ).first()
            if not sales_account:
                sales_account = Account.objects.filter(
                    account_type=AccountType.INCOME, is_active=True
                ).first()
            if not sales_account:
                raise ValidationError(
                    "Sales Revenue account not configured. "
                    "Please set up Account Mapping in Finance → Account Mapping."
                )
            sales_account = Account.resolve_for_posting(
                sales_account,
                transaction_type='sales_invoice_revenue',
                context='sales invoice revenue',
            )

        vat_payable_account = AccountMapping.get_account('sales_invoice_vat', raise_error=False)
        if not vat_payable_account:
            vat_payable_account = Account.objects.filter(
                account_type=AccountType.LIABILITY, is_active=True, name__icontains='vat'
            ).first()
        if not vat_payable_account:
            vat_payable_account = Account.objects.filter(
                account_type=AccountType.LIABILITY, is_active=True
            ).first()
        if vat_payable_account:
            vat_payable_account = Account.resolve_for_posting(
                vat_payable_account,
                transaction_type='sales_invoice_vat',
                context='sales invoice VAT',
            )
        
        # Create journal entry
        journal = JournalEntry.objects.create(
            date=self.invoice_date,
            reference=self.invoice_number,
            description=f"Sales Invoice: {self.invoice_number} - {self.customer.name}",
            entry_type='standard',
            source_module='sales',
        )
        
        # Debit Accounts Receivable (total amount incl VAT)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ar_account,
            description=f"AR - {self.customer.name}",
            debit=self.total_amount,
            credit=Decimal('0.00'),
        )
        
        # Credit Sales Revenue — one credit per distinct income account chosen
        # on the lines (blank lines fall back to the default sales account).
        # Net of discount, incl. round-off (added to the default bucket).
        fold_vat_into_default = self.vat_amount > 0 and not vat_payable_account
        for _acc, _desc, _amt in self._income_credit_lines(
            sales_account, fold_vat_into_default=fold_vat_into_default
        ):
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=_acc,
                description=_desc,
                debit=Decimal('0.00'),
                credit=_amt,
            )

        # Credit VAT Payable (if VAT exists and account found)
        if self.vat_amount > 0 and vat_payable_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_payable_account,
                description=f"Output VAT - {self.invoice_number}",
                debit=Decimal('0.00'),
                credit=self.vat_amount,
            )
        
        journal.calculate_totals()
        journal.post(user)
        
        # Link journal to invoice and update status
        self.journal_entry = journal
        self.status = 'posted'
        self.save()

        # Apply any advances the user selected on the create screen (auto-apply
        # on posting). Reverses proportional advance VAT so VAT is not doubled.
        try:
            from apps.advances.pending import apply_pending_customer_applications
            with transaction.atomic():
                self._advance_apply_result = apply_pending_customer_applications(self, user=user)
        except Exception:
            self._advance_apply_result = ([], [])

        return journal


class InvoiceItem(models.Model):
    """
    Line items for invoices.
    Supports both VAT-exclusive and VAT-inclusive pricing.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - vat_rate is computed from tax_code.rate (read-only, for display)
    - No tax_code = Out of Scope (0% VAT)
    """
    invoice = models.ForeignKey(
        Invoice, 
        on_delete=models.CASCADE, 
        related_name='items'
    )
    inventory_item = models.ForeignKey(
        'inventory.Item',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoice_lines',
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
        related_name='invoice_items',
        help_text='Tax Code determines VAT rate. No selection = Out of Scope (0%)'
    )

    # Income/GL account this line posts to. Blank = fall back to the mapped
    # default (sales_invoice_revenue) at posting time.
    account = models.ForeignKey(
        'finance.Account',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='invoice_items',
        help_text='Revenue account this line is booked to. Leave blank to use the default sales account.',
    )

    # Computed VAT rate from tax_code (read-only, for display/reporting)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    is_vat_inclusive = models.BooleanField(default=False, help_text='If true, unit_price includes VAT')
    
    # Calculated
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    
    class Meta:
        ordering = ['id']
    
    def __str__(self):
        return f"{self.description} - {self.quantity}"
    
    def save(self, *args, **kwargs):
        from .vat_pricing import line_uses_inclusive_pricing, split_line_amounts

        # Derive VAT rate from Tax Code (No Tax Code = 0%)
        if self.tax_code:
            self.vat_rate = self.tax_code.rate
        else:
            self.vat_rate = Decimal('0.00')

        gross = self.quantity * self.unit_price
        inclusive = line_uses_inclusive_pricing(self)
        self.total, self.vat_amount = split_line_amounts(gross, self.vat_rate, inclusive)

        super().save(*args, **kwargs)


class SalesCreditNote(BaseModel):
    """
    Sales Credit Note - reverses all or part of an invoice.
    Accounting: 
        Dr Sales Returns / Revenue
        Dr VAT Output
        Cr Accounts Receivable
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('posted', 'Posted'),
        ('cancelled', 'Cancelled'),
    ]
    
    REASON_CHOICES = [
        ('return', 'Goods Returned'),
        ('discount', 'Discount Given'),
        ('error', 'Invoice Error'),
        ('cancelled', 'Order Cancelled'),
        ('other', 'Other'),
    ]
    
    credit_note_number = models.CharField(max_length=50, unique=True, editable=False)
    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.PROTECT,
        related_name='credit_notes'
    )
    customer = models.ForeignKey(
        Customer,
        on_delete=models.PROTECT,
        related_name='sales_credit_notes'
    )
    date = models.DateField()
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
        related_name='sales_credit_notes'
    )
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.credit_note_number} - {self.customer.name}"
    
    def save(self, *args, **kwargs):
        if not self.credit_note_number:
            self.credit_note_number = generate_number('SCN', SalesCreditNote, 'credit_note_number')
        if not self.customer_id and self.invoice_id:
            self.customer = self.invoice.customer
        super().save(*args, **kwargs)
    
    def calculate_totals(self):
        """Calculate totals from items."""
        items = self.items.all()
        self.subtotal = sum(item.total for item in items)
        self.vat_amount = sum(item.vat_amount for item in items)
        self.total_amount = self.subtotal + self.vat_amount
        self.save(update_fields=['subtotal', 'vat_amount', 'total_amount'])

    @classmethod
    def posted_total_for_invoice(cls, invoice, exclude_pk=None):
        qs = cls.objects.filter(invoice=invoice, status='posted')
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        return qs.aggregate(total=models.Sum('total_amount'))['total'] or Decimal('0.00')

    def validate_for_posting(self):
        invoice = self.invoice
        prior_scn = self.posted_total_for_invoice(invoice, exclude_pk=self.pk)
        prior_cn = CreditNote.posted_total_for_invoice(invoice, exclude_pk=None)
        prior_credited = prior_scn + prior_cn
        if prior_credited + self.total_amount > invoice.total_amount:
            raise ValidationError(
                f'Total credited amount (AED {(prior_credited + self.total_amount):,.2f}) '
                f'cannot exceed original invoice total (AED {invoice.total_amount:,.2f}).'
            )
        if invoice.paid_amount + self.total_amount > invoice.total_amount:
            raise ValidationError(
                'Credit note amount exceeds the customer\'s outstanding balance on this invoice. '
                'Issue a refund or on-account credit instead of posting this credit note.'
            )
    
    def post_to_accounting(self, user=None):
        """
        Post credit note to accounting - reverses invoice posting.
        Dr Sales Returns / Revenue
        Dr VAT Output  
        Cr Accounts Receivable
        """
        from apps.finance.models import JournalEntry, JournalEntryLine, Account, AccountMapping, FiscalYear

        if self.status != 'draft':
            raise ValidationError("Only draft credit notes can be posted.")

        FiscalYear.validate_posting_allowed(self.date)

        if self.total_amount <= 0:
            raise ValidationError("Credit note amount must be greater than zero.")

        self.validate_for_posting()
        
        # Get accounts
        ar_account = AccountMapping.require_posting_account(
            'sales_invoice_receivable',
            context='sales invoice receivable',
        )
        sales_account = AccountMapping.require_posting_account(
            'sales_invoice_revenue',
            context='sales invoice revenue',
        )
        vat_account = AccountMapping.get_account('sales_invoice_vat', raise_error=False)
        if vat_account:
            vat_account = Account.resolve_for_posting(
                vat_account,
                transaction_type='sales_invoice_vat',
                context='sales invoice VAT',
            )

        # Create journal entry
        journal = JournalEntry.objects.create(
            date=self.date,
            reference=self.credit_note_number,
            description=f"Sales Credit Note: {self.credit_note_number} - {self.customer.name} (Ref: {self.invoice.invoice_number})",
            entry_type='standard',
            source_module='sales',
        )
        
        # Debit Sales Returns (reverses revenue)
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=sales_account,
            description=f"Sales Return - {self.credit_note_number}",
            debit=self.subtotal,
            credit=Decimal('0.00'),
        )
        
        # Debit VAT Output (reverses VAT)
        if self.vat_amount > 0 and vat_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f"VAT Reversal - {self.credit_note_number}",
                debit=self.vat_amount,
                credit=Decimal('0.00'),
            )
        
        # Credit Accounts Receivable
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ar_account,
            description=f"AR Reduction - {self.customer.name}",
            debit=Decimal('0.00'),
            credit=self.total_amount,
        )
        
        journal.calculate_totals()
        journal.post(user)
        
        # Update credit note
        self.journal_entry = journal
        self.status = 'posted'
        self.save()
        
        # Update invoice paid amount (credit note reduces receivable)
        self.invoice.paid_amount += self.total_amount
        if self.invoice.paid_amount >= self.invoice.total_amount:
            self.invoice.status = 'paid'
        elif self.invoice.paid_amount > 0:
            self.invoice.status = 'partial'
        self.invoice.save(update_fields=['paid_amount', 'status'])
        
        return journal


class SalesCreditNoteItem(models.Model):
    """
    Line items for sales credit notes.
    
    VAT LOGIC (Tax Code Driven):
    - tax_code FK is the source of truth for VAT
    - vat_rate is computed from tax_code.rate (read-only, for display)
    - No tax_code = Out of Scope (0% VAT)
    """
    credit_note = models.ForeignKey(
        SalesCreditNote,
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
        related_name='sales_credit_note_items',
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
        # Derive VAT rate from Tax Code (No Tax Code = 0%)
        if self.tax_code:
            self.vat_rate = self.tax_code.rate
        else:
            self.vat_rate = Decimal('0.00')
        
        self.total = self.quantity * self.unit_price
        self.vat_amount = self.total * (self.vat_rate / 100)
        super().save(*args, **kwargs)


# ============ TAX CREDIT NOTES (FTA) ============

class CreditNote(BaseModel):
    """
    UAE FTA Tax Credit Note — reduces/cancels part or all of a sales invoice.
    """
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('posted', 'Posted'),
    ]

    REASON_CHOICES = [
        ('goods_returned', 'Goods Returned'),
        ('post_sale_discount', 'Post-Sale Discount'),
        ('pricing_error', 'Pricing Error'),
        ('vat_error', 'VAT Error'),
        ('supply_cancelled', 'Supply Cancelled'),
        ('other', 'Other'),
    ]

    CREDIT_TYPE_CHOICES = [
        ('full', 'Full'),
        ('partial', 'Partial'),
    ]

    CREDITABLE_INVOICE_STATUSES = ('posted', 'sent', 'paid', 'partial', 'overdue')

    number = models.CharField(max_length=50, unique=True, editable=False)
    original_invoice = models.ForeignKey(
        Invoice,
        on_delete=models.PROTECT,
        related_name='tax_credit_notes',
    )
    issue_date = models.DateField()
    trigger_event_date = models.DateField()
    reason = models.CharField(max_length=30, choices=REASON_CHOICES, default='goods_returned')
    reason_description = models.TextField(blank=True)
    credit_type = models.CharField(max_length=10, choices=CREDIT_TYPE_CHOICES, default='partial')
    customer = models.ForeignKey(
        'crm.Customer',
        on_delete=models.PROTECT,
        related_name='credit_notes',
    )
    customer_trn = models.CharField(max_length=20, blank=True)
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vat_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    remaining_invoice_value = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    late_issuance = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sales_tax_credit_notes',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_credit_notes',
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.number} - {self.customer.name}"

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = generate_number(
                'CREDIT_NOTE',
                CreditNote,
                'number',
                year=self.issue_date.year if self.issue_date else None,
            )
        if self.original_invoice_id and not self.customer_id:
            self.customer = self.original_invoice.customer
        if self.original_invoice_id and not self.customer_trn:
            self.customer_trn = (self.original_invoice.customer.trn or '')[:20]
        self._update_late_issuance()
        super().save(*args, **kwargs)

    def _update_late_issuance(self):
        if self.issue_date and self.trigger_event_date:
            self.late_issuance = (self.issue_date - self.trigger_event_date).days > 14

    @classmethod
    def posted_total_for_invoice(cls, invoice, exclude_pk=None):
        qs = cls.objects.filter(original_invoice=invoice, status='posted')
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        return qs.aggregate(total=models.Sum('total'))['total'] or Decimal('0.00')

    def calculate_totals(self):
        lines = self.lines.all()
        self.subtotal = sum(line.line_total for line in lines)
        self.vat_amount = sum(line.line_vat for line in lines)
        self.total = self.subtotal + self.vat_amount
        self._update_credit_type()
        self._update_remaining_invoice_value()
        self._update_late_issuance()
        self.save(update_fields=[
            'subtotal', 'vat_amount', 'total', 'credit_type',
            'remaining_invoice_value', 'late_issuance',
        ])

    def _update_credit_type(self):
        prior_posted = self.posted_total_for_invoice(
            self.original_invoice,
            exclude_pk=self.pk if self.pk else None,
        )
        remaining_creditable = self.original_invoice.total_amount - prior_posted
        if self.total >= remaining_creditable and remaining_creditable > 0:
            self.credit_type = 'full'
        else:
            self.credit_type = 'partial'

    def _update_remaining_invoice_value(self):
        prior_posted = self.posted_total_for_invoice(
            self.original_invoice,
            exclude_pk=self.pk if self.pk else None,
        )
        self.remaining_invoice_value = self.original_invoice.total_amount - prior_posted - self.total

    def clean_invoice_eligibility(self):
        invoice = self.original_invoice
        if invoice.status not in self.CREDITABLE_INVOICE_STATUSES:
            raise ValidationError('Credit notes can only be created against posted invoices.')
        if not invoice.is_active:
            raise ValidationError('Cannot credit an inactive invoice.')

    def validate_totals(self):
        self.clean_invoice_eligibility()
        if self.reason == 'other' and not (self.reason_description or '').strip():
            raise ValidationError('Reason description is required when reason is Other.')
        if self.total <= 0:
            raise ValidationError('Credit note amount must be greater than zero.')
        prior_scn = SalesCreditNote.posted_total_for_invoice(
            self.original_invoice, exclude_pk=None,
        )
        prior_posted = self.posted_total_for_invoice(self.original_invoice, exclude_pk=self.pk)
        prior_credited = prior_scn + prior_posted
        if prior_credited + self.total > self.original_invoice.total_amount:
            raise ValidationError(
                f'Total credited amount (AED {prior_credited + self.total:,.2f}) cannot exceed '
                f'original invoice total (AED {self.original_invoice.total_amount:,.2f}).'
            )
        if self.original_invoice.paid_amount + self.total > self.original_invoice.total_amount:
            raise ValidationError(
                'Credit note amount exceeds the customer\'s outstanding balance on this invoice. '
                'Issue a refund or on-account credit instead of posting this credit note.'
            )
        if self.remaining_invoice_value < 0:
            raise ValidationError('Credit note exceeds the remaining invoice value.')

    def post_to_accounting(self, user=None):
        from apps.finance.models import JournalEntry, JournalEntryLine, Account, AccountMapping, FiscalYear

        if self.status != 'approved':
            raise ValidationError('Only approved credit notes can be posted.')

        self.validate_totals()
        FiscalYear.validate_posting_allowed(self.issue_date)

        sales_return = AccountMapping.get_account_or_default('sales_return', None)
        if not sales_return:
            sales_return = AccountMapping.require_posting_account(
                'sales_invoice_revenue',
                context='sales invoice revenue',
            )
        else:
            sales_return = Account.resolve_for_posting(
                sales_return,
                transaction_type='sales_return',
                context='sales return',
            )
        ar_account = AccountMapping.require_posting_account(
            'sales_invoice_receivable',
            context='sales invoice receivable',
        )
        vat_account = AccountMapping.get_account('sales_invoice_vat', raise_error=False)
        if vat_account:
            vat_account = Account.resolve_for_posting(
                vat_account,
                transaction_type='sales_invoice_vat',
                context='sales invoice VAT',
            )

        if not sales_return:
            raise ValidationError('Sales return / revenue account not configured.')
        if self.vat_amount > 0 and not vat_account:
            raise ValidationError('VAT Payable account not configured.')

        narration = (
            f"Tax Credit Note {self.number} — Invoice {self.original_invoice.invoice_number} "
            f"({self.customer.name})"
        )

        journal = JournalEntry.objects.create(
            date=self.issue_date,
            reference=self.number,
            description=narration,
            entry_type='standard',
            source_module='sales_credit_note',
        )

        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=sales_return,
            description=f"Sales Return — {self.number}",
            debit=self.subtotal,
            credit=Decimal('0.00'),
        )
        if self.vat_amount > 0 and vat_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f"Output VAT Reversal — {self.number}",
                debit=self.vat_amount,
                credit=Decimal('0.00'),
            )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=ar_account,
            description=f"AR Reduction — {self.customer.name}",
            debit=Decimal('0.00'),
            credit=self.total,
        )

        journal.calculate_totals()
        journal.post(user)

        self.journal_entry = journal
        self.status = 'posted'
        self._update_remaining_invoice_value()
        self.save()

        invoice = self.original_invoice
        invoice.paid_amount += self.total
        if invoice.paid_amount >= invoice.total_amount:
            invoice.status = 'paid'
        elif invoice.paid_amount > 0:
            invoice.status = 'partial'
        invoice.save(update_fields=['paid_amount', 'status'])

        return journal


class CreditNoteLine(models.Model):
    """Line items for FTA tax credit notes."""

    credit_note = models.ForeignKey(
        CreditNote,
        on_delete=models.CASCADE,
        related_name='lines',
    )
    invoice_line = models.ForeignKey(
        InvoiceItem,
        on_delete=models.PROTECT,
        related_name='credit_note_lines',
        null=True,
        blank=True,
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
    def posted_quantity_for_invoice_line(cls, invoice_line, exclude_credit_note_pk=None):
        qs = cls.objects.filter(
            invoice_line=invoice_line,
            credit_note__status='posted',
        )
        if exclude_credit_note_pk:
            qs = qs.exclude(credit_note_id=exclude_credit_note_pk)
        return qs.aggregate(total=models.Sum('quantity'))['total'] or Decimal('0.00')

    @classmethod
    def remaining_quantity(cls, invoice_line, exclude_credit_note_pk=None):
        credited = cls.posted_quantity_for_invoice_line(invoice_line, exclude_credit_note_pk)
        return invoice_line.quantity - credited

    def save(self, *args, **kwargs):
        if self.invoice_line_id:
            self.description = self.description or self.invoice_line.description
            self.unit_price = self.invoice_line.unit_price
            self.vat_rate = self.invoice_line.vat_rate
            gross = self.quantity * self.unit_price
            if self.invoice_line.is_vat_inclusive and self.vat_rate > 0:
                divisor = 1 + (self.vat_rate / Decimal('100'))
                self.line_total = (gross / divisor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                self.line_vat = (gross - self.line_total).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            else:
                self.line_total = gross
                self.line_vat = (self.line_total * (self.vat_rate / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        elif self.line_total is None or self.line_vat is None:
            gross = self.quantity * self.unit_price
            self.line_total = gross.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.line_vat = (self.line_total * (self.vat_rate / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        super().save(*args, **kwargs)

