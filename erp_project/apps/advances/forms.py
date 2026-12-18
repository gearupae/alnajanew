"""Forms for the Advances module."""
from datetime import date
from decimal import Decimal

from django import forms

from .models import (
    CustomerAdvance,
    CustomerAdvanceApplication,
    VendorAdvance,
    VendorAdvanceApplication,
    SecurityChequeOutward,
    split_amount_vat,
)


def _validate_cheque_fields(form, cleaned):
    """Require cheque number/bank/date when the cheque method is chosen;
    clear them otherwise. Shared by the advance forms."""
    if cleaned.get('payment_method') == 'cheque':
        if not cleaned.get('cheque_number'):
            form.add_error('cheque_number', 'Cheque number is required for cheque payments.')
        if not cleaned.get('cheque_bank'):
            form.add_error('cheque_bank', 'Cheque bank is required for cheque payments.')
        if not cleaned.get('cheque_date'):
            form.add_error('cheque_date', 'Cheque date is required for cheque payments.')
    else:
        cleaned['cheque_number'] = ''
        cleaned['cheque_bank'] = ''
        cleaned['cheque_date'] = None


class _BootstrapMixin:
    """Apply Bootstrap classes to all form fields."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, (forms.Select, forms.SelectMultiple)):
                widget.attrs.setdefault('class', 'form-select')
            elif isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault('class', 'form-check-input')
            elif isinstance(widget, forms.Textarea):
                widget.attrs.setdefault('class', 'form-control')
                widget.attrs.setdefault('rows', 2)
            else:
                widget.attrs.setdefault('class', 'form-control')


class CustomerAdvanceForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = CustomerAdvance
        fields = ['date', 'project', 'reference', 'payment_method', 'bank_account', 'cash_account',
                  'cheque_number', 'cheque_bank', 'cheque_date', 'prices_include_vat',
                  'amount', 'vat_amount', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'cheque_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, customer=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.finance.models import BankAccount, Account
        from apps.projects.models import Project
        from apps.core.visibility import filter_projects_for_user

        from apps.finance.payment_accounts import bank_accounts_qs as _bank_qs
        self.fields['bank_account'].queryset = _bank_qs()
        self.fields['bank_account'].required = False
        from apps.finance.payment_accounts import cash_gl_accounts_qs as _cash_qs
        self.fields['cash_account'].queryset = _cash_qs()
        self.fields['cash_account'].required = False
        self.fields['cash_account'].empty_label = 'Select cash account…'
        self.fields['cash_account'].label_from_instance = lambda obj: f'{obj.code} - {obj.name}'
        for f in ('cheque_number', 'cheque_bank', 'cheque_date'):
            self.fields[f].required = False
        self.fields['vat_amount'].help_text = 'Auto-calculated at 5% — you may override.'
        self.fields['amount'].widget.attrs['id'] = 'id_ca_amount'
        self.fields['vat_amount'].widget.attrs['id'] = 'id_ca_vat_amount'
        self.fields['prices_include_vat'].required = False
        self.fields['prices_include_vat'].label = 'Amount is VAT-inclusive'
        self.fields['prices_include_vat'].widget.attrs['id'] = 'id_ca_prices_include_vat'
        self.fields['amount'].label = 'Amount'

        project_qs = Project.objects.none()
        if customer:
            project_qs = Project.objects.filter(
                is_active=True,
                customer=customer,
            ).exclude(status='cancelled')
            if user:
                project_qs = filter_projects_for_user(project_qs, user)
        if self.instance and self.instance.project_id:
            project_qs = (
                project_qs | Project.objects.filter(pk=self.instance.project_id)
            ).distinct()
        self.fields['project'].queryset = project_qs.order_by('project_code', 'name')
        self.fields['project'].required = False
        self.fields['project'].empty_label = '— None —'
        self.customer = customer

    def clean(self):
        cleaned = super().clean()
        entered = cleaned.get('amount') or Decimal('0.00')
        if entered <= 0:
            self.add_error('amount', 'Amount must be greater than zero.')
        elif cleaned.get('prices_include_vat'):
            # Entered figure is gross — back-calculate net + VAT at 5%.
            net, vat = split_amount_vat(entered, True)
            cleaned['amount'] = net
            cleaned['vat_amount'] = vat
        else:
            vat = cleaned.get('vat_amount') or Decimal('0.00')
            if vat < 0:
                self.add_error('vat_amount', 'VAT amount cannot be negative.')

        method = cleaned.get('payment_method')
        if method == 'cash':
            if not cleaned.get('cash_account'):
                self.add_error('cash_account', 'Select the cash account the advance was received into.')
            cleaned['bank_account'] = None
        else:
            if not cleaned.get('bank_account'):
                self.add_error('bank_account', 'Select the bank account the advance was received into.')
            cleaned['cash_account'] = None

        _validate_cheque_fields(self, cleaned)
        project = cleaned.get('project')
        customer = getattr(self, 'customer', None)
        if project and customer and project.customer_id != customer.pk:
            self.add_error('project', 'Selected project does not belong to this customer.')
        return cleaned


class CustomerAdvancePostedEditForm(_BootstrapMixin, forms.ModelForm):
    """Non-financial fields only — advance is already posted to accounting."""

    class Meta:
        model = CustomerAdvance
        fields = ['project', 'reference', 'notes']

    def __init__(self, *args, customer=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.projects.models import Project
        from apps.core.visibility import filter_projects_for_user

        project_qs = Project.objects.none()
        if customer:
            project_qs = Project.objects.filter(
                is_active=True,
                customer=customer,
            ).exclude(status='cancelled')
            if user:
                project_qs = filter_projects_for_user(project_qs, user)
        if self.instance and self.instance.project_id:
            project_qs = (
                project_qs | Project.objects.filter(pk=self.instance.project_id)
            ).distinct()
        self.fields['project'].queryset = project_qs.order_by('project_code', 'name')
        self.fields['project'].required = False
        self.fields['project'].empty_label = '— None —'
        self.customer = customer

    def clean(self):
        cleaned = super().clean()
        project = cleaned.get('project')
        customer = getattr(self, 'customer', None)
        if project and customer and project.customer_id != customer.pk:
            self.add_error('project', 'Selected project does not belong to this customer.')
        return cleaned


class CustomerAdvanceApplicationForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = CustomerAdvanceApplication
        fields = ['invoice', 'date', 'amount_applied', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, advance=None, **kwargs):
        super().__init__(*args, **kwargs)
        if advance:
            from apps.sales.models import Invoice
            self.fields['invoice'].queryset = Invoice.objects.filter(
                customer=advance.customer,
                status__in=['posted', 'sent', 'partial', 'overdue'],
            ).order_by('-invoice_date')
            self.fields['invoice'].label_from_instance = lambda obj: (
                f'{obj.invoice_number} — AED {obj.total_amount:,.2f} '
                f'(due: AED {obj.total_amount - obj.paid_amount:,.2f})'
            )
        self.advance = advance

    def clean_amount_applied(self):
        amount = self.cleaned_data.get('amount_applied')
        if not amount or amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        if self.advance and amount > self.advance.balance:
            raise forms.ValidationError(
                f'Exceeds advance balance (AED {self.advance.balance:,.2f}).'
            )
        return amount

    def clean(self):
        cleaned = super().clean()
        invoice = cleaned.get('invoice')
        amount = cleaned.get('amount_applied') or Decimal('0.00')
        if invoice and amount:
            balance_due = invoice.total_amount - invoice.paid_amount
            if amount > balance_due:
                self.add_error(
                    'amount_applied',
                    f'Exceeds invoice balance due (AED {balance_due:,.2f}).',
                )
        return cleaned


class VendorAdvanceForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = VendorAdvance
        fields = ['date', 'reference', 'payment_method', 'bank_account', 'cash_account',
                  'credit_card', 'cheque_number', 'cheque_bank', 'cheque_date',
                  'prices_include_vat', 'amount', 'vat_amount', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'cheque_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.finance.models import BankAccount, CreditCard, Account
        from apps.finance.payment_accounts import bank_accounts_qs as _bank_qs
        self.fields['bank_account'].queryset = _bank_qs()
        self.fields['bank_account'].required = False
        from apps.finance.payment_accounts import cash_gl_accounts_qs as _cash_qs
        self.fields['cash_account'].queryset = _cash_qs()
        self.fields['cash_account'].required = False
        self.fields['cash_account'].empty_label = 'Select cash account…'
        self.fields['cash_account'].label_from_instance = lambda obj: f'{obj.code} - {obj.name}'
        from apps.finance.payment_accounts import credit_cards_qs as _card_qs
        self.fields['credit_card'].queryset = _card_qs()
        self.fields['credit_card'].required = False
        self.fields['credit_card'].empty_label = 'Select credit card…'
        for f in ('cheque_number', 'cheque_bank', 'cheque_date'):
            self.fields[f].required = False
        self.fields['vat_amount'].required = False
        self.fields['vat_amount'].help_text = 'Input VAT — auto-calculated at 5%, you may override.'
        self.fields['vat_amount'].widget.attrs['id'] = 'id_va_vat_amount'
        self.fields['amount'].widget.attrs['id'] = 'id_va_amount'
        self.fields['prices_include_vat'].required = False
        self.fields['prices_include_vat'].label = 'Amount is VAT-inclusive'
        self.fields['prices_include_vat'].widget.attrs['id'] = 'id_va_prices_include_vat'

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if not amount or amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        return amount

    def clean(self):
        cleaned = super().clean()
        entered = cleaned.get('amount') or Decimal('0.00')
        if entered > 0:
            if cleaned.get('prices_include_vat'):
                net, vat = split_amount_vat(entered, True)
                cleaned['amount'] = net
                cleaned['vat_amount'] = vat
            else:
                vat = cleaned.get('vat_amount') or Decimal('0.00')
                if vat < 0:
                    self.add_error('vat_amount', 'VAT amount cannot be negative.')
                cleaned['vat_amount'] = vat
        method = cleaned.get('payment_method')
        if method == 'card':
            if not cleaned.get('credit_card'):
                self.add_error('credit_card', 'Select the credit card used for this advance.')
            cleaned['bank_account'] = None
            cleaned['cash_account'] = None
            # A card payment is never a cheque.
            cleaned['cheque_number'] = ''
            cleaned['cheque_bank'] = ''
            cleaned['cheque_date'] = None
        elif method == 'cash':
            if not cleaned.get('cash_account'):
                self.add_error('cash_account', 'Select the cash account the advance was paid from.')
            cleaned['bank_account'] = None
            cleaned['credit_card'] = None
            cleaned['cheque_number'] = ''
            cleaned['cheque_bank'] = ''
            cleaned['cheque_date'] = None
        else:
            if not cleaned.get('bank_account'):
                self.add_error('bank_account', 'Select the bank account the advance was paid from.')
            cleaned['cash_account'] = None
            cleaned['credit_card'] = None
            _validate_cheque_fields(self, cleaned)
        return cleaned


class VendorAdvanceApplicationForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = VendorAdvanceApplication
        fields = ['bill', 'date', 'amount_applied', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, advance=None, **kwargs):
        super().__init__(*args, **kwargs)
        if advance:
            from apps.purchase.models import VendorBill
            self.fields['bill'].queryset = VendorBill.objects.filter(
                vendor=advance.vendor,
                status__in=['posted', 'pending', 'partial', 'overdue'],
            ).order_by('-bill_date')
            self.fields['bill'].label_from_instance = lambda obj: (
                f'{obj.bill_number} — AED {obj.total_amount:,.2f} '
                f'(due: AED {obj.total_amount - obj.paid_amount:,.2f})'
            )
        self.advance = advance

    def clean_amount_applied(self):
        amount = self.cleaned_data.get('amount_applied')
        if not amount or amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        if self.advance and amount > self.advance.balance:
            raise forms.ValidationError(
                f'Exceeds advance balance (AED {self.advance.balance:,.2f}).'
            )
        return amount

    def clean(self):
        cleaned = super().clean()
        bill = cleaned.get('bill')
        amount = cleaned.get('amount_applied') or Decimal('0.00')
        if bill and amount:
            balance_due = bill.total_amount - bill.paid_amount
            if amount > balance_due:
                self.add_error(
                    'amount_applied',
                    f'Exceeds bill balance due (AED {balance_due:,.2f}).',
                )
        return cleaned


class SecurityChequeOutwardForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = SecurityChequeOutward
        fields = [
            'vendor', 'cheque_number', 'cheque_date', 'bank_name',
            'amount', 'issued_date', 'purpose', 'notes',
        ]
        widgets = {
            'cheque_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'issued_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.purchase.models import Vendor
        self.fields['vendor'].queryset = Vendor.objects.filter(is_active=True).order_by('name')
        self.fields['vendor'].required = True
        self.fields['vendor'].label = 'Vendor / Party'
        self.fields['vendor'].label_from_instance = lambda obj: obj.name

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if not amount or amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        return amount


class SecurityChequeEncashForm(_BootstrapMixin, forms.Form):
    encash_date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        initial=date.today,
    )
    bank_account = forms.ModelChoiceField(
        queryset=None,
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='Bank Account',
    )
    confirm = forms.BooleanField(
        required=True,
        label='I confirm this cheque has been encashed and the amount should be credited from the bank.',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.finance.models import BankAccount
        from apps.finance.payment_accounts import bank_accounts_qs as _bank_qs
        self.fields['bank_account'].queryset = _bank_qs()


class SecurityChequeReturnForm(_BootstrapMixin, forms.Form):
    return_date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        initial=date.today,
        label='Return Date',
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        label='Notes',
    )
