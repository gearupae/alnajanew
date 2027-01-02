"""
Finance Forms - UAE VAT & Corporate Tax Compliant
"""
from datetime import date

from django import forms
from django.core.exceptions import ValidationError
from .models import (
    Account, FiscalYear, AccountingPeriod, JournalEntry, JournalEntryLine, 
    TaxCode, Payment, BankAccount, ExpenseClaim, ExpenseItem, VATReturn,
    CorporateTaxComputation, Budget, BudgetLine, BankTransfer, BankReconciliation,
    BankStatement, BankStatementLine, OpeningBalanceEntry, OpeningBalanceLine,
    WriteOff, ExchangeRate, CreditCard
)


class AccountForm(forms.ModelForm):
    class Meta:
        model = Account
        fields = ['code', 'name', 'account_type', 'account_category', 'parent', 'description',
                  'is_cash_account', 'overdraft_allowed', 'is_contra_account']
        widgets = {
            'description': forms.Textarea(attrs={'rows': 2}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['account_type', 'account_category']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name in ['is_cash_account', 'overdraft_allowed', 'is_contra_account']:
                field.widget.attrs['class'] = 'form-check-input'
            elif field_name not in ('code', 'parent'):
                field.widget.attrs['class'] = 'form-control'

        self.fields['code'].widget = forms.TextInput(
            attrs={
                'class': 'form-control',
                'list': 'finance-account-code-datalist',
                'placeholder': 'Type new code or pick existing from list…',
                'autocomplete': 'off',
            },
        )

        parent_qs = Account.objects.filter(is_active=True).order_by('code')
        if self.instance.pk:
            parent_qs = parent_qs.exclude(pk=self.instance.pk)
        self.fields['parent'].queryset = parent_qs
        self.fields['parent'].required = False
        self.fields['parent'].widget = forms.HiddenInput()

        self.fields['account_category'].required = False
        
        # Add help text for boolean fields
        self.fields['is_cash_account'].help_text = 'Check for Bank and Cash accounts (affects Cash Flow Statement)'
        self.fields['overdraft_allowed'].help_text = 'Allow negative balance (for bank overdraft accounts)'
        self.fields['is_contra_account'].help_text = 'Contra accounts have opposite normal balance (e.g., Accumulated Depreciation)'
    
    def clean_code(self):
        code = self.cleaned_data['code']
        # Check for duplicate (excluding current instance)
        qs = Account.objects.filter(code=code)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("Account code already exists.")
        return code

    def clean_name(self):
        name = (self.cleaned_data.get('name') or '').strip()
        if not name:
            return name
        qs = Account.objects.filter(name__iexact=name)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            existing = qs.first()
            raise ValidationError(
                f'An account with this name already exists ({existing.code} — {existing.name}).'
            )
        return name
    
    def clean_opening_balance(self):
        opening_balance = self.cleaned_data['opening_balance']
        if self.instance.pk and self.instance.opening_balance_locked:
            if opening_balance != self.instance.opening_balance:
                raise ValidationError("Opening balance cannot be changed after posting.")
        return opening_balance


class FiscalYearForm(forms.ModelForm):
    class Meta:
        model = FiscalYear
        fields = ['name', 'start_date', 'end_date']
        widgets = {
            'start_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'end_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['name'].widget.attrs['class'] = 'form-control'


class AccountingPeriodForm(forms.ModelForm):
    class Meta:
        model = AccountingPeriod
        fields = ['fiscal_year', 'name', 'start_date', 'end_date']
        widgets = {
            'start_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'end_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }


class JournalEntryForm(forms.ModelForm):
    class Meta:
        model = JournalEntry
        fields = ['date', 'reference', 'description', 'fiscal_year', 'period']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['reference'].widget.attrs['class'] = 'form-control'
        self.fields['fiscal_year'].widget.attrs['class'] = 'form-select'
        self.fields['fiscal_year'].queryset = FiscalYear.objects.filter(is_closed=False, is_active=True)
        self.fields['period'].widget.attrs['class'] = 'form-select'
        self.fields['period'].queryset = AccountingPeriod.objects.filter(is_locked=False, is_active=True)
    
    def clean(self):
        cleaned_data = super().clean()
        
        # Check if entry is being edited and is already posted
        if self.instance.pk and self.instance.status in ['posted', 'reversed']:
            raise ValidationError("Posted or reversed entries cannot be edited. Use reversal instead.")
        
        # Check period is not locked
        period = cleaned_data.get('period')
        if period and period.is_locked:
            raise ValidationError(f"Accounting period {period.name} is locked. No posting allowed.")
        
        # Check fiscal year is not closed
        fiscal_year = cleaned_data.get('fiscal_year')
        if fiscal_year and fiscal_year.is_closed:
            raise ValidationError(f"Fiscal year {fiscal_year.name} is closed. No posting allowed.")
        
        # FISCAL YEAR BOUNDARY: Entry date must fall within fiscal year
        date_val = cleaned_data.get('date')
        if fiscal_year and date_val:
            fy_start = fiscal_year.start_date
            fy_end = fiscal_year.end_date
            if date_val < fy_start or date_val > fy_end:
                raise ValidationError(
                    f"Entry date {date_val} is outside fiscal year {fiscal_year.name} "
                    f"({fy_start} to {fy_end}). Choose a date within the fiscal period."
                )
        
        return cleaned_data


class JournalEntryLineForm(forms.ModelForm):
    class Meta:
        model = JournalEntryLine
        fields = ['account', 'description', 'debit', 'credit', 'customer', 'vendor']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only show leaf accounts (accounts without children). Parent accounts
        # are rejected by clean_account, so offering them in the dropdown only
        # produced "Cannot post to parent account" errors when a user picked one
        # while creating or editing an entry. Always keep the row's current
        # account selectable so editing a draft never breaks if an account has
        # since gained children.
        parent_ids = (
            Account.objects.filter(is_active=True, parent__isnull=False)
            .values_list('parent_id', flat=True)
        )
        leaf_qs = Account.objects.filter(is_active=True).exclude(pk__in=list(parent_ids))
        current_id = getattr(self.instance, 'account_id', None)
        if current_id and not leaf_qs.filter(pk=current_id).exists():
            from django.db.models import Q
            leaf_qs = Account.objects.filter(is_active=True).filter(
                Q(pk__in=leaf_qs.values('pk')) | Q(pk=current_id)
            )
        self.fields['account'].queryset = leaf_qs
        self.fields['account'].widget.attrs['class'] = 'form-select'
        for field_name in ['description', 'debit', 'credit']:
            self.fields[field_name].widget.attrs['class'] = 'form-control'
        # Amounts are optional on the form; a blank side is coerced to 0 below.
        # This lets a line carry just a debit or just a credit without the other
        # field raising "This field is required".
        self.fields['debit'].required = False
        self.fields['credit'].required = False
        # Party pickers (Select2, searched over AJAX); any customer / vendor
        # is accepted here, the account decides which one is allowed.
        from apps.crm.models import Customer
        from apps.purchase.models import Vendor
        self.fields['customer'].queryset = Customer.objects.all()
        self.fields['vendor'].queryset = Vendor.objects.all()
        self.fields['customer'].required = False
        self.fields['vendor'].required = False

    @staticmethod
    def _is_blank_amount(raw):
        from decimal import Decimal, InvalidOperation

        if raw in (None, ''):
            return True
        try:
            return Decimal(str(raw)) == 0
        except (InvalidOperation, ValueError, TypeError):
            return False

    def has_changed(self):
        """Treat a completely empty line (no account, no debit, no credit) as
        untouched so leftover/extra blank rows are ignored instead of raising
        validation errors. Rows with any real input are validated normally."""
        def _raw(name):
            return self.fields[name].widget.value_from_datadict(
                self.data, self.files, self.add_prefix(name)
            )

        account = _raw('account')
        if not account and self._is_blank_amount(_raw('debit')) and self._is_blank_amount(_raw('credit')):
            return False
        return super().has_changed()

    def clean_account(self):
        account = self.cleaned_data['account']
        if account and not account.is_leaf:
            raise ValidationError(f"Cannot post to parent account '{account.code}'. Only leaf accounts allowed.")
        return account

    def clean_debit(self):
        from decimal import Decimal
        return self.cleaned_data.get('debit') or Decimal('0.00')

    def clean_credit(self):
        from decimal import Decimal
        return self.cleaned_data.get('credit') or Decimal('0.00')

    def clean(self):
        cleaned_data = super().clean()
        debit = cleaned_data.get('debit', 0) or 0
        credit = cleaned_data.get('credit', 0) or 0

        if debit > 0 and credit > 0:
            raise ValidationError("A line cannot have both debit and credit amounts.")

        if debit == 0 and credit == 0:
            raise ValidationError("Either debit or credit must be greater than zero.")

        # Customer / vendor tag must match the account (AR control ↔ customer,
        # AP control ↔ vendor); the same rules are enforced again at posting.
        account = cleaned_data.get('account')
        if account:
            from .party_ledger import party_line_errors

            line = JournalEntryLine(
                account=account,
                customer=cleaned_data.get('customer'),
                vendor=cleaned_data.get('vendor'),
            )
            errors = party_line_errors([line], require_party=True)
            if errors:
                raise ValidationError(errors)

        return cleaned_data


JournalEntryLineFormSet = forms.inlineformset_factory(
    JournalEntry,
    JournalEntryLine,
    form=JournalEntryLineForm,
    extra=2,
    can_delete=True,
    min_num=2,
    validate_min=True
)


class PaymentForm(forms.ModelForm):
    # Free-text party name only. Customer/vendor advances and invoice/bill
    # settlements must be recorded from the customer/vendor pages (which handle
    # VAT and sub-ledger application correctly); this page is for direct cash
    # in/out against a chosen GL account, so the party is just a typed label.
    party_name = forms.CharField(
        max_length=200,
        required=True,
        label='Party name',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. FEWA, landlord, staff name…',
            'autocomplete': 'off',
        }),
    )

    class Meta:
        model = Payment
        fields = [
            'payment_type', 'payment_method', 'payment_date', 'amount',
            'reference', 'notes', 'bank_account', 'cash_account', 'credit_card', 'account',
            'cheque_number', 'cheque_bank', 'cheque_date',
        ]
        widgets = {
            'payment_date': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'},
                format='%Y-%m-%d',
            ),
            'cheque_date': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'},
                format='%Y-%m-%d',
            ),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        for field_name, field in self.fields.items():
            if field_name in ['payment_type', 'payment_method', 'bank_account', 'cash_account', 'account']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name not in [
                'notes', 'payment_date', 'party_name',
            ]:
                field.widget.attrs['class'] = 'form-control'

        self.fields['payment_date'].input_formats = ['%Y-%m-%d']
        self.fields['cheque_date'].input_formats = ['%Y-%m-%d']
        # Cheque fields are optional at field level; required only for the
        # cheque method, enforced in clean().
        for f in ('cheque_number', 'cheque_bank', 'cheque_date'):
            self.fields[f].required = False
        if not self.instance.pk and not self.is_bound:
            self.fields['payment_date'].initial = date.today()
            self.fields['payment_type'].initial = 'received'

        if self.instance.pk and self.instance.party_name:
            self.fields['party_name'].initial = self.instance.party_name

        from .payment_accounts import bank_accounts_qs, cash_gl_accounts_qs, credit_cards_qs
        self.fields['bank_account'].queryset = bank_accounts_qs()
        self.fields['bank_account'].required = False
        self.fields['cash_account'].queryset = cash_gl_accounts_qs()
        self.fields['cash_account'].required = False
        if 'credit_card' in self.fields:
            self.fields['credit_card'].queryset = credit_cards_qs()
            self.fields['credit_card'].required = False
            self.fields['credit_card'].label = 'Credit Card'
            self.fields['credit_card'].widget.attrs['class'] = 'form-select'
        self.fields['cash_account'].label = 'Cash Account'
        self.fields['cash_account'].label_from_instance = lambda obj: f'{obj.code} - {obj.name}'

        post_to_qs = self._get_post_to_account_queryset()
        self.fields['account'].queryset = post_to_qs
        self.fields['account'].label = 'Post to Account'
        self.fields['account'].help_text = (
            'Received → this account is credited (e.g. Other Income, Customer Advance). '
            'Made → this account is debited (e.g. Rent, DEWA, License Fees).'
        )
        self.fields['account'].required = True
        self.fields['account'].label_from_instance = lambda obj: f'{obj.code} - {obj.name}'
        self.fields['account'].widget.attrs['class'] = 'form-select select2-post-to-account'
        self.fields['account'].widget.attrs['data-placeholder'] = 'Search account by code or name…'

    @staticmethod
    def _get_post_to_account_queryset():
        bank_gl_ids = BankAccount.objects.filter(is_active=True).values_list('gl_account_id', flat=True)
        return Account.objects.filter(is_active=True).exclude(
            is_cash_account=True
        ).exclude(
            pk__in=bank_gl_ids
        ).order_by('code')

    def clean(self):
        cleaned_data = super().clean()

        if self.instance.pk and self.instance.status in ['confirmed', 'cancelled']:
            raise ValidationError('Confirmed or cancelled payments cannot be edited.')

        payment_method = cleaned_data.get('payment_method')
        bank_account = cleaned_data.get('bank_account')
        cash_account = cleaned_data.get('cash_account')

        credit_card = cleaned_data.get('credit_card')

        if payment_method in ('bank', 'cheque') and not bank_account:
            self.add_error('bank_account', 'Bank account is required for this payment method.')
        if payment_method == 'cash' and not cash_account:
            self.add_error('cash_account', 'Cash account is required for cash payments.')
        if payment_method == 'card' and not credit_card:
            self.add_error('credit_card', 'Credit card is required for card payments.')
        # Keep only the account that matches the chosen method.
        if payment_method not in ('bank', 'cheque') and bank_account:
            cleaned_data['bank_account'] = None
        if payment_method != 'cash' and cash_account:
            cleaned_data['cash_account'] = None
        if payment_method != 'card' and credit_card:
            cleaned_data['credit_card'] = None

        # Cheque instrument details: required for cheque, cleared otherwise.
        if payment_method == 'cheque':
            if not cleaned_data.get('cheque_number'):
                self.add_error('cheque_number', 'Cheque number is required for cheque payments.')
            if not cleaned_data.get('cheque_bank'):
                self.add_error('cheque_bank', 'Cheque bank is required for cheque payments.')
            if not cleaned_data.get('cheque_date'):
                self.add_error('cheque_date', 'Cheque date is required for cheque payments.')
        else:
            cleaned_data['cheque_number'] = ''
            cleaned_data['cheque_bank'] = ''
            cleaned_data['cheque_date'] = None

        # Free-text party name only — this is a direct payment, not linked to a
        # customer/vendor sub-ledger (party_id = 0 → is_direct_payment).
        party_name = (cleaned_data.get('party_name') or '').strip()
        if not party_name:
            self.add_error('party_name', 'Enter the party name.')
        cleaned_data['party_name'] = party_name

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.party_type = ''
        instance.party_id = 0
        instance.party_name = (self.cleaned_data.get('party_name') or '').strip()
        if commit:
            instance.save()
        return instance


class BankAccountForm(forms.ModelForm):
    class Meta:
        model = BankAccount
        fields = ['name', 'kind', 'account_number', 'bank_name', 'branch', 'swift_code', 'iban', 
                  'currency', 'gl_account']
        widgets = {
            'iban': forms.TextInput(attrs={'placeholder': 'AE07 0331 234567 890123456'}),
            'kind': forms.Select(attrs={'class': 'form-select'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        optional_fields = ('account_number', 'branch', 'swift_code', 'iban')
        for field_name, field in self.fields.items():
            if field_name in optional_fields:
                field.required = False
            if field_name == 'gl_account':
                field.widget.attrs['class'] = 'form-select'
                # Only show bank-type accounts
                field.queryset = Account.objects.filter(
                    is_active=True, 
                    account_type='asset'
                )
            else:
                field.widget.attrs['class'] = 'form-control'


class CreditCardForm(forms.ModelForm):
    class Meta:
        model = CreditCard
        fields = ['name', 'card_number_last4', 'bank_name', 'card_type',
                  'credit_limit', 'currency', 'gl_account']
        widgets = {
            'card_number_last4': forms.TextInput(attrs={'placeholder': '1234', 'maxlength': '4'}),
            'credit_limit': forms.NumberInput(attrs={'step': '0.01', 'placeholder': 'Optional'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        optional_fields = ('card_number_last4', 'bank_name', 'credit_limit')
        for field_name, field in self.fields.items():
            if field_name in optional_fields:
                field.required = False
            if field_name in ('gl_account', 'card_type'):
                field.widget.attrs['class'] = 'form-select'
            else:
                field.widget.attrs['class'] = 'form-control'

        # A credit card is a LIABILITY — only offer liability accounts.
        self.fields['gl_account'].queryset = Account.objects.filter(
            is_active=True, account_type='liability'
        )
        self.fields['gl_account'].help_text = (
            "Liability account for this card (what you owe the issuer)."
        )


class TaxCodeForm(forms.ModelForm):
    class Meta:
        model = TaxCode
        fields = ['code', 'name', 'tax_type', 'rate', 'description', 'is_default', 
                  'sales_account', 'purchase_account']
        widgets = {
            'description': forms.Textarea(attrs={'rows': 2}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['sales_account', 'purchase_account', 'tax_type']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name == 'is_default':
                field.widget.attrs['class'] = 'form-check-input'
            else:
                field.widget.attrs['class'] = 'form-control'
        
        # Sales account should be liability (VAT Payable)
        self.fields['sales_account'].queryset = Account.objects.filter(
            is_active=True, account_type='liability'
        )
        # Purchase account should be asset (VAT Recoverable)
        self.fields['purchase_account'].queryset = Account.objects.filter(
            is_active=True, account_type='asset'
        )


class ExpenseClaimForm(forms.ModelForm):
    class Meta:
        model = ExpenseClaim
        fields = ['claim_date', 'description']
        widgets = {
            'claim_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }


class ExpenseItemForm(forms.ModelForm):
    class Meta:
        model = ExpenseItem
        fields = ['date', 'category', 'description', 'amount', 'vat_amount', 'has_receipt', 
                  'receipt', 'is_non_deductible', 'expense_account']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['category', 'expense_account']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name in ['has_receipt', 'is_non_deductible']:
                field.widget.attrs['class'] = 'form-check-input'
            elif field_name != 'date':
                field.widget.attrs['class'] = 'form-control'
        
        self.fields['expense_account'].queryset = Account.objects.filter(
            is_active=True, account_type='expense'
        )
    
    def clean(self):
        cleaned_data = super().clean()
        has_receipt = cleaned_data.get('has_receipt')
        vat_amount = cleaned_data.get('vat_amount', 0) or 0
        
        # VAT can only be claimed with valid receipt
        if vat_amount > 0 and not has_receipt:
            raise ValidationError("VAT can only be claimed with a valid receipt.")
        
        return cleaned_data


ExpenseItemFormSet = forms.inlineformset_factory(
    ExpenseClaim,
    ExpenseItem,
    form=ExpenseItemForm,
    extra=1,
    can_delete=True
)


class VATReturnForm(forms.ModelForm):
    class Meta:
        model = VATReturn
        fields = ['period_type', 'period_start', 'period_end', 'due_date', 
                  'standard_rated_supplies', 'standard_rated_vat',
                  'zero_rated_supplies', 'exempt_supplies',
                  'standard_rated_expenses', 'input_vat',
                  'adjustments', 'adjustment_reason', 'notes']
        widgets = {
            'period_start': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'period_end': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'adjustment_reason': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name == 'period_type':
                field.widget.attrs['class'] = 'form-select'
            elif 'date' not in field_name and field_name not in ['notes', 'adjustment_reason']:
                field.widget.attrs['class'] = 'form-control'
    
    def clean(self):
        cleaned_data = super().clean()
        adjustments = cleaned_data.get('adjustments', 0) or 0
        adjustment_reason = cleaned_data.get('adjustment_reason', '')
        
        # VAT adjustments require reason (FTA requirement)
        if adjustments != 0 and not adjustment_reason:
            raise ValidationError("Adjustment reason is mandatory for VAT adjustments.")
        
        return cleaned_data


class CorporateTaxForm(forms.ModelForm):
    class Meta:
        model = CorporateTaxComputation
        fields = ['fiscal_year', 'revenue', 'expenses', 'non_deductible_expenses', 
                  'exempt_income', 'other_adjustments', 'notes']
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name == 'fiscal_year':
                field.widget.attrs['class'] = 'form-select'
                field.queryset = FiscalYear.objects.filter(is_active=True)
            elif field_name != 'notes':
                field.widget.attrs['class'] = 'form-control'


class BudgetForm(forms.ModelForm):
    class Meta:
        model = Budget
        fields = ['name', 'fiscal_year', 'period_type', 'department', 'notes']
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['fiscal_year', 'period_type']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name != 'notes':
                field.widget.attrs['class'] = 'form-control'
        self.fields['fiscal_year'].queryset = FiscalYear.objects.filter(is_active=True, is_closed=False)


class BudgetLineForm(forms.ModelForm):
    class Meta:
        model = BudgetLine
        fields = ['account', 'jan', 'feb', 'mar', 'apr', 'may', 'jun', 
                  'jul', 'aug', 'sep', 'oct', 'nov', 'dec', 'notes']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].widget.attrs['class'] = 'form-select'
        self.fields['account'].queryset = Account.objects.filter(
            is_active=True, 
            account_type__in=['income', 'expense']
        )
        for field_name in ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 
                          'jul', 'aug', 'sep', 'oct', 'nov', 'dec', 'notes']:
            self.fields[field_name].widget.attrs['class'] = 'form-control'


BudgetLineFormSet = forms.inlineformset_factory(
    Budget,
    BudgetLine,
    form=BudgetLineForm,
    extra=5,
    can_delete=True
)


class BankTransferForm(forms.ModelForm):
    class Meta:
        model = BankTransfer
        fields = ['transfer_date', 'from_bank', 'to_bank', 'amount', 'reference', 'notes']
        widgets = {
            'transfer_date': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'},
                format='%Y-%m-%d',
            ),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        from apps.finance.cash_payment_accounts import payment_bank_account_queryset
        instance = kwargs.get('instance')
        if not instance or not instance.pk:
            kwargs.setdefault('initial', {})
            kwargs['initial'].setdefault('transfer_date', date.today())
        super().__init__(*args, **kwargs)
        self.fields['transfer_date'].input_formats = ['%Y-%m-%d']
        sources = payment_bank_account_queryset()
        cash_labels = ('Cash', 'Petty Cash')
        for field_name, field in self.fields.items():
            if field_name in ['from_bank', 'to_bank']:
                field.widget.attrs['class'] = 'form-select'
                field.queryset = sources
                field.label_from_instance = lambda obj, labels=cash_labels: (
                    obj.name if (obj.bank_name or '') in labels else str(obj)
                )
            elif field_name not in ['transfer_date', 'notes']:
                field.widget.attrs['class'] = 'form-control'
    
    def clean(self):
        cleaned_data = super().clean()
        from_bank = cleaned_data.get('from_bank')
        to_bank = cleaned_data.get('to_bank')
        
        if from_bank and to_bank and from_bank == to_bank:
            raise ValidationError("Source and destination bank cannot be the same.")
        
        return cleaned_data


class BankReconciliationForm(forms.ModelForm):
    class Meta:
        model = BankReconciliation
        fields = ['bank_account', 'bank_statement', 'reconciliation_date', 'period_start', 'period_end',
                  'statement_opening_balance', 'statement_closing_balance', 'notes']
        widgets = {
            'reconciliation_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'period_start': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'period_end': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['bank_account', 'bank_statement']:
                field.widget.attrs['class'] = 'form-select'
                if field_name == 'bank_account':
                    field.queryset = BankAccount.objects.filter(is_active=True)
                else:
                    field.queryset = BankStatement.objects.filter(is_active=True, status__in=['draft', 'in_progress'])
            elif 'date' not in field_name and field_name != 'notes':
                field.widget.attrs['class'] = 'form-control'


class BankStatementForm(forms.ModelForm):
    """Form for creating/editing bank statements."""
    class Meta:
        model = BankStatement
        fields = ['bank_account', 'statement_start_date', 'statement_end_date', 
                  'opening_balance', 'closing_balance', 'notes']
        widgets = {
            'statement_start_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'statement_end_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['bank_account'].widget.attrs['class'] = 'form-select'
        self.fields['bank_account'].queryset = BankAccount.objects.filter(is_active=True)
        self.fields['opening_balance'].widget.attrs['class'] = 'form-control'
        self.fields['closing_balance'].widget.attrs['class'] = 'form-control'
    
    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get('statement_start_date')
        end_date = cleaned_data.get('statement_end_date')
        
        if start_date and end_date and start_date > end_date:
            raise ValidationError("Start date cannot be after end date.")
        
        return cleaned_data


class BankStatementLineForm(forms.ModelForm):
    """Form for bank statement lines."""
    class Meta:
        model = BankStatementLine
        fields = ['transaction_date', 'value_date', 'description', 'reference', 
                  'debit', 'credit', 'balance']
        widgets = {
            'transaction_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'value_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if 'date' not in field_name:
                field.widget.attrs['class'] = 'form-control'
    
    def clean(self):
        cleaned_data = super().clean()
        debit = cleaned_data.get('debit', 0) or 0
        credit = cleaned_data.get('credit', 0) or 0
        
        if debit > 0 and credit > 0:
            raise ValidationError("A line cannot have both debit and credit amounts.")
        
        if debit == 0 and credit == 0:
            raise ValidationError("Either debit or credit must be greater than zero.")
        
        return cleaned_data


BankStatementLineFormSet = forms.inlineformset_factory(
    BankStatement,
    BankStatementLine,
    form=BankStatementLineForm,
    extra=5,
    can_delete=True
)


class StatementLineMatchForm(forms.Form):
    """Form for manually matching statement lines."""
    statement_line = forms.ModelChoiceField(
        queryset=BankStatementLine.objects.filter(reconciliation_status='unmatched'),
        widget=forms.HiddenInput()
    )
    match_type = forms.ChoiceField(
        choices=[('payment', 'Payment'), ('journal', 'Journal Entry')],
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    payment = forms.ModelChoiceField(
        queryset=Payment.objects.filter(status='confirmed'),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    journal_line = forms.ModelChoiceField(
        queryset=JournalEntryLine.objects.filter(journal_entry__status='posted'),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    
    def clean(self):
        cleaned_data = super().clean()
        match_type = cleaned_data.get('match_type')
        payment = cleaned_data.get('payment')
        journal_line = cleaned_data.get('journal_line')
        
        if match_type == 'payment' and not payment:
            raise ValidationError("Please select a payment to match.")
        if match_type == 'journal' and not journal_line:
            raise ValidationError("Please select a journal entry line to match.")
        
        return cleaned_data


class AdjustmentForm(forms.Form):
    """Form for creating adjustment entries for unmatched statement lines."""
    ADJUSTMENT_TYPE_CHOICES = [
        ('bank_charge', 'Bank Charge'),
        ('bank_interest', 'Bank Interest'),
        ('fx_difference', 'FX Difference'),
        ('other', 'Other'),
    ]
    
    statement_line = forms.ModelChoiceField(
        queryset=BankStatementLine.objects.filter(reconciliation_status='unmatched'),
        widget=forms.HiddenInput()
    )
    adjustment_type = forms.ChoiceField(
        choices=ADJUSTMENT_TYPE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    expense_account = forms.ModelChoiceField(
        queryset=Account.objects.filter(is_active=True, account_type__in=['expense', 'income']),
        widget=forms.Select(attrs={'class': 'form-select'}),
        help_text="Select expense account for charges, income account for interest"
    )
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # For bank charges: expense accounts
        # For bank interest: income accounts
        self.fields['expense_account'].queryset = Account.objects.filter(
            is_active=True, 
            account_type__in=['expense', 'income']
        ).order_by('account_type', 'code')


class OpeningBalanceEntryForm(forms.ModelForm):
    """Form for creating Opening Balance Entries."""
    class Meta:
        model = OpeningBalanceEntry
        fields = ['entry_type', 'fiscal_year', 'entry_date', 'description', 'notes']
        widgets = {
            'entry_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['entry_type'].widget.attrs['class'] = 'form-select'
        self.fields['fiscal_year'].widget.attrs['class'] = 'form-select'
        self.fields['fiscal_year'].queryset = FiscalYear.objects.filter(is_active=True, is_closed=False)


class OpeningBalanceLineForm(forms.ModelForm):
    """Form for Opening Balance Entry lines."""
    class Meta:
        model = OpeningBalanceLine
        fields = ['account', 'description', 'customer', 'vendor', 'bank_account',
                  'debit', 'credit', 'reference_number', 'reference_date', 'due_date']
        widgets = {
            'reference_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['account', 'customer', 'vendor', 'bank_account']:
                field.widget.attrs['class'] = 'form-select'
            elif 'date' not in field_name:
                field.widget.attrs['class'] = 'form-control'
        
        self.fields['account'].queryset = Account.objects.filter(is_active=True)
        self.fields['bank_account'].queryset = BankAccount.objects.filter(is_active=True)
        self.fields['customer'].required = False
        self.fields['vendor'].required = False
        self.fields['bank_account'].required = False
    
    def clean(self):
        cleaned_data = super().clean()
        debit = cleaned_data.get('debit', 0) or 0
        credit = cleaned_data.get('credit', 0) or 0
        
        if debit > 0 and credit > 0:
            raise ValidationError("A line cannot have both debit and credit amounts.")
        
        if debit == 0 and credit == 0:
            raise ValidationError("Either debit or credit must be greater than zero.")
        
        return cleaned_data


OpeningBalanceLineFormSet = forms.inlineformset_factory(
    OpeningBalanceEntry,
    OpeningBalanceLine,
    form=OpeningBalanceLineForm,
    extra=5,
    can_delete=True
)


class WriteOffForm(forms.ModelForm):
    """Form for creating Write-Off entries."""
    class Meta:
        model = WriteOff
        fields = ['writeoff_type', 'writeoff_date', 'description', 'amount',
                  'source_account', 'expense_account', 'customer', 'vendor',
                  'reference_type', 'reference_number', 'notes']
        widgets = {
            'writeoff_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name in ['writeoff_type', 'source_account', 'expense_account', 'customer', 'vendor']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name not in ['writeoff_date', 'description', 'notes']:
                field.widget.attrs['class'] = 'form-control'
        
        # Source account - typically AR or AP
        self.fields['source_account'].queryset = Account.objects.filter(
            is_active=True, 
            account_type__in=['asset', 'liability']
        )
        # Expense account for write-off
        self.fields['expense_account'].queryset = Account.objects.filter(
            is_active=True, 
            account_type='expense'
        )
        self.fields['customer'].required = False
        self.fields['vendor'].required = False
    
    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount and amount <= 0:
            raise ValidationError("Amount must be greater than zero.")
        return amount

    def clean(self):
        cleaned = super().clean()
        source = cleaned.get('source_account')
        if source:
            from .party_ledger import control_account_ids
            ar_ids, ap_ids = control_account_ids()
            if source.pk in ar_ids and not cleaned.get('customer'):
                self.add_error('customer', 'Choose the customer: the source account is Accounts Receivable.')
            if source.pk in ap_ids and not cleaned.get('vendor'):
                self.add_error('vendor', 'Choose the vendor: the source account is Accounts Payable.')
        return cleaned


class ExchangeRateForm(forms.ModelForm):
    """Form for exchange rates."""
    class Meta:
        model = ExchangeRate
        fields = ['currency_code', 'rate_date', 'rate', 'source']
        widgets = {
            'rate_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if 'date' not in field_name:
                field.widget.attrs['class'] = 'form-control'
        self.fields['currency_code'].widget.attrs['placeholder'] = 'USD, EUR, GBP, etc.'
        self.fields['source'].widget.attrs['placeholder'] = 'e.g., UAE Central Bank'
    
    def clean_currency_code(self):
        code = self.cleaned_data.get('currency_code', '').upper()
        if len(code) != 3:
            raise ValidationError("Currency code must be 3 characters (ISO 4217).")
        return code
