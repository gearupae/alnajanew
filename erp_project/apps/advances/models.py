"""
Advances — Customer Advance, Vendor Advance, Security Cheque Outward

All models post journal entries using existing JournalEntry + JournalEntryLine
and AccountMapping exactly as other modules do.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.models import BaseModel
from apps.core.utils import generate_number


# Standard UAE VAT rate used for advances. Advances carry a single rate; the
# user may still override the computed VAT amount or record a zero-VAT advance.
ADVANCE_VAT_RATE = Decimal('5')


def split_amount_vat(entered, prices_include_vat, rate=ADVANCE_VAT_RATE):
    """Return (net, vat) from a single entered figure.

    exclusive: entered is the net amount; vat = net × rate%.
    inclusive: entered is the gross amount; net = gross / (1 + rate%),
    vat = gross − net.
    """
    from decimal import ROUND_HALF_UP

    amt = entered if isinstance(entered, Decimal) else Decimal(str(entered or '0'))
    q = Decimal('0.01')
    if amt <= 0:
        return Decimal('0.00'), Decimal('0.00')
    if prices_include_vat:
        net = (amt / (Decimal('1') + rate / Decimal('100'))).quantize(q, rounding=ROUND_HALF_UP)
        vat = (amt - net).quantize(q, rounding=ROUND_HALF_UP)
    else:
        net = amt.quantize(q, rounding=ROUND_HALF_UP)
        vat = (net * rate / Decimal('100')).quantize(q, rounding=ROUND_HALF_UP)
    return net, vat


class AdvanceVatSplitMixin:
    """VAT split for applying part of an advance (customer or vendor).

    Each application takes VAT in proportion to the net applied, rounded
    half-up. The application that uses up the advance takes exactly the VAT
    still left on it, so the advance's VAT is cleared to the fil however many
    partial applications there were.
    """

    def posted_vat_applied(self, exclude_pk=None):
        total = Decimal('0.00')
        qs = self.applications.filter(is_active=True, journal_entry__isnull=False)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        for app in qs.select_related('journal_entry'):
            total += app.posted_split()[1]
        return total

    def split_applied(self, net, exclude_pk=None):
        """(vat, gross) for applying ``net`` of this advance."""
        q = Decimal('0.01')
        net = Decimal(net).quantize(q, rounding=ROUND_HALF_UP)
        if self.amount > 0 and self.vat_amount > 0:
            if self.pk and net >= self.balance > 0:
                vat = self.vat_amount - self.posted_vat_applied(exclude_pk=exclude_pk)
                vat = max(vat, Decimal('0.00')).quantize(q, rounding=ROUND_HALF_UP)
            else:
                vat = (net * self.vat_amount / self.amount).quantize(q, rounding=ROUND_HALF_UP)
        else:
            vat = Decimal('0.00')
        return vat, (net + vat).quantize(q, rounding=ROUND_HALF_UP)

    def max_net_for_gross(self, gross_limit):
        """Largest net (<= balance) whose gross does not exceed ``gross_limit``.

        Dividing by (1 + vat/net) and rounding down can land 0.01 short (e.g.
        15,000 / 1.05 -> 14,285.70 when 14,285.71 grosses to exactly
        15,000.00), which used to leave 0.01 due on the invoice/bill.
        """
        from decimal import ROUND_DOWN
        q = Decimal('0.01')
        gross_limit = Decimal(gross_limit).quantize(q, rounding=ROUND_HALF_UP)
        bal = self.balance
        if gross_limit <= 0 or bal <= 0:
            return Decimal('0.00')
        if self.split_applied(bal)[1] <= gross_limit:
            return bal
        ratio = Decimal('1')
        if self.amount > 0 and self.vat_amount > 0:
            ratio += self.vat_amount / self.amount
        net = min(bal, (gross_limit / ratio).quantize(q, rounding=ROUND_DOWN))
        while net + q < bal and self.split_applied(net + q)[1] <= gross_limit:
            net += q
        while net > 0 and self.split_applied(net)[1] > gross_limit:
            net -= q
        return net


    # -- Amending figures -------------------------------------------------
    def has_applied_applications(self):
        return self.applications.filter(is_active=True, journal_entry__isnull=False).exists()

    @property
    def figures_editable(self):
        """Amount/VAT/date/account can be changed: drafts, reversed advances
        (re-opened as a draft) and posted advances not yet applied to any
        invoice/bill (the posting is reversed and re-booked)."""
        if self.status in ('draft', 'reversed'):
            return True
        return self.status == 'posted' and not self.has_applied_applications()

    def reopen_for_edit(self, user=None):
        """Put this advance back to draft so its figures can change.

        Posted: the receipt (and any cheque clearing) is reversed first, so the
        original entry and its reversal both stay in the ledger for audit.
        Reversed: already backed out of the books; just re-opened.
        """
        if self.status == 'draft':
            return
        if self.status == 'posted':
            if self.has_applied_applications():
                raise ValidationError(
                    'This advance is applied to an invoice/bill. Reverse it first, then edit.'
                )
            self.reverse(user, reason='Amended — figures changed; re-booked with new figures.')
            self.refresh_from_db()
        if self.status != 'reversed':
            raise ValidationError('This advance cannot be re-opened for editing.')
        self.status = 'draft'
        self.journal_entry = None
        self.reversal_journal = None
        self.reversed_at = None
        self.reversed_by = None
        self.reversal_reason = ''
        self.cheque_cleared = False
        self.cheque_clear_date = None
        self.cheque_clearing_journal = None
        self.applied_amount = Decimal('0.00')
        self.save(update_fields=[
            'status', 'journal_entry', 'reversal_journal', 'reversed_at', 'reversed_by',
            'reversal_reason', 'cheque_cleared', 'cheque_clear_date',
            'cheque_clearing_journal', 'applied_amount',
        ])


class AdvanceApplicationMixin:
    def posted_split(self):
        """(net, vat, gross) as actually posted in this application's journal."""
        net = (self.amount_applied or Decimal('0.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        je = self.journal_entry if self.journal_entry_id else None
        if je is None:
            vat, gross = self.advance.split_applied(net, exclude_pk=self.pk)
            return net, vat, gross
        gross = sum((ln.debit or Decimal('0.00')) for ln in je.lines.all())
        if self.side == 'customer':
            # Dr advance (net) + Dr VAT (vat) = Cr receivable (gross)
            gross = sum((ln.credit or Decimal('0.00')) for ln in je.lines.all())
        gross = gross.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return net, (gross - net), gross


# ---------------------------------------------------------------------------
# MODULE 1 — Customer Advance
# ---------------------------------------------------------------------------

class CustomerAdvance(AdvanceVatSplitMixin, BaseModel):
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
        ('reversed', 'Reversed'),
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
    prices_include_vat = models.BooleanField(
        default=False,
        help_text='If true, the entered amount is VAT-inclusive (gross); net and VAT are back-calculated.',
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

    # Reversal audit (set when the advance is reversed/cancelled).
    reversal_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )
    reversal_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = 'Customer Advance'
        verbose_name_plural = 'Customer Advances'

    def __str__(self):
        return f'{self.advance_number} — {self.customer.name}'

    @property
    def balance(self):
        """Unapplied amount (on Customer Advance account 2310)."""
        return (self.amount - self.applied_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def save(self, *args, **kwargs):
        if not self.advance_number:
            self.advance_number = generate_number('CUSTOMER_ADVANCE', CustomerAdvance, 'advance_number')
        self.total_amount = (self.amount + self.vat_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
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

    def reverse(self, user=None, reason=''):
        """Reverse (cancel) this customer advance in full.

        Un-applies every invoice allocation (restoring each invoice's balance),
        reverses the cheque-clearing entry if any, then reverses the receipt
        journal (backing out the advance VAT). Marks the advance reversed.
        All work happens in one transaction.
        """
        from django.db import transaction
        from django.db.models import F
        from django.utils import timezone
        from apps.sales.models import Invoice

        if self.status != 'posted':
            raise ValidationError('Only posted advances can be reversed.')

        with transaction.atomic():
            advance = CustomerAdvance.objects.select_for_update().get(pk=self.pk)
            if advance.status != 'posted':
                raise ValidationError('Only posted advances can be reversed.')

            # 1. Un-apply every active application.
            apps_qs = advance.applications.select_related('invoice').filter(is_active=True)
            for app in apps_qs:
                # Undo exactly what this application posted.
                net_applied, vat_applied, gross_applied = app.posted_split()

                if app.journal_entry_id and app.journal_entry.status == 'posted':
                    app.journal_entry.reverse(user, reason=f'Reverse advance {advance.advance_number}')

                invoice = Invoice.objects.select_for_update().get(pk=app.invoice_id)
                new_paid = (invoice.paid_amount - gross_applied).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if new_paid < 0:
                    new_paid = Decimal('0.00')
                if new_paid >= invoice.total_amount and invoice.total_amount > 0:
                    new_status = 'paid'
                elif new_paid > 0:
                    new_status = 'partial'
                else:
                    new_status = 'posted'
                Invoice.objects.filter(pk=invoice.pk).update(
                    paid_amount=new_paid, status=new_status,
                )
                app.is_active = False
                app.save(update_fields=['is_active'])

            # Reset in memory; written together with the audit fields below so a
            # single save() can't resurrect the stale pre-reversal applied amount.
            advance.applied_amount = Decimal('0.00')

            # 2. Reverse the cheque-clearing journal (if the cheque was cleared).
            if advance.cheque_clearing_journal_id and advance.cheque_clearing_journal.status == 'posted':
                advance.cheque_clearing_journal.reverse(user, reason=f'Reverse advance {advance.advance_number}')

            # 3. Reverse the receipt journal (backs out bank/VAT/advance legs).
            reversal = None
            if advance.journal_entry_id and advance.journal_entry.status == 'posted':
                reversal = advance.journal_entry.reverse(
                    user, reason=reason or f'Reversal of advance {advance.advance_number}',
                )

            advance.status = 'reversed'
            advance.reversal_journal = reversal
            advance.reversed_at = timezone.now()
            advance.reversed_by = user
            advance.reversal_reason = reason or ''
            advance.save(update_fields=[
                'status', 'reversal_journal', 'reversed_at', 'reversed_by', 'reversal_reason',
                'applied_amount',
            ])

        self.refresh_from_db()
        return reversal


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


class CustomerAdvanceApplication(AdvanceApplicationMixin, BaseModel):
    side = 'customer'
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

            advance_balance = (advance.amount - advance.applied_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if app.amount_applied > advance_balance:
                raise ValidationError(
                    f'Amount exceeds advance balance (AED {advance_balance:,.2f}).'
                )

            net_applied = app.amount_applied.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            vat_applied, gross_applied = advance.split_applied(net_applied, exclude_pk=app.pk)

            inv_balance = (invoice.total_amount - invoice.paid_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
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
            new_paid = (invoice.paid_amount + gross_applied).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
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

class VendorAdvance(AdvanceVatSplitMixin, BaseModel):
    """
    Advance paid to a vendor before goods/services are billed.

    On POST:
        Dr Advance to Vendor 1300  → amount (net)
        Dr Input VAT Recoverable   → vat_amount   (when vat_amount > 0)
        Cr Bank                    → total_amount (gross)

    On Apply to Bill (proportional input VAT reversed so VAT is counted once):
        Dr Accounts Payable 2000   → gross_applied
        Cr Advance to Vendor 1300  → net_applied
        Cr Input VAT Recoverable   → vat_applied
    """

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('posted', 'Posted'),
        ('reversed', 'Reversed'),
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

    amount = models.DecimalField(max_digits=15, decimal_places=2, help_text='Amount excluding VAT')
    vat_amount = models.DecimalField(
        max_digits=15, decimal_places=2,
        default=Decimal('0.00'),
        help_text='Input VAT 5% — auto-calculated but editable',
    )
    prices_include_vat = models.BooleanField(
        default=False,
        help_text='If true, the entered amount is VAT-inclusive (gross); net and VAT are back-calculated.',
    )
    total_amount = models.DecimalField(
        max_digits=15, decimal_places=2,
        default=Decimal('0.00'),
        help_text='amount + vat_amount (calculated)',
    )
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

    # Reversal audit (set when the advance is reversed/cancelled).
    reversal_journal = models.ForeignKey(
        'finance.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )
    reversal_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = 'Vendor Advance'
        verbose_name_plural = 'Vendor Advances'

    def __str__(self):
        return f'{self.advance_number} — {self.vendor.name}'

    @property
    def balance(self):
        return (self.amount - self.applied_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def save(self, *args, **kwargs):
        if not self.advance_number:
            self.advance_number = generate_number('VENDOR_ADVANCE', VendorAdvance, 'advance_number')
        self.total_amount = (self.amount + self.vat_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        super().save(*args, **kwargs)

    def post_to_accounting(self, user=None):
        """
        Dr Advance to Vendor 1300  → amount (net)
        Dr Input VAT Recoverable   → vat_amount   (only when vat_amount > 0)
        Cr Bank / Credit Card      → total_amount (gross)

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
        if self.vat_amount < 0:
            raise ValidationError('VAT amount cannot be negative.')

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
        vat_account = None
        if self.vat_amount > 0:
            vat_account = AccountMapping.require_account(
                'vendor_bill_vat',
                not_configured_message=(
                    'Input VAT (vendor_bill_vat) account is not mapped. '
                    'Configure vendor_bill_vat in Finance → Account Mapping.'
                ),
            )

        Account.ensure_accounts_leaf_for_posting([
            ('funds account', funds_gl),
            ('vendor advance asset', adv_account),
            ('input VAT', vat_account),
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
        if self.vat_amount > 0 and vat_account:
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=vat_account,
                description=f'Input VAT — {self.advance_number}',
                debit=self.vat_amount,
                credit=Decimal('0.00'),
            )
        JournalEntryLine.objects.create(
            journal_entry=journal,
            account=funds_gl,
            description=funds_desc,
            debit=Decimal('0.00'),
            credit=self.total_amount,
        )

        journal.calculate_totals()
        journal.post(user)

        self.journal_entry = journal
        self.status = 'posted'
        self.save(update_fields=['journal_entry', 'status'])
        return journal

    def clear_cheque(self, clear_date, user=None):
        """Move a cleared (presented) cheque from the clearing account to the bank.
            Dr PDC Issued (clearing) → total_amount (gross)
            Cr Bank                  → total_amount (gross)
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
            debit=self.total_amount, credit=Decimal('0.00'),
        )
        JournalEntryLine.objects.create(
            journal_entry=journal, account=bank_gl,
            description=f'Cheque {self.cheque_number} presented from {self.bank_account.name}',
            debit=Decimal('0.00'), credit=self.total_amount,
        )
        journal.calculate_totals()
        journal.post(user)

        self.cheque_cleared = True
        self.cheque_clear_date = clear_date
        self.cheque_clearing_journal = journal
        self.save(update_fields=['cheque_cleared', 'cheque_clear_date', 'cheque_clearing_journal'])
        return journal

    def reverse(self, user=None, reason=''):
        """Reverse (cancel) this vendor advance in full.

        Un-applies every bill allocation (restoring each bill's balance),
        reverses the cheque-clearing entry if any, then reverses the payment
        journal (backing out the input VAT). Marks the advance reversed.
        """
        from django.db import transaction
        from django.utils import timezone
        from apps.purchase.models import VendorBill

        if self.status != 'posted':
            raise ValidationError('Only posted advances can be reversed.')

        with transaction.atomic():
            advance = VendorAdvance.objects.select_for_update().get(pk=self.pk)
            if advance.status != 'posted':
                raise ValidationError('Only posted advances can be reversed.')

            # 1. Un-apply every active application.
            apps_qs = advance.applications.select_related('bill').filter(is_active=True)
            for app in apps_qs:
                # Undo exactly what this application posted.
                net_applied, vat_applied, gross_applied = app.posted_split()

                if app.journal_entry_id and app.journal_entry.status == 'posted':
                    app.journal_entry.reverse(user, reason=f'Reverse advance {advance.advance_number}')

                bill = VendorBill.objects.select_for_update().get(pk=app.bill_id)
                new_paid = (bill.paid_amount - gross_applied).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if new_paid < 0:
                    new_paid = Decimal('0.00')
                if new_paid >= bill.total_amount and bill.total_amount > 0:
                    new_status = 'paid'
                elif new_paid > 0:
                    new_status = 'partial'
                else:
                    new_status = 'posted'
                VendorBill.objects.filter(pk=bill.pk).update(
                    paid_amount=new_paid, status=new_status,
                )
                app.is_active = False
                app.save(update_fields=['is_active'])

            # Reset in memory; written together with the audit fields below so a
            # single save() can't resurrect the stale pre-reversal applied amount.
            advance.applied_amount = Decimal('0.00')

            # 2. Reverse the cheque-clearing journal (if the cheque was cleared).
            if advance.cheque_clearing_journal_id and advance.cheque_clearing_journal.status == 'posted':
                advance.cheque_clearing_journal.reverse(user, reason=f'Reverse advance {advance.advance_number}')

            # 3. Reverse the payment journal (backs out funds/VAT/advance legs).
            reversal = None
            if advance.journal_entry_id and advance.journal_entry.status == 'posted':
                reversal = advance.journal_entry.reverse(
                    user, reason=reason or f'Reversal of advance {advance.advance_number}',
                )

            advance.status = 'reversed'
            advance.reversal_journal = reversal
            advance.reversed_at = timezone.now()
            advance.reversed_by = user
            advance.reversal_reason = reason or ''
            advance.save(update_fields=[
                'status', 'reversal_journal', 'reversed_at', 'reversed_by', 'reversal_reason',
                'applied_amount',
            ])

        self.refresh_from_db()
        return reversal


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


class VendorAdvanceApplication(AdvanceApplicationMixin, BaseModel):
    side = 'vendor'
    """
    Application of vendor advance against a posted vendor bill.

    Journal (net N applied, proportional input VAT V = N × advance.vat/advance.amount):
        Dr Accounts Payable 2000   → N + V (gross)
        Cr Advance to Vendor 1300  → N
        Cr Input VAT Recoverable   → V  (reverses advance input VAT; the bill re-claims it)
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

            advance_balance = (advance.amount - advance.applied_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if app.amount_applied > advance_balance:
                raise ValidationError(
                    f'Amount exceeds advance balance (AED {advance_balance:,.2f}).'
                )

            net_applied = app.amount_applied.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            vat_applied, gross_applied = advance.split_applied(net_applied, exclude_pk=app.pk)

            bill_balance = (bill.total_amount - bill.paid_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if gross_applied > bill_balance:
                raise ValidationError(
                    f'Application total AED {gross_applied:,.2f} (incl. VAT) exceeds '
                    f'bill balance due (AED {bill_balance:,.2f}).'
                )

            FiscalYear.validate_posting_allowed(app.date)

            ap_account = AccountMapping.require_account('vendor_bill_payable')
            adv_account = AccountMapping.require_account('vendor_advance_asset')
            vat_account = AccountMapping.require_account('vendor_bill_vat') if vat_applied > 0 else None

            if not ap_account:
                raise ValidationError('Accounts Payable (2000) account not configured.')
            if not adv_account:
                raise ValidationError('Advance to Vendor (1320) account not configured.')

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
                debit=gross_applied,
                credit=Decimal('0.00'),
            )
            JournalEntryLine.objects.create(
                journal_entry=journal,
                account=adv_account,
                description=f'Apply vendor advance {advance.advance_number}',
                debit=Decimal('0.00'),
                credit=net_applied,
            )
            if vat_applied > 0 and vat_account:
                JournalEntryLine.objects.create(
                    journal_entry=journal,
                    account=vat_account,
                    description=f'Reverse advance input VAT — {advance.advance_number}',
                    debit=Decimal('0.00'),
                    credit=vat_applied,
                )

            journal.calculate_totals()
            journal.post(user)

            app.journal_entry = journal
            app.save(update_fields=['journal_entry'])

            VendorAdvance.objects.filter(pk=advance.pk).update(
                applied_amount=F('applied_amount') + net_applied,
            )
            new_paid = (bill.paid_amount + gross_applied).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            new_status = 'paid' if new_paid >= bill.total_amount else 'partial'
            VendorBill.objects.filter(pk=bill.pk).update(
                paid_amount=F('paid_amount') + gross_applied,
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
