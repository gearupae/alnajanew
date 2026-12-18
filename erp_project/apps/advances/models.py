"""
Advances — Customer Advance, Vendor Advance, Security Cheque Outward

All models post journal entries using existing JournalEntry + JournalEntryLine
and AccountMapping exactly as other modules do.
"""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.models import BaseModel
from apps.core.utils import generate_number


# ---------------------------------------------------------------------------
# MODULE 1 — Customer Advance
# ---------------------------------------------------------------------------

class CustomerAdvance(BaseModel):
    """
    Advance received from a customer before invoicing.

    On POST:
        Dr Bank                   (total_amount)
        Cr VAT Payable            (vat_amount)
        Cr Customer Advance 2310  (amount)

    On Apply to Invoice:
        Dr Customer Advance 2310  (amount_applied)
        Cr Accounts Receivable    (amount_applied)
    """

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('posted', 'Posted'),
    ]

    advance_number = models.CharField(max_length=60, unique=True, editable=False)
    customer = models.ForeignKey(
        'crm.Customer',
        on_delete=models.PROTECT,
        related_name='customer_advances',
    )
    project = models.ForeignKey(
        'projects.Project',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='customer_advances',
        help_text='Optional project this advance relates to.',
    )
    date = models.DateField()
    reference = models.CharField(max_length=200, blank=True)
    bank_account = models.ForeignKey(
        'finance.BankAccount',
        on_delete=models.PROTECT,
        related_name='customer_advances',
        null=True, blank=True,
        help_text='Bank account the advance was received into (not used for cash).',
    )
    # Cash GL account the advance was received into (cash method only).
    cash_account = models.ForeignKey(
        'finance.Account',
        on_delete=models.PROTECT,
        related_name='customer_advance_cash_receipts',
        null=True, blank=True,
        limit_choices_to={'is_cash_account': True},
        help_text='Cash/petty-cash GL account the advance was received into.',
    )

    # How the advance was received (the cheque fields are instrument details
    # only — a cheque is still deposited into the selected bank account).
    PAYMENT_METHOD_CHOICES = [
        ('bank', 'Bank Transfer'),
        ('cash', 'Cash'),
        ('cheque', 'Cheque'),
    ]
    payment_method = models.CharField(
        max_length=20, choices=PAYMENT_METHOD_CHOICES, default='bank',
    )
    cheque_number = models.CharField(max_length=100, blank=True, default='')
    cheque_bank = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Bank the cheque is drawn on',
    )
    cheque_date = models.DateField(null=True, blank=True)

    # Cheque clearing (post-now-clear-later): a cheque advance posts to a
    # clearing account (PDC / Cheques in Hand) on the document date, then a
    # separate clearing entry moves it to the bank when the cheque clears.
    cheque_cleared = models.BooleanField(default=False)
    cheque_clear_date = models.DateField(null=True, blank=True)
    cheque_clearing_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    # Amounts
    amount = models.DecimalField(max_digits=15, decimal_places=2, help_text='Amount excluding VAT')
    vat_amount = models.DecimalField(
        max_digits=15, decimal_places=2,
        default=Decimal('0.00'),
        help_text='VAT 5% — auto-calculated but editable',
    )
    total_amount = models.DecimalField(
        max_digits=15, decimal_places=2,
        default=Decimal('0.00'),
        help_text='amount + vat_amount (calculated)',
    )
    applied_amount = models.DecimalField(
        max_digits=15, decimal_places=2,
        default=Decimal('0.00'),
        help_text='Total applied to invoices so far',
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    notes = models.TextField(blank=True)

    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='customer_advance_receipts',
    )

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = 'Customer Advance'
        verbose_name_plural = 'Customer Advances'

    def __str__(self):
        return f'{self.advance_number} — {self.customer.name}'

    @property
    def balance(self):
        """Unapplied amount (on Customer Advance account 2310)."""
        return (self.amount - self.applied_amount).quantize(Decimal('0.01'))

    def save(self, *args, **kwargs):
        if not self.advance_number:
            self.advance_number = generate_number('CUSTOMER_ADVANCE', CustomerAdvance, 'advance_number')
        self.total_amount = (self.amount + self.vat_amount).quantize(Decimal('0.01'))
        super().save(*args, **kwargs)
        if self.project_id and self.is_active:
            from apps.projects.operation_access import maybe_auto_approve_project_financial_unlock

            maybe_auto_approve_project_financial_unlock(self.project)

    def post_to_accounting(self, user=None):
        """
        Post receipt journal:
            Dr Bank               → total_amount
            Cr VAT Payable        → vat_amount
            Cr Customer Advance   → amount  (2310)
        """
        from apps.finance.models import (
            Account, JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )

        if self.status != 'draft':
            raise ValidationError('Only draft advances can be posted.')
        if self.total_amount <= 0:
            raise ValidationError('Amount must be greater than zero.')

        # Resolve the account the money was received into (debit leg).
        if self.payment_method == 'cash':
            if not self.cash_account:
                raise ValidationError('Select the cash account the advance was received into.')
            funds_gl = self.cash_account
            funds_desc = f'Cash advance from {self.customer.name}'
        else:
            if not self.bank_account:
                raise ValidationError('Select the bank account the advance was received into.')
            if not self.bank_account.gl_account:
                raise ValidationError('Bank account has no linked GL account. Configure in Finance → Bank Accounts.')
            if self.payment_method == 'cheque':
                # Cheque received: hold in a clearing account until it clears.
                funds_gl = AccountMapping.get_account_or_default('cheque_clearing_inbound', '1050')
                if not funds_gl:
                    raise ValidationError('Cheque clearing account (PDC / Cheques in Hand, 1050) is not configured.')
                funds_desc = f'Cheque {self.cheque_number} received from {self.customer.name} (pending clearing)'
            else:
                funds_gl = self.bank_account.gl_account
                funds_desc = f'Advance from {self.customer.name}'

        FiscalYear.validate_posting_allowed(self.date)

        adv_account = AccountMapping.require_account(
            'customer_advance_liability',
            not_configured_message=(
                'Customer Advance liability account is not mapped. '
                'Configure customer_advance_liability in Finance → Account Mapping.'
            ),
        )
        vat_account = None
        if self.vat_amount > 0:
            vat_account = AccountMapping.require_account('sales_invoice_vat')

        Account.ensure_accounts_leaf_for_posting([
            ('receipt account', funds_gl),
            ('customer advance liability', adv_account),
            ('output VAT', vat_account),
        ])
        bank_gl = funds_gl

        journal = JournalEntry.objects.create(
            date=self.date,
            reference=self.advance_number,
            description=f'Customer Advance Receipt: {self.advance_number} — {self.customer.name}',
            entry_type='standard',
            source_module='sales',
            source_id=self.pk,
        )

        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=bank_gl,
            description=f'Advance from {self.customer.name}',
            debit=self.total_amount,
            credit=Decimal('0.00'),
        )
        if self.vat_amount > 0 and vat_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f'Output VAT — {self.advance_number}',
                debit=Decimal('0.00'),
                credit=self.vat_amount,
            )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=adv_account,
            description=f'Customer Advance — {self.customer.name}',
            debit=Decimal('0.00'),
            credit=self.amount,
        )

        journal.calculate_totals()
        journal.post(user)

        self.journal_entry = journal
        self.status = 'posted'
        self.save(update_fields=['journal_entry', 'status'])
        return journal

    def clear_cheque(self, clear_date, user=None):
        """Move a cleared cheque from the clearing account into the bank.
            Dr Bank                            → total_amount
            Cr PDC / Cheques in Hand (clearing) → total_amount
        """
        from apps.finance.models import (
            Account, JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )
        if self.payment_method != 'cheque':
            raise ValidationError('Only cheque advances can be cleared.')
        if self.status != 'posted':
            raise ValidationError('Post the advance before clearing the cheque.')
        if self.cheque_cleared:
            raise ValidationError('This cheque has already been cleared.')
        if not clear_date:
            raise ValidationError('Select the date the cheque cleared.')
        if not self.bank_account or not self.bank_account.gl_account:
            raise ValidationError('Select the bank account (with a linked GL account) before clearing.')

        FiscalYear.validate_posting_allowed(clear_date)
        clearing_account = AccountMapping.get_account_or_default('cheque_clearing_inbound', '1050')
        if not clearing_account:
            raise ValidationError('Cheque clearing account (PDC / Cheques in Hand, 1050) is not configured.')
        bank_gl = self.bank_account.gl_account
        Account.ensure_accounts_leaf_for_posting([
            ('bank account', bank_gl),
            ('cheque clearing', clearing_account),
        ])

        journal = JournalEntry.objects.create(
            date=clear_date,
            reference=f'CLR-{self.advance_number}',
            description=f'Cheque cleared: {self.cheque_number} — {self.customer.name}',
            entry_type='standard',
            source_module='sales',
            source_id=self.pk,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=bank_gl,
            description=f'Cheque {self.cheque_number} cleared into {self.bank_account.name}',
            debit=self.total_amount, credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=clearing_account,
            description=f'Clear cheque {self.cheque_number} — {self.customer.name}',
            debit=Decimal('0.00'), credit=self.total_amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.cheque_cleared = True
        self.cheque_clear_date = clear_date
        self.cheque_clearing_journal = journal
        self.save(update_fields=['cheque_cleared', 'cheque_clear_date', 'cheque_clearing_journal'])
        return journal


class CustomerAdvanceAttachment(BaseModel):
    """Files linked to a customer advance (e.g. cheque scan, receipt)."""
    advance = models.ForeignKey(
        CustomerAdvance, on_delete=models.CASCADE, related_name='attachments',
    )
    file = models.FileField(upload_to='customer_advance_attachments/%Y/%m/')
    filename = models.CharField(max_length=255, blank=True, help_text='Original filename for display')

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.filename or (self.file.name if self.file else str(self.pk))


class CustomerAdvanceApplication(BaseModel):
    """
    Application of a customer advance against a posted invoice.

    Journal (net N, proportional VAT V = N × advance.vat_amount / advance.amount):
        Dr Customer Advance 2310  → N
        Dr VAT Payable            → V  (reverses advance VAT; invoice re-charges it)
        Cr Accounts Receivable    → N + V
    """
    advance = models.ForeignKey(
        CustomerAdvance,
        on_delete=models.PROTECT,
        related_name='applications',
    )
    invoice = models.ForeignKey(
        'sales.Invoice',
        on_delete=models.PROTECT,
        related_name='advance_applications',
    )
    date = models.DateField()
    amount_applied = models.DecimalField(max_digits=15, decimal_places=2)
    notes = models.TextField(blank=True)
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='customer_advance_applications',
    )

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = 'Customer Advance Application'

    def __str__(self):
        return f'{self.advance.advance_number} → {self.invoice.invoice_number}'

    def apply(self, user=None):
        from django.db import transaction
        from django.db.models import F
        from apps.finance.models import (
            JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )
        from apps.sales.models import Invoice

        if self.journal_entry_id:
            raise ValidationError('Already applied.')

        with transaction.atomic():
            app = CustomerAdvanceApplication.objects.select_for_update().get(pk=self.pk)
            if app.journal_entry_id:
                raise ValidationError('Already applied.')

            advance = CustomerAdvance.objects.select_for_update().get(pk=app.advance_id)
            invoice = Invoice.objects.select_for_update().get(pk=app.invoice_id)

            if advance.status != 'posted':
                raise ValidationError('Advance must be posted before applying.')
            if invoice.status not in ('posted', 'sent', 'partial', 'overdue'):
                raise ValidationError('Invoice must be posted before applying advance.')
            if app.amount_applied <= 0:
                raise ValidationError('Amount to apply must be greater than zero.')

            advance_balance = (advance.amount - advance.applied_amount).quantize(Decimal('0.01'))
            if app.amount_applied > advance_balance:
                raise ValidationError(
                    f'Amount exceeds advance balance (AED {advance_balance:,.2f}).'
                )

            net_applied = app.amount_applied.quantize(Decimal('0.01'))
            if advance.amount > 0 and advance.vat_amount > 0:
                vat_applied = (
                    net_applied * advance.vat_amount / advance.amount
                ).quantize(Decimal('0.01'))
            else:
                vat_applied = Decimal('0.00')
            gross_applied = (net_applied + vat_applied).quantize(Decimal('0.01'))

            inv_balance = (invoice.total_amount - invoice.paid_amount).quantize(Decimal('0.01'))
            if gross_applied > inv_balance:
                raise ValidationError(
                    f'Application total AED {gross_applied:,.2f} (incl. VAT) exceeds '
                    f'invoice balance due (AED {inv_balance:,.2f}).'
                )

            FiscalYear.validate_posting_allowed(app.date)

            adv_account = AccountMapping.require_account('customer_advance_liability')
            ar_account = AccountMapping.require_account('sales_invoice_receivable')
            vat_account = AccountMapping.require_account('sales_invoice_vat')

            if not adv_account:
                raise ValidationError('Customer Advance (2310) account not configured.')
            if not ar_account:
                raise ValidationError('Accounts Receivable (1200) account not configured.')

            journal = JournalEntry.objects.create(
                date=app.date,
                reference=f'CA-APP-{advance.advance_number}',
                description=(
                    f'Advance Application: {advance.advance_number} → '
                    f'{invoice.invoice_number} — {advance.customer.name}'
                ),
                entry_type='standard',
                source_module='sales',
                source_id=advance.pk,
            )

            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=adv_account,
                description=f'Apply advance {advance.advance_number}',
                debit=net_applied,
                credit=Decimal('0.00'),
            )
            if vat_applied > 0 and vat_account:
                JournalEntryLine.objects.create(
                    journal_entry=journal,
                    account=vat_account,
                    description=f'Reverse advance VAT — {advance.advance_number}',
                    debit=vat_applied,
                    credit=Decimal('0.00'),
                )
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=ar_account,
                description=f'AR clearing — {invoice.invoice_number}',
                debit=Decimal('0.00'),
                credit=gross_applied,
            )

            journal.calculate_totals()
            journal.post(user)

            app.journal_entry = journal
            app.save(update_fields=['journal_entry'])

            CustomerAdvance.objects.filter(pk=advance.pk).update(
                applied_amount=F('applied_amount') + net_applied,
            )
            new_paid = (invoice.paid_amount + gross_applied).quantize(Decimal('0.01'))
            new_status = 'paid' if new_paid >= invoice.total_amount else 'partial'
            Invoice.objects.filter(pk=invoice.pk).update(
                paid_amount=F('paid_amount') + gross_applied,
                status=new_status,
            )

        self.refresh_from_db()
        return journal


# ---------------------------------------------------------------------------
# MODULE 2 — Vendor Advance
# ---------------------------------------------------------------------------

class VendorAdvance(BaseModel):
    """
    Advance paid to a vendor before goods/services are billed.

    On POST:
        Dr Advance to Vendor 1300  → amount
        Cr Bank                    → amount
        (NO VAT)

    On Apply to Bill:
        Dr Accounts Payable 2000   → amount_applied
        Cr Advance to Vendor 1300  → amount_applied
    """

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('posted', 'Posted'),
    ]

    advance_number = models.CharField(max_length=60, unique=True, editable=False)
    vendor = models.ForeignKey(
        'purchase.Vendor',
        on_delete=models.PROTECT,
        related_name='vendor_advances',
    )
    date = models.DateField()
    reference = models.CharField(max_length=200, blank=True)
    bank_account = models.ForeignKey(
        'finance.BankAccount',
        on_delete=models.PROTECT,
        related_name='vendor_advances',
        null=True, blank=True,
        help_text='Bank/cash account the advance was paid from (not used for credit-card payments).',
    )
    # Credit card the advance was paid on (for the 'card' method). Crediting its
    # LIABILITY GL account records that the company now owes the card issuer.
    credit_card = models.ForeignKey(
        'finance.CreditCard',
        on_delete=models.PROTECT,
        related_name='vendor_advances',
        null=True, blank=True,
    )

    # Cash GL account the advance was paid from (cash method only).
    cash_account = models.ForeignKey(
        'finance.Account',
        on_delete=models.PROTECT,
        related_name='vendor_advance_cash_payments',
        null=True, blank=True,
        limit_choices_to={'is_cash_account': True},
        help_text='Cash/petty-cash GL account the advance was paid from.',
    )

    # How the advance was paid (cheque fields are instrument details only —
    # a cheque is still drawn on the selected bank account).
    PAYMENT_METHOD_CHOICES = [
        ('bank', 'Bank Transfer'),
        ('cash', 'Cash'),
        ('cheque', 'Cheque'),
        ('card', 'Credit Card'),
    ]
    payment_method = models.CharField(
        max_length=20, choices=PAYMENT_METHOD_CHOICES, default='bank',
    )
    cheque_number = models.CharField(max_length=100, blank=True, default='')
    cheque_bank = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Bank the cheque is drawn on',
    )
    cheque_date = models.DateField(null=True, blank=True)

    # Cheque clearing (post-now-clear-later): a cheque advance posts to a
    # clearing account (PDC Issued) on the document date, then a separate
    # clearing entry moves it to the bank when the cheque is presented/cleared.
    cheque_cleared = models.BooleanField(default=False)
    cheque_clear_date = models.DateField(null=True, blank=True)
    cheque_clearing_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    amount = models.DecimalField(max_digits=15, decimal_places=2)
    applied_amount = models.DecimalField(
        max_digits=15, decimal_places=2,
        default=Decimal('0.00'),
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    notes = models.TextField(blank=True)

    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='vendor_advance_payments',
    )

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = 'Vendor Advance'
        verbose_name_plural = 'Vendor Advances'

    def __str__(self):
        return f'{self.advance_number} — {self.vendor.name}'

    @property
    def balance(self):
        return (self.amount - self.applied_amount).quantize(Decimal('0.01'))

    def save(self, *args, **kwargs):
        if not self.advance_number:
            self.advance_number = generate_number('VENDOR_ADVANCE', VendorAdvance, 'advance_number')
        super().save(*args, **kwargs)

    def post_to_accounting(self, user=None):
        """
        Dr Advance to Vendor 1300  → amount
        Cr Bank / Credit Card      → amount

        For a credit-card advance the funds leg CREDITS the card's LIABILITY GL
        account (the company now owes the card issuer) instead of a bank/cash asset.
        """
        from apps.finance.models import (
            Account, JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )

        if self.status != 'draft':
            raise ValidationError('Only draft advances can be posted.')
        if self.amount <= 0:
            raise ValidationError('Amount must be greater than zero.')

        if self.payment_method == 'card':
            if not self.credit_card:
                raise ValidationError('Select the credit card used for this advance.')
            if not self.credit_card.gl_account:
                raise ValidationError('Credit card has no linked GL account.')
            funds_gl = self.credit_card.gl_account
            funds_desc = f'Paid on card {self.credit_card}'
        elif self.payment_method == 'cash':
            if not self.cash_account:
                raise ValidationError('Select the cash account the advance was paid from.')
            funds_gl = self.cash_account
            funds_desc = f'Cash payment for advance {self.advance_number}'
        else:
            if not self.bank_account:
                raise ValidationError('Select the bank account the advance was paid from.')
            if not self.bank_account.gl_account:
                raise ValidationError('Bank account has no linked GL account.')
            if self.payment_method == 'cheque':
                # Cheque issued: hold in a clearing account (PDC Issued) until
                # the cheque is presented/cleared against the bank.
                funds_gl = AccountMapping.get_account_or_default('cheque_clearing_outbound', '2050')
                if not funds_gl:
                    raise ValidationError('Cheque clearing account (PDC Issued, 2050) is not configured.')
                funds_desc = f'Cheque {self.cheque_number} issued to {self.vendor.name} (pending clearing)'
            else:
                funds_gl = self.bank_account.gl_account
                funds_desc = f'Payment for advance {self.advance_number}'

        FiscalYear.validate_posting_allowed(self.date)

        adv_account = AccountMapping.require_account(
            'vendor_advance_asset',
            not_configured_message=(
                'Vendor advance asset account is not mapped. '
                'Configure vendor_advance_asset in Finance → Account Mapping.'
            ),
        )

        Account.ensure_accounts_leaf_for_posting([
            ('funds account', funds_gl),
            ('vendor advance asset', adv_account),
        ])

        journal = JournalEntry.objects.create(
            date=self.date,
            reference=self.advance_number,
            description=f'Vendor Advance Payment: {self.advance_number} — {self.vendor.name}',
            entry_type='standard',
            source_module='purchase',
            source_id=self.pk,
        )

        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=adv_account,
            description=f'Advance to {self.vendor.name}',
            debit=self.amount,
            credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_gl,
            description=funds_desc,
            debit=Decimal('0.00'),
            credit=self.amount,
        )

        journal.calculate_totals()
        journal.post(user)

        self.journal_entry = journal
        self.status = 'posted'
        self.save(update_fields=['journal_entry', 'status'])
        return journal

    def clear_cheque(self, clear_date, user=None):
        """Move a cleared (presented) cheque from the clearing account to the bank.
            Dr PDC Issued (clearing) → amount
            Cr Bank                  → amount
        """
        from apps.finance.models import (
            Account, JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )
        if self.payment_method != 'cheque':
            raise ValidationError('Only cheque advances can be cleared.')
        if self.status != 'posted':
            raise ValidationError('Post the advance before clearing the cheque.')
        if self.cheque_cleared:
            raise ValidationError('This cheque has already been cleared.')
        if not clear_date:
            raise ValidationError('Select the date the cheque cleared.')
        if not self.bank_account or not self.bank_account.gl_account:
            raise ValidationError('Select the bank account (with a linked GL account) before clearing.')

        FiscalYear.validate_posting_allowed(clear_date)
        clearing_account = AccountMapping.get_account_or_default('cheque_clearing_outbound', '2050')
        if not clearing_account:
            raise ValidationError('Cheque clearing account (PDC Issued, 2050) is not configured.')
        bank_gl = self.bank_account.gl_account
        Account.ensure_accounts_leaf_for_posting([
            ('cheque clearing', clearing_account),
            ('bank account', bank_gl),
        ])

        journal = JournalEntry.objects.create(
            date=clear_date,
            reference=f'CLR-{self.advance_number}',
            description=f'Cheque cleared: {self.cheque_number} — {self.vendor.name}',
            entry_type='standard',
            source_module='purchase',
            source_id=self.pk,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=clearing_account,
            description=f'Clear cheque {self.cheque_number} — {self.vendor.name}',
            debit=self.amount, credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=bank_gl,
            description=f'Cheque {self.cheque_number} presented from {self.bank_account.name}',
            debit=Decimal('0.00'), credit=self.amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.cheque_cleared = True
        self.cheque_clear_date = clear_date
        self.cheque_clearing_journal = journal
        self.save(update_fields=['cheque_cleared', 'cheque_clear_date', 'cheque_clearing_journal'])
        return journal


class VendorAdvanceAttachment(BaseModel):
    """Files linked to a vendor advance (e.g. cheque scan, payment proof)."""
    advance = models.ForeignKey(
        VendorAdvance, on_delete=models.CASCADE, related_name='attachments',
    )
    file = models.FileField(upload_to='vendor_advance_attachments/%Y/%m/')
    filename = models.CharField(max_length=255, blank=True, help_text='Original filename for display')

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.filename or (self.file.name if self.file else str(self.pk))


class VendorAdvanceApplication(BaseModel):
    """
    Application of vendor advance against a posted vendor bill.

    Journal:
        Dr Accounts Payable 2000   → amount_applied
        Cr Advance to Vendor 1300  → amount_applied
    """
    advance = models.ForeignKey(
        VendorAdvance,
        on_delete=models.PROTECT,
        related_name='applications',
    )
    bill = models.ForeignKey(
        'purchase.VendorBill',
        on_delete=models.PROTECT,
        related_name='advance_applications',
    )
    date = models.DateField()
    amount_applied = models.DecimalField(max_digits=15, decimal_places=2)
    notes = models.TextField(blank=True)
    journal_entry = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='vendor_advance_applications',
    )

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = 'Vendor Advance Application'

    def __str__(self):
        return f'{self.advance.advance_number} → {self.bill.bill_number}'

    def apply(self, user=None):
        from django.db import transaction
        from django.db.models import F
        from apps.finance.models import (
            JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )
        from apps.purchase.models import VendorBill

        if self.journal_entry_id:
            raise ValidationError('Already applied.')

        with transaction.atomic():
            app = VendorAdvanceApplication.objects.select_for_update().get(pk=self.pk)
            if app.journal_entry_id:
                raise ValidationError('Already applied.')

            advance = VendorAdvance.objects.select_for_update().get(pk=app.advance_id)
            bill = VendorBill.objects.select_for_update().get(pk=app.bill_id)

            if advance.status != 'posted':
                raise ValidationError('Advance must be posted before applying.')
            if bill.status not in ('posted', 'pending', 'partial', 'overdue'):
                raise ValidationError('Bill must be posted before applying advance.')
            if app.amount_applied <= 0:
                raise ValidationError('Amount to apply must be greater than zero.')

            advance_balance = (advance.amount - advance.applied_amount).quantize(Decimal('0.01'))
            if app.amount_applied > advance_balance:
                raise ValidationError(
                    f'Amount exceeds advance balance (AED {advance_balance:,.2f}).'
                )

            bill_balance = (bill.total_amount - bill.paid_amount).quantize(Decimal('0.01'))
            if app.amount_applied > bill_balance:
                raise ValidationError(
                    f'Amount exceeds bill balance due (AED {bill_balance:,.2f}).'
                )

            FiscalYear.validate_posting_allowed(app.date)

            ap_account = AccountMapping.require_account('vendor_bill_payable')
            adv_account = AccountMapping.require_account('vendor_advance_asset')

            if not ap_account:
                raise ValidationError('Accounts Payable (2000) account not configured.')
            if not adv_account:
                raise ValidationError('Advance to Vendor (1320) account not configured.')

            amount_applied = app.amount_applied.quantize(Decimal('0.01'))

            journal = JournalEntry.objects.create(
                date=app.date,
                reference=f'VA-APP-{advance.advance_number}',
                description=(
                    f'Vendor Advance Application: {advance.advance_number} → '
                    f'{bill.bill_number} — {advance.vendor.name}'
                ),
                entry_type='standard',
                source_module='purchase',
                source_id=advance.pk,
            )

            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=ap_account,
                description=f'AP clearing — {bill.bill_number}',
                debit=amount_applied,
                credit=Decimal('0.00'),
            )
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=adv_account,
                description=f'Apply vendor advance {advance.advance_number}',
                debit=Decimal('0.00'),
                credit=amount_applied,
            )

            journal.calculate_totals()
            journal.post(user)

            app.journal_entry = journal
            app.save(update_fields=['journal_entry'])

            VendorAdvance.objects.filter(pk=advance.pk).update(
                applied_amount=F('applied_amount') + amount_applied,
            )
            new_paid = (bill.paid_amount + amount_applied).quantize(Decimal('0.01'))
            new_status = 'paid' if new_paid >= bill.total_amount else 'partial'
            VendorBill.objects.filter(pk=bill.pk).update(
                paid_amount=F('paid_amount') + amount_applied,
                status=new_status,
            )

        self.refresh_from_db()
        return journal


# ---------------------------------------------------------------------------
# MODULE 3 — Security Cheque Outward
# ---------------------------------------------------------------------------

class SecurityChequeOutward(BaseModel):
    """
    Security cheque issued by the company to a vendor/party.

    On ISSUE:
        Dr Vendor Security Deposit 1360  → amount
        Cr Security Cheques Payable 2360 → amount

    On ENCASH (forfeiture / settlement):
        Dr Security Cheques Payable 2360 → amount
        Cr Bank                          → amount

    On RETURN (cheque returned to us):
        Dr Security Cheques Payable 2360 → amount
        Cr Vendor Security Deposit 1360  → amount
    """

    STATUS_CHOICES = [
        ('issued', 'Issued'),
        ('encashed', 'Encashed'),
        ('returned', 'Returned'),
    ]

    cheque_number = models.CharField(max_length=100)
    vendor = models.ForeignKey(
        'purchase.Vendor',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='security_cheques',
    )
    party_name = models.CharField(max_length=200, help_text='Auto-filled from vendor; editable for non-vendor parties')
    bank_name = models.CharField(max_length=200)
    cheque_date = models.DateField()
    issued_date = models.DateField()
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    purpose = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='issued')

    # Journal entries per event
    issue_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='security_cheque_issues',
    )
    encash_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='security_cheque_encashes',
    )
    return_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='security_cheque_returns',
    )
    # Bank account used for encashment
    encash_bank_account = models.ForeignKey(
        'finance.BankAccount',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='security_cheque_encashes',
    )
    encash_date = models.DateField(null=True, blank=True)
    return_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-issued_date', '-created_at']
        verbose_name = 'Security Cheque Outward'
        verbose_name_plural = 'Security Cheques Outward'

    def __str__(self):
        return f'{self.cheque_number} — {self.party_name} (AED {self.amount})'

    def post_issue_journal(self, user=None):
        """
        Post issue journal:
            Dr Vendor Security Deposit 1360  → amount
            Cr Security Cheques Payable 2360 → amount
        """
        from apps.finance.models import (
            JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )

        if self.issue_journal_id:
            raise ValidationError('Issue journal already exists for this cheque.')
        if self.amount <= 0:
            raise ValidationError('Cheque amount must be greater than zero.')

        FiscalYear.validate_posting_allowed(self.issued_date)

        deposit_account = AccountMapping.require_account('vendor_security_deposit')
        payable_account = AccountMapping.require_account('security_cheques_payable')

        if not deposit_account:
            raise ValidationError('Vendor Security Deposit (1360) account not found.')
        if not payable_account:
            raise ValidationError('Security Cheques Payable (2360) account not found.')

        journal = JournalEntry.objects.create(
            date=self.issued_date,
            reference=self.cheque_number,
            description=f'Security Cheque Issued: {self.cheque_number} — {self.party_name}',
            entry_type='standard',
            source_module='manual',
            source_id=self.pk,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=deposit_account,
            description=f'Security deposit — {self.party_name}',
            debit=self.amount,
            credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=payable_account,
            description=f'Security cheque payable — {self.cheque_number}',
            debit=Decimal('0.00'),
            credit=self.amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.issue_journal = journal
        self.save(update_fields=['issue_journal'])
        return journal

    def post_encash_journal(self, bank_account, encash_date, user=None):
        """
        Dr Security Cheques Payable 2360 → amount
        Cr Bank                          → amount
        Dr security_cheque_forfeiture    → amount  (P&L loss)
        Cr Vendor Security Deposit 1360  → amount
        """
        from apps.finance.models import (
            JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )

        if self.status != 'issued':
            raise ValidationError('Only issued cheques can be encashed.')
        if self.encash_journal_id:
            raise ValidationError('Encash journal already posted.')
        if not bank_account.gl_account:
            raise ValidationError('Bank account has no linked GL account.')

        FiscalYear.validate_posting_allowed(encash_date)

        payable_account = AccountMapping.require_account('security_cheques_payable')
        deposit_account = AccountMapping.require_account('vendor_security_deposit')
        forfeiture_account = AccountMapping.get_account_or_default('security_cheque_forfeiture', '5800')
        if not payable_account:
            raise ValidationError('Security Cheques Payable (2360) account not found.')
        if not deposit_account:
            raise ValidationError('Vendor Security Deposit (1360) account not found.')
        if not forfeiture_account:
            raise ValidationError('Security cheque forfeiture expense account not configured.')

        journal = JournalEntry.objects.create(
            date=encash_date,
            reference=f'ENC-{self.cheque_number}',
            description=f'Security Cheque Encashed: {self.cheque_number} — {self.party_name}',
            entry_type='standard',
            source_module='manual',
            source_id=self.pk,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=payable_account,
            description=f'Security cheque cleared — {self.cheque_number}',
            debit=self.amount,
            credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=bank_account.gl_account,
            description=f'Encash payment — {self.party_name}',
            debit=Decimal('0.00'),
            credit=self.amount,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=forfeiture_account,
            description=f'Security cheque forfeiture — {self.cheque_number}',
            debit=self.amount,
            credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=deposit_account,
            description=f'Clear security deposit — {self.party_name}',
            debit=Decimal('0.00'),
            credit=self.amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.encash_journal = journal
        self.encash_bank_account = bank_account
        self.encash_date = encash_date
        self.status = 'encashed'
        self.save(update_fields=['encash_journal', 'encash_bank_account', 'encash_date', 'status'])
        return journal

    def post_return_journal(self, return_date, user=None):
        """
        Dr Security Cheques Payable 2360 → amount
        Cr Vendor Security Deposit 1360  → amount
        """
        from apps.finance.models import (
            JournalEntry, JournalEntryLine, AccountMapping, FiscalYear,
        )

        if self.status != 'issued':
            raise ValidationError('Only issued cheques can be returned.')
        if self.return_journal_id:
            raise ValidationError('Return journal already posted.')

        FiscalYear.validate_posting_allowed(return_date)

        deposit_account = AccountMapping.require_account('vendor_security_deposit')
        payable_account = AccountMapping.require_account('security_cheques_payable')

        if not deposit_account:
            raise ValidationError('Vendor Security Deposit (1360) account not found.')
        if not payable_account:
            raise ValidationError('Security Cheques Payable (2360) account not found.')

        journal = JournalEntry.objects.create(
            date=return_date,
            reference=f'RET-{self.cheque_number}',
            description=f'Security Cheque Returned: {self.cheque_number} — {self.party_name}',
            entry_type='standard',
            source_module='manual',
            source_id=self.pk,
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=payable_account,
            description=f'Cheque returned — {self.cheque_number}',
            debit=self.amount,
            credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=deposit_account,
            description=f'Reverse deposit — {self.party_name}',
            debit=Decimal('0.00'),
            credit=self.amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.return_journal = journal
        self.return_date = return_date
        self.status = 'returned'
        self.save(update_fields=['return_journal', 'return_date', 'status'])
        return journal
