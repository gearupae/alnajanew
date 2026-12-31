"""
Purchase Forms - Including Expense Claims and Recurring Expenses

VAT LOGIC (Tax Code Driven - SAP/Oracle Standard):
- VAT is ALWAYS derived from a TaxCode
- No Tax Code = No VAT (Out of Scope)
- VAT rate is read-only, computed from Tax Code
"""
import copy

from decimal import Decimal

from django import forms
from django.db.models import Q
from django.core.exceptions import ValidationError
from django.forms import inlineformset_factory
from .models import (
    Vendor, PurchaseRequest, PurchaseRequestItem,
    PurchaseOrder, PurchaseOrderItem, VendorBill, VendorBillItem,
    ExpenseClaim, ExpenseClaimItem, RecurringExpense,
    DebitNote, DebitNoteLine,
)
from apps.finance.models import TaxCode
from apps.projects.models import Project


def _resolve_hidden_is_active(form):
    if 'is_active' in form.data:
        return True
    if form.instance.pk:
        return form.instance.is_active
    return True


class BillPurchaseOrderSelect(forms.Select):
    """Purchase order choices tagged with their vendor for the bill form filter."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs,
        )
        instance = getattr(value, 'instance', None)
        if instance is not None and getattr(instance, 'vendor_id', None):
            option['attrs']['data-vendor-id'] = str(instance.vendor_id)
        return option


class VendorForm(forms.ModelForm):
    """Form for creating/editing vendors."""
    
    class Meta:
        model = Vendor
        fields = [
            'name', 'contact_person', 'email', 'phone', 'address',
            'city', 'country', 'trn', 'website', 'trn_document', 'trade_license_document',
            'payment_terms', 'credit_limit', 'status', 'notes',
        ]
        widgets = {
            'address': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'trn_document': forms.FileInput(
                attrs={
                    'class': 'form-control form-control-sm',
                    'accept': '.pdf,.jpg,.jpeg,.png,.webp,.heic',
                }
            ),
            'trade_license_document': forms.FileInput(
                attrs={
                    'class': 'form-control form-control-sm',
                    'accept': '.pdf,.jpg,.jpeg,.png,.webp,.heic',
                }
            ),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['trn_document'].required = False
        self.fields['trade_license_document'].required = False
        self.fields['trn'].label = 'Tax Registration Number (TRN)'
        self.fields['website'].required = False
        self.fields['payment_terms'].widget.attrs.update({
            'class': 'form-control',
            'placeholder': 'Net 30',
        })
        self.fields['credit_limit'].widget = forms.NumberInput(
            attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}
        )
        self.fields['city'].widget.attrs.update({'class': 'form-control', 'placeholder': 'City'})
        self.fields['country'].widget.attrs.update({'class': 'form-control', 'placeholder': 'Country'})
        for field_name, field in self.fields.items():
            if field_name in ('address', 'notes', 'payment_terms', 'credit_limit', 'city', 'country'):
                continue
            elif field_name in ('trn_document', 'trade_license_document'):
                continue
            elif field_name == 'status':
                field.widget.attrs['class'] = 'form-select'
            else:
                field.widget.attrs['class'] = 'form-control'
            if field_name == 'trn':
                field.widget.attrs['placeholder'] = 'VAT / TRN number'
            elif field_name == 'website':
                field.widget.attrs['placeholder'] = 'gear-up.ae, www.gear-up.ae, or https://gear-up.ae'
        if not self.is_bound and not self.instance.pk:
            if 'country' not in self.initial:
                self.initial['country'] = 'United Arab Emirates'

    def clean_website(self):
        from apps.crm.utils import normalize_customer_website

        raw = self.cleaned_data.get('website') or ''
        try:
            return normalize_customer_website(raw)
        except ValidationError:
            raise forms.ValidationError(
                'Enter a valid website (e.g. gear-up.ae, www.gear-up.ae, or https://gear-up.ae).'
            )

    def clean(self):
        cleaned = super().clean()
        if self.data.get('trn_document-clear') in ('on', 'true', '1'):
            cleaned['trn_document'] = False
        if self.data.get('trade_license_document-clear') in ('on', 'true', '1'):
            cleaned['trade_license_document'] = False
        return cleaned


class PurchaseRequestForm(forms.ModelForm):
    """Form for creating/editing purchase requests."""

    edit_exclude = ['service_request']

    class Meta:
        model = PurchaseRequest
        fields = [
            'is_active', 'date', 'required_by_date', 'department', 'priority', 'status',
            'vendor', 'service_request', 'notes',
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'required_by_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'department': forms.Select(attrs={'class': 'form-select'}),
            'priority': forms.Select(attrs={'class': 'form-select'}),
            'vendor': forms.Select(attrs={'class': 'form-select select2-pr-vendor'}),
            'service_request': forms.Select(attrs={'class': 'form-select select2-pr-sr'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.hr.models import Department

        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        is_edit = self.instance and self.instance.pk
        if is_edit:
            for field_name in self.edit_exclude:
                if field_name in self.fields:
                    del self.fields[field_name]

        self.fields['department'].queryset = Department.objects.filter(is_active=True)
        self.fields['department'].required = False
        self.fields['status'].widget.attrs['class'] = 'form-select'
        self.fields['vendor'].queryset = Vendor.objects.filter(is_active=True).order_by('name')
        self.fields['vendor'].required = False
        self.fields['vendor'].empty_label = '— Select vendor —'

        if not is_edit:
            from apps.service_request.models import ServiceRequest

            self.fields['service_request'].queryset = ServiceRequest.objects.filter(
                status='approved', is_active=True
            ).order_by('-date', '-pk')
            preselect = self.data.get('service_request') if self.data else None
            if not preselect and self.initial.get('service_request'):
                preselect = self.initial.get('service_request')
            if preselect:
                self.fields['service_request'].queryset = (
                    self.fields['service_request'].queryset
                    | ServiceRequest.objects.filter(pk=preselect, is_active=True)
                ).distinct()
            self.fields['service_request'].required = False
            self.fields['service_request'].empty_label = '— Optional —'
            if not self.is_bound:
                self.fields['is_active'].initial = True

        self.fields['required_by_date'].required = False
        self.fields['notes'].required = False
        if self.instance and self.instance.pk and self.instance.status not in ('draft', 'returned'):
            self.fields['status'].disabled = True
            self.fields['status'].help_text = 'Status is changed through approval workflow, not manual edit.'

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned

    def clean_service_request(self):
        val = self.cleaned_data.get('service_request')
        return val or None


class PurchaseRequestItemForm(forms.ModelForm):
    class Meta:
        model = PurchaseRequestItem
        fields = ['inventory_item', 'description', 'quantity', 'unit', 'estimated_price']
        widgets = {
            'description': forms.TextInput(attrs={
                'class': 'form-control form-control-sm item-description-input',
                'placeholder': 'Optional custom description…',
            }),
            'estimated_price': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
            'quantity': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.inventory.models import Item

        self.fields['inventory_item'].queryset = Item.objects.filter(
            is_active=True, status='active'
        ).order_by('name')
        self.fields['inventory_item'].required = False
        self.fields['inventory_item'].empty_label = '— Select inventory item —'
        self.fields['inventory_item'].widget.attrs['class'] = 'form-select item-inventory-select'
        self.fields['description'].required = False

        self.fields['unit'].widget.attrs['class'] = 'form-select'
        for name, field in self.fields.items():
            if name in ('inventory_item', 'unit', 'description'):
                continue
            if field.widget.attrs.get('class') != 'form-select':
                field.widget.attrs['class'] = 'form-control'

        if not self.instance.pk:
            self.fields['quantity'].initial = Decimal('0')

        self.fields['quantity'].widget.attrs.update(
            {'class': 'form-control item-qty', 'step': '0.01', 'min': '0', 'inputmode': 'decimal'}
        )
        self.fields['estimated_price'].widget.attrs.update(
            {'class': 'form-control item-cost', 'step': '0.01', 'min': '0'}
        )

    def clean(self):
        cleaned = super().clean()
        from apps.inventory.quantity import check_whole_quantity

        check_whole_quantity(self, cleaned)
        if cleaned.get('DELETE'):
            return cleaned

        inv = cleaned.get('inventory_item')
        desc = (cleaned.get('description') or '').strip()
        qty = cleaned.get('quantity')
        if qty is None:
            qty = Decimal('0')
        price = cleaned.get('estimated_price')
        if price is None:
            price = Decimal('0')

        if inv:
            if qty <= 0:
                raise forms.ValidationError({'quantity': 'Enter a quantity greater than zero.'})
            return cleaned

        if desc and qty > 0:
            return cleaned

        if self.instance.pk and (self.instance.description or '').strip():
            return cleaned

        if qty > 0 or price > 0:
            raise forms.ValidationError(
                {'inventory_item': 'Select an inventory item or enter a service description.'}
            )
        return cleaned


class BasePurchaseRequestItemFormSet(forms.BaseInlineFormSet):
    """Skip unsaved rows with no catalog item selected (matches dynamic Add Item rows)."""

    def _should_delete_form(self, form):
        if super()._should_delete_form(form):
            return True
        if not form.instance.pk and form.cleaned_data:
            desc = (form.cleaned_data.get('description') or '').strip()
            if not form.cleaned_data.get('inventory_item') and not desc:
                return True
        return False


PurchaseRequestItemFormSet = forms.inlineformset_factory(
    PurchaseRequest,
    PurchaseRequestItem,
    form=PurchaseRequestItemForm,
    formset=BasePurchaseRequestItemFormSet,
    extra=1,
    can_delete=True
)


class PurchaseOrderForm(forms.ModelForm):
    """Form for creating/editing purchase orders."""
    
    class Meta:
        model = PurchaseOrder
        fields = [
            'is_active', 'vendor', 'project', 'purchase_request', 'service_request',
            'order_date', 'expected_delivery_date', 'notes',
            'terms_and_conditions',
            'prepared_by', 'prepared_by_signature', 'approved_by_name', 'approved_by_signature',
            'prices_include_vat', 'discount_type', 'discount_value', 'round_off',
        ]
        widgets = {
            'order_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'expected_delivery_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'terms_and_conditions': forms.Textarea(attrs={'rows': 6, 'class': 'form-control'}),
            'prepared_by': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Name'}),
            'prepared_by_signature': forms.FileInput(attrs={'class': 'form-control', 'accept': 'image/*'}),
            'approved_by_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Name'}),
            'approved_by_signature': forms.FileInput(attrs={'class': 'form-control', 'accept': 'image/*'}),
            'discount_type': forms.Select(attrs={'class': 'form-select', 'id': 'id_discount_type'}),
            'discount_value': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'min': '0', 'id': 'id_discount_value'},
            ),
            'round_off': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'id': 'id_round_off'},
            ),
        }
    
    # Fields to exclude when editing (source is set at creation only)
    edit_exclude = ['purchase_request', 'service_request']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        is_edit = self.instance and self.instance.pk
        
        # When editing, exclude PR/SR - source is set at creation only, avoids validation issues
        if is_edit:
            for f in self.edit_exclude:
                if f in self.fields:
                    del self.fields[f]
        elif not self.is_bound:
            self.fields['is_active'].initial = True
        
        self.fields['vendor'].queryset = Vendor.objects.filter(is_active=True, status='active')
        self.fields['vendor'].widget.attrs.update({
            'class': 'form-select select2-po-vendor',
            'id': 'id_vendor',
        })

        self.fields['project'].queryset = Project.objects.filter(is_active=True).exclude(
            status='cancelled'
        ).order_by('project_code', 'name')
        self.fields['project'].required = False
        self.fields['project'].widget.attrs.update({
            'class': 'form-select select2-po-project',
            'id': 'id_project',
        })
        self.fields['project'].empty_label = '— None (not charged to a project) —'
        
        if not is_edit:
            # Show approved PRs (create form only)
            approved_prs = PurchaseRequest.objects.filter(is_active=True, status='approved')
            self.fields['purchase_request'].queryset = approved_prs
            self.fields['purchase_request'].widget.attrs['class'] = 'form-select'
            self.fields['purchase_request'].required = False
            self.fields['purchase_request'].empty_label = "— Optional —"
            
            # Show approved SRs (create form only)
            from apps.service_request.models import ServiceRequest
            approved_srs = ServiceRequest.objects.filter(is_active=True, status='approved')
            preselect = self.data.get('service_request') if self.data else None
            if not preselect and self.initial.get('service_request'):
                preselect = self.initial.get('service_request')
            if preselect:
                approved_srs = (
                    approved_srs | ServiceRequest.objects.filter(pk=preselect, is_active=True)
                ).distinct()
            self.fields['service_request'].queryset = approved_srs.order_by('-date', '-pk')
            self.fields['service_request'].widget.attrs['class'] = 'form-select select2-po-sr'
            self.fields['service_request'].required = False
            self.fields['service_request'].empty_label = "— Optional —"

        self.fields['expected_delivery_date'].required = False
        self.fields['notes'].required = False
        self.fields['terms_and_conditions'].required = False
        self.fields['terms_and_conditions'].label = 'Terms & conditions'
        self.fields['prepared_by'].required = False
        self.fields['prepared_by'].label = 'Prepared by'
        self.fields['prepared_by_signature'].required = False
        self.fields['prepared_by_signature'].label = 'Prepared by signature'
        self.fields['approved_by_name'].required = False
        self.fields['approved_by_name'].label = 'Approved by'
        self.fields['approved_by_signature'].required = False
        self.fields['approved_by_signature'].label = 'Approved by signature'
        if not self.instance.pk and not self.is_bound:
            from apps.settings_app.models import PurchaseOrderTermsTemplate

            from apps.core.html_text import html_to_plain_breaks

            default_terms = html_to_plain_breaks(
                PurchaseOrderTermsTemplate.get_default_body() or ''
            )
            if default_terms:
                self.fields['terms_and_conditions'].initial = default_terms

        tax_inclusive = (
            self.instance.prices_include_vat
            if self.instance.pk
            else False
        )
        if self.is_bound:
            tax_inclusive = self.data.get('prices_include_vat') == 'yes'
        self.fields['prices_include_vat'] = forms.ChoiceField(
            choices=[('yes', 'Yes (VAT included)'), ('no', 'No (VAT excluded)')],
            label='Tax Inclusive',
            required=True,
            initial='yes' if tax_inclusive else 'no',
            widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_prices_include_vat'}),
            help_text='Yes = unit prices include VAT. No = prices are before VAT.',
        )
        # The saved value is a bool; the select's options are 'yes'/'no'. Without this the
        # model's True/False overrides the field initial, no option is selected and the
        # browser shows the first one (Yes), so reopening a document flips its tax setting.
        if not self.is_bound:
            self.initial['prices_include_vat'] = 'yes' if tax_inclusive else 'no'
        self.fields['discount_type'].label = 'Discount type'
        self.fields['discount_value'].label = 'Discount value'
        self.fields['round_off'].label = 'Round-off'
        self.fields['round_off'].help_text = (
            'Adjustment to grand total (e.g. ±0.01 for fils rounding). Use 0 if none.'
        )
        if not self.instance.pk and not self.is_bound:
            self.fields['discount_type'].initial = 'none'
            self.fields['discount_value'].initial = Decimal('0.00')
            self.fields['round_off'].initial = Decimal('0.00')

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
            cleaned['prices_include_vat'] = self.data.get('prices_include_vat') == 'yes'
        discount_type = cleaned.get('discount_type') or 'none'
        discount_value = cleaned.get('discount_value')
        round_off = cleaned.get('round_off')
        if discount_value is None:
            self.add_error('discount_value', 'Discount value is required.')
        if round_off is None:
            self.add_error('round_off', 'Round-off is required.')
        if discount_value is not None:
            if discount_type == 'none' and discount_value > 0:
                self.add_error(
                    'discount_value',
                    'Set discount value to 0 when discount type is None.',
                )
            if discount_type == 'percent' and discount_value > Decimal('100'):
                self.add_error('discount_value', 'Percentage discount cannot exceed 100.')
        return cleaned

    def clean_service_request(self):
        """Ensure empty value is None - From SR is optional."""
        val = self.cleaned_data.get('service_request')
        return val if val else None
    
    def clean_purchase_request(self):
        """Ensure empty value is None - From PR is optional."""
        val = self.cleaned_data.get('purchase_request')
        return val if val else None

    def save(self, commit=True):
        instance = super().save(commit=False)
        if self.instance.pk:
            instance.status = (
                PurchaseOrder.objects.filter(pk=self.instance.pk)
                .values_list('status', flat=True)
                .first()
                or self.instance.status
            )
        else:
            instance.status = 'draft'
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class PurchaseOrderItemForm(forms.ModelForm):
    """
    Form for purchase order line items.
    Tax Code determines VAT rate - No Tax Code = 0% VAT (Out of Scope)
    """

    class Meta:
        model = PurchaseOrderItem
        fields = ['inventory_item', 'description', 'quantity', 'unit_price', 'tax_code', 'is_vat_inclusive']
        widgets = {
            'description': forms.TextInput(
                attrs={
                    'class': 'form-control form-control-sm item-description mt-1',
                    'placeholder': 'Line description (optional)',
                    'maxlength': '500',
                }
            ),
            'quantity': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
            'unit_price': forms.NumberInput(attrs={'step': '0.01', 'min': '0'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.inventory.models import Item

        self.fields['inventory_item'].queryset = Item.objects.filter(
            is_active=True, status='active'
        ).order_by('name')
        self.fields['inventory_item'].required = False
        self.fields['inventory_item'].empty_label = '— Select inventory item —'
        self.fields['inventory_item'].widget.attrs['class'] = (
            'form-select form-select-sm item-inventory-select'
        )
        self.fields['description'].required = False

        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['tax_code'].empty_label = '-- No Tax (Out of Scope) --'
        self.fields['tax_code'].widget.attrs['class'] = (
            'form-select form-select-sm item-tax-code'
        )

        self.fields['is_vat_inclusive'].widget = forms.HiddenInput()
        self.fields['is_vat_inclusive'].initial = False

        self.fields['quantity'].widget.attrs.update(
            {'class': 'form-control form-control-sm item-qty', 'step': '0.01', 'min': '0', 'inputmode': 'decimal'}
        )
        self.fields['unit_price'].widget.attrs.update(
            {'class': 'form-control form-control-sm item-price', 'step': '0.01', 'min': '0'}
        )

        if not self.instance.pk:
            self.fields['quantity'].initial = Decimal('0')
            self.fields['unit_price'].initial = Decimal('0')
            default_tax_code = TaxCode.objects.filter(is_active=True, is_default=True).first()
            if default_tax_code:
                self.fields['tax_code'].initial = default_tax_code
    
    def clean(self):
        cleaned = super().clean()
        from apps.inventory.quantity import check_whole_quantity

        check_whole_quantity(self, cleaned)
        if cleaned.get('DELETE'):
            return cleaned

        inv = cleaned.get('inventory_item')
        desc = (cleaned.get('description') or '').strip()
        qty = cleaned.get('quantity')
        if qty is None:
            qty = Decimal('0')
        price = cleaned.get('unit_price')
        if price is None:
            price = Decimal('0')

        if inv:
            if qty <= 0:
                raise forms.ValidationError({'quantity': 'Enter a quantity greater than zero.'})
            return cleaned

        if desc and qty > 0:
            return cleaned

        if self.instance.pk and desc:
            return cleaned

        if qty > 0 or price > 0:
            raise forms.ValidationError(
                {'inventory_item': 'Select an inventory item or enter a service description.'}
            )
        return cleaned


class BasePurchaseOrderItemFormSet(forms.BaseInlineFormSet):
    """Formset that skips empty extra rows (allows status-only edits)."""
    
    def _should_delete_form(self, form):
        if super()._should_delete_form(form):
            return True
        if not form.instance.pk and form.cleaned_data:
            desc = (form.cleaned_data.get('description') or '').strip()
            if not form.cleaned_data.get('inventory_item') and not desc:
                return True
        return False


PurchaseOrderItemFormSet = forms.inlineformset_factory(
    PurchaseOrder,
    PurchaseOrderItem,
    form=PurchaseOrderItemForm,
    extra=1,
    can_delete=True,
    formset=BasePurchaseOrderItemFormSet
)


class VendorBillForm(forms.ModelForm):
    """Form for creating/editing vendor bills."""

    class Meta:
        model = VendorBill
        fields = [
            'vendor', 'project', 'purchase_order', 'goods_received',
            'vendor_invoice_number', 'bill_date', 'due_date', 'status', 'notes',
            'discount_type', 'discount_value', 'round_off',
        ]
        widgets = {
            'bill_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'goods_received': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'discount_type': forms.Select(attrs={'class': 'form-select', 'id': 'id_discount_type'}),
            'discount_value': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'min': '0', 'id': 'id_discount_value'},
            ),
            'round_off': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'id': 'id_round_off'},
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['vendor'].queryset = Vendor.objects.filter(is_active=True).order_by('name')
        self.fields['vendor'].empty_label = '— Select vendor —'
        self.fields['vendor'].widget.attrs.update({
            'class': 'form-select select2-bill-vendor',
            'id': 'id_vendor',
        })
        self.fields['project'].queryset = Project.objects.filter(is_active=True).exclude(
            status='cancelled'
        ).order_by('name')
        self.fields['project'].required = False
        self.fields['project'].widget.attrs.update({
            'class': 'form-select select2-bill-project',
            'id': 'id_project',
        })
        self.fields['project'].empty_label = '— None (not charged to a project) —'
        self.fields['purchase_order'].queryset = (
            PurchaseOrder.objects.filter(is_active=True)
            .select_related('vendor')
            .order_by('-pk')
        )
        po_attrs = dict(self.fields['purchase_order'].widget.attrs)
        po_attrs.update({
            'class': 'form-select select2-bill-po',
            'id': 'id_purchase_order',
        })
        self.fields['purchase_order'].widget = BillPurchaseOrderSelect(attrs=po_attrs)
        self.fields['purchase_order'].required = False
        self.fields['purchase_order'].empty_label = '— Select purchase order —'
        # The replacement widget starts with no options (the rest load by AJAX search).
        # Render the current PO as an option, or the page shows no PO: "convert to bill"
        # loses its PO and vendor, and re-saving an edited bill clears its PO link.
        po_field = self.fields['purchase_order']
        if self.is_bound:
            current_po = self.data.get(self.add_prefix('purchase_order')) or None
        else:
            current_po = self.initial.get('purchase_order') or self.instance.purchase_order_id
        if hasattr(current_po, 'pk'):
            current_po = current_po.pk
        shown = copy.copy(po_field)
        shown.queryset = po_field.queryset.filter(pk=current_po) if str(current_po or '').isdigit() else po_field.queryset.none()
        po_field.widget.choices = shown.choices
        self.fields['status'].widget.attrs['class'] = 'form-select'
        self.fields['vendor_invoice_number'].widget.attrs['class'] = 'form-control'
        self.fields['vendor_invoice_number'].required = False
        self.fields['vendor_invoice_number'].label = 'Vendor invoice number'
        self.fields['notes'].required = False
        self.fields['goods_received'].label = 'Goods received'
        self.fields['goods_received'].help_text = (
            "Check if this bill is for goods already received into inventory. "
            "This will debit GRN Clearing instead of Expense."
        )
        self.fields['discount_type'].label = 'Discount type'
        self.fields['discount_value'].label = 'Discount value'
        self.fields['round_off'].label = 'Round-off'
        self.fields['round_off'].help_text = (
            'Adjustment to grand total (e.g. ±0.01 for fils rounding). Use 0 if none.'
        )
        if not self.is_bound and not self.instance.pk:
            self.fields['discount_type'].initial = 'none'
            self.fields['discount_value'].initial = Decimal('0.00')
            self.fields['round_off'].initial = Decimal('0.00')

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['goods_received'] = 'goods_received' in self.data
        discount_type = cleaned.get('discount_type') or 'none'
        discount_value = cleaned.get('discount_value')
        round_off = cleaned.get('round_off')
        if discount_value is None:
            self.add_error('discount_value', 'Discount value is required.')
        if round_off is None:
            self.add_error('round_off', 'Round-off is required.')
        if discount_value is not None:
            if discount_type == 'none' and discount_value > 0:
                self.add_error(
                    'discount_value',
                    'Set discount value to 0 when discount type is None.',
                )
            if discount_type == 'percent' and discount_value > Decimal('100'):
                self.add_error('discount_value', 'Percentage discount cannot exceed 100.')
        goods_received = cleaned.get('goods_received', False)
        po = cleaned.get('purchase_order')
        vendor = cleaned.get('vendor')

        if vendor and po and po.vendor_id != vendor.pk:
            self.add_error(
                'purchase_order',
                f'{po.po_number} is for {po.vendor}, not {vendor}. Choose a purchase order for this vendor.',
            )

        if goods_received and not po:
            self.add_error('purchase_order',
                           'A goods-received bill must be linked to a Purchase Order.')

        if goods_received and po and po.status not in ('partial_received', 'received'):
            self.add_error(
                'purchase_order',
                f'PO {po.po_number} must be partially or fully received before a GRN-matched bill.',
            )

        project = cleaned.get('project')
        if po and po.project_id and not project:
            cleaned['project'] = po.project

        return cleaned


class VendorBillProjectForm(forms.ModelForm):
    """Change project assignment on a posted vendor bill without full edit."""

    class Meta:
        model = VendorBill
        fields = ['project']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['project'].queryset = Project.objects.filter(is_active=True).exclude(
            status='cancelled'
        ).order_by('name')
        self.fields['project'].required = False
        self.fields['project'].widget.attrs['class'] = 'form-select'
        self.fields['project'].empty_label = '— None (not charged to a project) —'


class VendorBillItemForm(forms.ModelForm):
    """
    Form for vendor bill line items.
    Tax Code determines VAT rate - No Tax Code = 0% VAT (Out of Scope)
    """
    inventory_picker = forms.CharField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = VendorBillItem
        fields = ['description', 'quantity', 'unit_price', 'tax_code', 'is_vat_inclusive', 'purchase_order_item', 'account']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only new rows may be left blank. A saved line must always be validated, even
        # when unchanged; otherwise re-saving a bill skips it and reports "no lines".
        if not self.instance.pk:
            self.empty_permitted = True
        self.fields['description'].required = False
        self.fields['quantity'].required = False
        self.fields['unit_price'].required = False
        self.fields['purchase_order_item'].required = False
        self.fields['purchase_order_item'].widget = forms.HiddenInput()

        # GL account per line: offer leaf accounts only (parents can't be posted
        # to), default to the mapped vendor-bill expense account, user-changeable.
        from apps.finance.models import Account, AccountMapping
        parent_ids = (
            Account.objects.filter(is_active=True, parent__isnull=False)
            .values_list('parent_id', flat=True)
        )
        leaf_qs = Account.objects.filter(is_active=True).exclude(pk__in=list(parent_ids))
        current_acc_id = getattr(self.instance, 'account_id', None)
        if current_acc_id and not leaf_qs.filter(pk=current_acc_id).exists():
            from django.db.models import Q
            leaf_qs = Account.objects.filter(is_active=True).filter(
                Q(pk__in=leaf_qs.values('pk')) | Q(pk=current_acc_id)
            )
        self.fields['account'].queryset = leaf_qs.order_by('code')
        self.fields['account'].required = False
        self.fields['account'].empty_label = '-- Default expense account --'
        if not current_acc_id:
            default_expense = AccountMapping.require_account('vendor_bill_expense')
            if default_expense:
                self.fields['account'].initial = default_expense.pk
        for field_name, field in self.fields.items():
            if field_name in ['tax_code']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name == 'is_vat_inclusive':
                field.widget.attrs['class'] = 'form-check-input'
            else:
                field.widget.attrs['class'] = 'form-control'
        
        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['tax_code'].empty_label = "-- No Tax (Out of Scope) --"
        
        if not self.instance.pk:
            default_tax_code = TaxCode.objects.filter(is_active=True, is_default=True).first()
            if default_tax_code:
                self.fields['tax_code'].initial = default_tax_code

    def _resolve_description_from_picker(self, cleaned_data):
        """Resolve line description from inventory picker when JS sync missed it."""
        description = (cleaned_data.get('description') or '').strip()
        if description:
            return description

        picker = (cleaned_data.get('inventory_picker') or '').strip()
        if not picker:
            return ''

        if picker.startswith('custom:'):
            return picker[7:].strip()

        from apps.inventory.models import Item

        item = Item.usable().filter(pk=picker).only('name').first()
        return item.name if item else ''

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('DELETE'):
            return cleaned_data

        resolved = self._resolve_description_from_picker(cleaned_data)
        if resolved:
            cleaned_data['description'] = resolved

        description = (cleaned_data.get('description') or '').strip()
        unit_price = cleaned_data.get('unit_price')
        qty = cleaned_data.get('quantity')

        # Ignore blank new rows: the form keeps one ready below the last line, with qty 1.
        if not self.instance.pk and not description and not unit_price:
            return cleaned_data

        if not description:
            self.add_error('description', 'Description is required.')
        if not unit_price and unit_price != 0:
            self.add_error('unit_price', 'Unit price is required.')
        if qty is None or qty <= 0:
            self.add_error('quantity', 'Enter a quantity greater than zero.')
            return cleaned_data

        po_item = cleaned_data.get('purchase_order_item')
        if po_item and po_item.inventory_item_id:
            from apps.inventory.models import Item

            inv = po_item.inventory_item
            if inv.requires_whole_quantity():
                if qty != qty.to_integral_value():
                    self.add_error(
                        'quantity',
                        'Quantity must be a whole number for this item.',
                    )
                else:
                    cleaned_data['quantity'] = Item.normalize_quantity(inv, qty)
        return cleaned_data


class BaseVendorBillItemFormSet(forms.BaseInlineFormSet):
    def _is_blank_line(self, form):
        if not form.cleaned_data or form.cleaned_data.get('DELETE'):
            return True
        desc = (form.cleaned_data.get('description') or '').strip()
        qty = form.cleaned_data.get('quantity') or 0
        return not desc or qty <= 0

    def clean(self):
        super().clean()
        kept = 0
        for form in self.forms:
            if self._is_blank_line(form):
                continue
            kept += 1
        if kept == 0:
            raise forms.ValidationError('Add at least one bill line with quantity greater than zero.')

    def save_new_objects(self, commit=True):
        saved = []
        for form in self.extra_forms:
            if self._is_blank_line(form):
                continue
            saved.append(self.save_new(form, commit=commit))
        return saved


VendorBillItemFormSet = forms.inlineformset_factory(
    VendorBill,
    VendorBillItem,
    form=VendorBillItemForm,
    formset=BaseVendorBillItemFormSet,
    extra=0,
    can_delete=True
)


# ============ EXPENSE CLAIM FORMS ============

class ExpenseClaimForm(forms.ModelForm):
    """Form for creating/editing expense claims."""
    
    class Meta:
        model = ExpenseClaim
        fields = ['is_active', 'claim_date', 'description', 'project']
        widgets = {
            'claim_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'project': forms.Select(attrs={'class': 'form-select expense-claim-project-select'}),
        }

    def __init__(self, *args, **kwargs):
        data = kwargs.get('data', args[0] if args else None)
        if data is not None:
            raw = (data.get('project') or '').strip()
            if raw in {'— No project —', '-', 'None'}:
                data = data.copy()
                data['project'] = ''
                if args:
                    args = (data,) + args[1:]
                else:
                    kwargs['data'] = data

        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        self.fields['project'].required = False
        self.fields['project'].empty_label = '— No project —'
        project_qs = Project.objects.filter(is_active=True).exclude(
            status__in=['draft', 'cancelled']
        )
        if self.instance.pk and self.instance.project_id:
            project_qs = Project.objects.filter(
                Q(pk=self.instance.project_id) | Q(pk__in=project_qs)
            )
        if self.is_bound:
            posted = (self.data.get(self.add_prefix('project')) or '').strip()
            if posted.isdigit():
                project_qs = Project.objects.filter(
                    Q(pk=int(posted)) | Q(pk__in=project_qs)
                )
            self.fields['project'].queryset = project_qs.order_by('-start_date', '-pk')
        elif self.instance.pk and self.instance.project_id:
            self.fields['project'].queryset = project_qs.filter(pk=self.instance.project_id)
        else:
            self.fields['project'].queryset = Project.objects.none()
        if not self.is_bound and not self.instance.pk:
            self.fields['is_active'].initial = True

    def clean_project(self):
        raw = (self.data.get(self.add_prefix('project')) or '').strip()
        if not raw or raw in {'— No project —', '-', 'None'}:
            return None
        return self.cleaned_data.get('project')

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class ExpenseClaimItemForm(forms.ModelForm):
    """
    Form for expense claim line items.
    Tax Code determines VAT - No Tax Code or no receipt = 0% VAT
    """
    
    class Meta:
        model = ExpenseClaimItem
        fields = ['date', 'category', 'description', 'amount', 'tax_code', 'has_receipt', 
                  'receipt', 'is_non_deductible', 'expense_account']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        from apps.finance.models import Account
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if field_name == 'expense_account':
                field.widget.attrs['class'] = 'form-select select2-expense-claim-account'
                field.widget.attrs['data-placeholder'] = 'Search account by code or name…'
            elif field_name in ['category', 'tax_code']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name in ['has_receipt', 'is_non_deductible']:
                field.widget.attrs['class'] = 'form-check-input'
            elif field_name != 'date':
                field.widget.attrs['class'] = 'form-control'
        
        self.fields['expense_account'].queryset = Account.objects.filter(
            is_active=True, account_type='expense'
        ).order_by('code')
        self.fields['expense_account'].required = False
        self.fields['expense_account'].empty_label = '— Default —'
        
        # Set Tax Code queryset
        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['tax_code'].empty_label = "-- No Tax (Out of Scope) --"
    
    def clean(self):
        cleaned_data = super().clean()
        # The has_receipt checkbox has been removed from the UI. A line now
        # "has a receipt" (and may therefore claim input VAT) exactly when a
        # receipt file is attached. cleaned_data['receipt'] already reflects the
        # final state: a new upload or the existing file is truthy, a cleared or
        # never-set file is falsy -- so this covers upload, keep and clear.
        cleaned_data['has_receipt'] = bool(cleaned_data.get('receipt'))
        return cleaned_data


ExpenseClaimItemFormSet = forms.inlineformset_factory(
    ExpenseClaim,
    ExpenseClaimItem,
    form=ExpenseClaimItemForm,
    extra=1,
    can_delete=True
)


class ExpenseClaimPaymentForm(forms.Form):
    """Form for paying expense claims (from a bank/cash account or a credit card)."""

    FUNDS_SOURCE_CHOICES = [
        ('bank', 'Bank / Cash'),
        ('card', 'Credit Card'),
    ]

    funds_source = forms.ChoiceField(
        choices=FUNDS_SOURCE_CHOICES,
        initial='bank',
        label='Pay using',
        widget=forms.Select(attrs={'class': 'form-select', 'data-funds-source': 'true'})
    )
    bank_account = forms.ModelChoiceField(
        queryset=None,
        required=False,
        label='Paid from (Bank / Cash)',
        empty_label='Select bank or cash…',
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    credit_card = forms.ModelChoiceField(
        queryset=None,
        required=False,
        label='Credit Card',
        empty_label='Select credit card…',
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    payment_date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
    )
    payment_reference = forms.CharField(
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g., Transfer Ref'})
    )
    is_cheque = forms.BooleanField(
        required=False,
        label='Paid by cheque',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input', 'data-is-cheque': 'true'})
    )
    cheque_number = forms.CharField(
        max_length=100, required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Cheque no.'})
    )
    cheque_bank = forms.CharField(
        max_length=200, required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Drawee bank'})
    )
    cheque_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
    )

    def __init__(self, *args, **kwargs):
        from apps.finance.cash_payment_accounts import payment_bank_account_queryset
        from apps.finance.models import CreditCard
        super().__init__(*args, **kwargs)
        self.fields['bank_account'].queryset = payment_bank_account_queryset()
        self.fields['bank_account'].label_from_instance = lambda obj: (
            obj.name if (obj.bank_name or '') in ('Cash', 'Petty Cash') else str(obj)
        )
        self.fields['credit_card'].queryset = CreditCard.objects.filter(is_active=True)

    def clean(self):
        cleaned = super().clean()
        source = cleaned.get('funds_source')
        if source == 'card':
            if not cleaned.get('credit_card'):
                self.add_error('credit_card', 'Select the credit card used for this payment.')
            cleaned['bank_account'] = None
            # A card payment is never a cheque.
            cleaned['is_cheque'] = False
        else:
            if not cleaned.get('bank_account'):
                self.add_error('bank_account', 'Select the bank or cash account to pay from.')
            cleaned['credit_card'] = None

        if cleaned.get('is_cheque') and source != 'card':
            if not cleaned.get('cheque_number'):
                self.add_error('cheque_number', 'Cheque number is required for cheque payments.')
            if not cleaned.get('cheque_bank'):
                self.add_error('cheque_bank', 'Cheque bank is required for cheque payments.')
            if not cleaned.get('cheque_date'):
                self.add_error('cheque_date', 'Cheque date is required for cheque payments.')
        else:
            cleaned['cheque_number'] = ''
            cleaned['cheque_bank'] = ''
            cleaned['cheque_date'] = None
        return cleaned


# ============ RECURRING EXPENSE FORMS ============

class RecurringExpenseForm(forms.ModelForm):
    """Form for creating/editing recurring expenses."""
    
    class Meta:
        model = RecurringExpense
        fields = [
            'is_active', 'name', 'vendor', 'expense_account', 'tax_code',
            'amount', 'frequency', 'start_date', 'end_date',
            'payment_mode', 'bank_account', 'auto_post', 'description', 'status',
        ]
        widgets = {
            'start_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'end_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }
    
    def __init__(self, *args, **kwargs):
        from apps.finance.models import Account, TaxCode, BankAccount
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        
        # Set widget classes
        for field_name, field in self.fields.items():
            if field_name in ['vendor', 'expense_account', 'tax_code', 'frequency', 
                            'payment_mode', 'bank_account', 'status']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name in ['auto_post', 'is_active']:
                field.widget.attrs['class'] = 'form-check-input'
            elif 'date' not in field_name and field_name != 'description':
                field.widget.attrs['class'] = 'form-control'
        
        # Set querysets
        if self.is_bound:
            self.fields['vendor'].queryset = Vendor.objects.filter(is_active=True)
        elif self.instance.pk and self.instance.vendor_id:
            self.fields['vendor'].queryset = Vendor.objects.filter(
                pk=self.instance.vendor_id,
                is_active=True,
            )
        else:
            self.fields['vendor'].queryset = Vendor.objects.none()
        self.fields['vendor'].widget.attrs['class'] = 'form-select recurring-vendor-select'
        self.fields['expense_account'].queryset = Account.objects.filter(
            is_active=True, account_type='expense'
        )
        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['bank_account'].queryset = BankAccount.objects.filter(is_active=True)
        self.fields['bank_account'].required = False
        self.fields['end_date'].required = False
        self.fields['description'].required = False
        self.fields['amount'].widget = forms.NumberInput(attrs={
            'class': 'form-control', 'step': '0.01', 'min': '0', 'id': 'recurringAmountInput',
        })
        if not self.is_bound and not self.instance.pk:
            self.fields['is_active'].initial = True
    
    def clean(self):
        cleaned_data = super().clean()
        if self.is_bound:
            cleaned_data['is_active'] = _resolve_hidden_is_active(self)
        payment_mode = cleaned_data.get('payment_mode')
        bank_account = cleaned_data.get('bank_account')
        
        # Bank account required if payment mode is 'bank'
        if payment_mode == 'bank' and not bank_account:
            raise ValidationError({
                'bank_account': "Bank account is required for direct bank payment mode."
            })
        
        # End date must be after start date
        start_date = cleaned_data.get('start_date')
        end_date = cleaned_data.get('end_date')
        if start_date and end_date and end_date < start_date:
            raise ValidationError({
                'end_date': "End date must be after start date."
            })
        
        return cleaned_data


# ============ DEBIT NOTES ============

class DebitNoteForm(forms.ModelForm):
    class Meta:
        model = DebitNote
        fields = [
            'is_active', 'original_bill', 'issue_date', 'vendor_credit_note_ref',
            'vendor_credit_note_date', 'reason', 'reason_description',
        ]
        widgets = {
            'issue_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'vendor_credit_note_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'reason_description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        self.fields['original_bill'].queryset = VendorBill.objects.filter(
            is_active=True,
            status__in=DebitNote.DEBITABLE_BILL_STATUSES,
        ).select_related('vendor').order_by('-bill_date')
        self.fields['original_bill'].widget.attrs['class'] = 'form-select'
        self.fields['reason'].widget.attrs['class'] = 'form-select'
        self.fields['vendor_credit_note_ref'].widget.attrs['class'] = 'form-control'
        self.fields['vendor_credit_note_ref'].label = 'Vendor credit note ref'
        self.fields['vendor_credit_note_date'].label = 'Vendor credit note date'
        if self.instance.pk and self.instance.status != 'draft':
            for field in self.fields.values():
                field.disabled = True
        elif not self.is_bound and not self.instance.pk:
            self.fields['is_active'].initial = True

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        bill = cleaned.get('original_bill')
        reason = cleaned.get('reason')
        reason_desc = (cleaned.get('reason_description') or '').strip()
        if reason == 'other' and not reason_desc:
            self.add_error('reason_description', 'Required when reason is Other.')
        if bill and bill.status not in DebitNote.DEBITABLE_BILL_STATUSES:
            self.add_error('original_bill', 'Only posted vendor bills can be debited.')
        return cleaned


class DebitNoteLineForm(forms.ModelForm):
    DELETE = forms.BooleanField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = DebitNoteLine
        fields = ['bill_line', 'description', 'quantity', 'DELETE']
        widgets = {
            'bill_line': forms.HiddenInput(),
            'description': forms.TextInput(attrs={'class': 'form-control form-control-sm'}),
            'quantity': forms.NumberInput(attrs={
                'class': 'form-control form-control-sm text-end line-qty',
                'step': '0.01',
                'min': '0.01',
            }),
        }

    def __init__(self, *args, **kwargs):
        self.debit_note_pk = kwargs.pop('debit_note_pk', None)
        super().__init__(*args, **kwargs)
        self.fields['description'].required = False

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('DELETE'):
            return cleaned
        bill_line = cleaned.get('bill_line')
        quantity = cleaned.get('quantity')
        if bill_line and quantity is not None:
            remaining = DebitNoteLine.remaining_quantity(
                bill_line,
                exclude_debit_note_pk=self.debit_note_pk,
            )
            if quantity > remaining:
                raise ValidationError(
                    f'Quantity exceeds remaining debitable quantity ({remaining}).'
                )
        return cleaned


DebitNoteLineFormSet = inlineformset_factory(
    DebitNote,
    DebitNoteLine,
    form=DebitNoteLineForm,
    extra=0,
    can_delete=True,
    min_num=1,
    validate_min=True,
)
