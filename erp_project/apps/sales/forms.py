"""
Sales Forms - Tax Code Driven VAT (SAP/Oracle Standard)

VAT is ALWAYS derived from a TaxCode:
- No Tax Code = No VAT (Out of Scope)
- VAT rate is read-only, computed from Tax Code
"""
from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Prefetch
from django.forms.models import BaseInlineFormSet
from decimal import Decimal
from .models import Estimate, EstimateItem, Invoice, InvoiceItem, CreditNote, CreditNoteLine
from apps.crm.models import Customer
from apps.finance.models import TaxCode
from apps.inventory.models import ItemBaseGroup
from apps.projects.forms import project_staff_choice_label
from apps.projects.models import Project
from .estimate_csv import get_default_estimate_csv_tax_code
from .vat_pricing import default_prices_include_vat
from .invoice_project_link import get_invoice_project, save_invoice_project_link

User = get_user_model()


class EstimateForm(forms.ModelForm):
    """Form for creating/editing estimates."""

    scope = forms.MultipleChoiceField(
        choices=Estimate.SCOPE_CHOICES,
        required=False,
        label='Scope',
        widget=forms.SelectMultiple(
            attrs={
                'class': 'form-select',
                'size': '4',
            }
        ),
    )

    scope_of_work = forms.ChoiceField(
        required=False,
        label='Scope of work',
        choices=[],
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    class Meta:
        model = Estimate
        fields = [
            'is_active', 'customer', 'assigned_to', 'prepared_by', 'document_title', 'project',
            'scope', 'type_of_occupancy', 'type_of_work', 'scope_of_work',
            'date', 'valid_until',
            'discount_type', 'discount_value', 'prices_include_vat', 'round_off',
            'show_rates_on_pdf', 'show_group_totals_on_pdf',
            'show_brand_name_on_pdf', 'show_stamp_on_pdf',
            'notes', 'terms_and_conditions',
            'authorized_signature',
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'valid_until': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'notes': forms.Textarea(
                attrs={
                    'rows': 4,
                    'class': 'form-control estimate-internal-notes',
                    'placeholder': 'For your team only — not shown on the estimate PDF or to the client.',
                }
            ),
            'terms_and_conditions': forms.Textarea(attrs={'rows': 8, 'class': 'form-control'}),
            'prepared_by': forms.TextInput(attrs={'class': 'form-control'}),
            'document_title': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'QUOTATION',
                'list': 'estimate-title-suggestions',
            }),
            'discount_value': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
            'round_off': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'id': 'id_round_off'},
            ),
            'authorized_signature': forms.FileInput(attrs={'class': 'form-control'}),
            'show_rates_on_pdf': forms.CheckboxInput(
                attrs={'class': 'form-check-input', 'role': 'switch'},
            ),
            'show_group_totals_on_pdf': forms.CheckboxInput(
                attrs={'class': 'form-check-input', 'role': 'switch'},
            ),
            'show_brand_name_on_pdf': forms.CheckboxInput(
                attrs={'class': 'form-check-input', 'role': 'switch'},
            ),
            'show_stamp_on_pdf': forms.CheckboxInput(
                attrs={'class': 'form-check-input', 'role': 'switch'},
            ),
        }

    def _resolve_customer_preset_id(self):
        if self.instance.pk and self.instance.customer_id:
            return self.instance.customer_id
        if self.is_bound:
            raw = (self.data.get('customer') or '').strip()
            if raw.isdigit():
                return int(raw)
        raw = self.initial.get('customer')
        if raw is not None and str(raw).isdigit():
            return int(raw)
        return None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        preset_customer_id = self._resolve_customer_preset_id()
        allowed_customer_ids = set()
        if preset_customer_id:
            allowed_customer_ids.add(preset_customer_id)
        # On a bound submit (e.g. editing a draft invoice/quotation), also allow
        # the customer the user actually selected. Without this the queryset is
        # pinned to the document's original customer, so changing it is rejected
        # as an invalid choice and the save silently fails.
        if self.is_bound:
            raw = (self.data.get(self.add_prefix('customer')) or '').strip()
            if raw.isdigit():
                allowed_customer_ids.add(int(raw))
        if allowed_customer_ids:
            self.fields['customer'].queryset = Customer.objects.filter(pk__in=allowed_customer_ids)
        else:
            self.fields['customer'].queryset = Customer.objects.none()
        self.fields['customer'].label_from_instance = lambda c: c.picker_option_label
        self.fields['customer'].empty_label = '— Select customer —'
        # Keep Django validation required but omit HTML required (blocks Select2 clear).
        self.fields['customer'].widget.is_required = False
        self.fields['customer'].widget.attrs['class'] = 'form-select estimate-customer-select'
        from .picker_labels import estimate_project_choice_label

        self.fields['project'].queryset = (
            Project.objects.filter(is_active=True)
            .prefetch_related(
                Prefetch(
                    'estimates',
                    queryset=Estimate.objects.filter(is_active=True).order_by('-date', '-pk'),
                    to_attr='_prefetched_estimates_active',
                )
            )
            .order_by('-created_at')
        )
        self.fields['project'].label_from_instance = estimate_project_choice_label
        self.fields['project'].required = False
        self.fields['project'].empty_label = '— Select project —'
        self.fields['project'].widget.is_required = False
        self.fields['project'].widget.attrs['class'] = 'form-select'
        self.fields['assigned_to'].queryset = (
            User.objects.filter(is_active=True)
            .select_related('employee_profile')
            .order_by('first_name', 'last_name', 'username')
        )
        self.fields['assigned_to'].label_from_instance = project_staff_choice_label
        self.fields['assigned_to'].widget.attrs['class'] = 'form-select'
        self.fields['assigned_to'].required = False
        self.fields['assigned_to'].label = 'Assigned to'
        self.fields['valid_until'].required = False
        self.fields['date'].input_formats = ['%Y-%m-%d']
        self.fields['valid_until'].input_formats = ['%Y-%m-%d']
        self.fields['discount_type'].widget.attrs['class'] = 'form-select'
        self.fields['notes'].required = False
        self.fields['terms_and_conditions'].required = False
        self.fields['prepared_by'].required = False
        self.fields['document_title'].label = 'Title (PDF header)'
        self.fields['document_title'].required = True
        if not self.instance.pk and not self.is_bound:
            self.fields['document_title'].initial = 'QUOTATION'
        for field_name in ('type_of_occupancy', 'type_of_work'):
            field = self.fields[field_name]
            field.required = False
            field.widget.attrs['class'] = 'form-select'
        self.fields['type_of_occupancy'].label = 'Type of occupancy'
        self.fields['type_of_work'].label = 'Type of work'
        scope_choices = [('', '---------')] + [
            (name, name) for name in ItemBaseGroup.names_with_active_subgroup_items()
        ]
        if self.instance and self.instance.pk and self.instance.scope_of_work:
            current_scope = self.instance.scope_of_work
            if current_scope not in {value for value, _ in scope_choices if value}:
                scope_choices.append((current_scope, self.instance.scope_of_work_label))
        self.fields['scope_of_work'].choices = scope_choices
        self.fields['show_rates_on_pdf'].label = 'Show rates & line totals on PDF'
        self.fields['show_rates_on_pdf'].required = False
        self.fields['show_group_totals_on_pdf'].label = 'Show group totals on PDF'
        self.fields['show_group_totals_on_pdf'].required = False
        self.fields['show_brand_name_on_pdf'].label = 'Show brand name'
        self.fields['show_brand_name_on_pdf'].required = False
        self.fields['show_stamp_on_pdf'].label = 'Show stamp on PDF'
        self.fields['show_stamp_on_pdf'].required = False
        tax_inclusive = (
            self.instance.prices_include_vat
            if self.instance.pk
            else default_prices_include_vat()
        )
        if self.is_bound:
            tax_inclusive = self.data.get('prices_include_vat') == 'yes'
        self.fields['prices_include_vat'] = forms.ChoiceField(
            choices=[('yes', 'Yes'), ('no', 'No')],
            label='Tax inclusive',
            required=True,
            initial='yes' if tax_inclusive else 'no',
            widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_prices_include_vat'}),
            help_text='Yes = line rates include VAT. No = rates are before VAT.',
        )
        # The saved value is a bool; the select's options are 'yes'/'no'. Without this the
        # model's True/False overrides the field initial, no option is selected and the
        # browser shows the first one (Yes), so reopening a document flips its tax setting.
        if not self.is_bound:
            self.initial['prices_include_vat'] = 'yes' if tax_inclusive else 'no'
        self.fields['round_off'].label = 'Round-off'
        self.fields['round_off'].help_text = (
            'Adjustment to grand total (e.g. ±0.01 for fils rounding). Use 0 if none.'
        )
        if not self.instance.pk and not self.is_bound:
            self.fields['show_brand_name_on_pdf'].initial = True
            self.fields['is_active'].initial = True
            self.fields['round_off'].initial = Decimal('0.00')

        if self.instance.pk:
            self.initial['scope'] = list(self.instance.scope or [])

    def clean(self):
        cleaned_data = super().clean()
        # Bootstrap switches omit unchecked boxes from POST; force explicit booleans.
        if self.is_bound:
            for field_name in (
                'is_active',
                'show_rates_on_pdf',
                'show_group_totals_on_pdf',
                'show_brand_name_on_pdf',
            ):
                cleaned_data[field_name] = field_name in self.data
            cleaned_data['prices_include_vat'] = self.data.get('prices_include_vat') == 'yes'
        round_off = cleaned_data.get('round_off')
        if round_off is None:
            self.add_error('round_off', 'Round-off is required.')
        document_title = (cleaned_data.get('document_title') or '').strip()
        if not document_title:
            self.add_error('document_title', 'Title is required.')
        else:
            cleaned_data['document_title'] = document_title
        project = cleaned_data.get('project')
        customer = cleaned_data.get('customer')
        if project and customer and project.customer_id and project.customer_id != customer.pk:
            self.add_error('project', 'Selected project belongs to a different customer.')
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.pk:
            instance.status = Estimate.objects.values_list('status', flat=True).get(pk=instance.pk)
        if commit:
            instance.save()
        return instance


class EstimateItemForm(forms.ModelForm):
    """
    Form for estimate line items.
    Tax Code determines VAT rate - No Tax Code = 0% VAT (Out of Scope)
    """

    class Meta:
        model = EstimateItem
        fields = [
            'group_name', 'group_qty_multiplier', 'sort_order', 'inventory_item', 'description', 'quantity', 'unit_price',
            'profit_type', 'profit_value', 'rate', 'tax_code', 'is_vat_inclusive',
        ]
        widgets = {
            'group_name': forms.TextInput(attrs={
                'class': 'form-control form-control-sm item-group-name',
                'placeholder': 'PDF section',
                'list': 'estimate-group-names',
                'title': 'Estimate / PDF section title for this line. Editing this does not change inventory masters—only how this estimate is grouped on the PDF.',
            }),
            'group_qty_multiplier': forms.NumberInput(attrs={
                'class': 'form-control form-control-sm item-group-qty-mult',
                'step': '0.01',
                'min': '0.01',
                'title': 'Multiplied with qty for every line in this group (effective qty = qty × group ×).',
            }),
            'sort_order': forms.HiddenInput(),
            'description': forms.TextInput(attrs={'class': 'form-control form-control-sm'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control form-control-sm item-qty', 'step': '0.01', 'min': '0.01'}),
            'unit_price': forms.NumberInput(attrs={'class': 'form-control form-control-sm item-base-price', 'step': '0.01', 'min': '0'}),
            'profit_type': forms.Select(attrs={'class': 'form-select form-select-sm item-profit-type'}),
            'profit_value': forms.NumberInput(attrs={'class': 'form-control form-control-sm item-profit-value', 'step': '0.01', 'min': '0'}),
            'rate': forms.NumberInput(attrs={'class': 'form-control form-control-sm item-rate', 'step': '0.01', 'readonly': 'readonly'}),
            'inventory_item': forms.Select(attrs={'class': 'form-select form-select-sm item-inventory'}),
            'is_vat_inclusive': forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.inventory.models import Item

        self.fields['inventory_item'].queryset = Item.usable().order_by('name')
        self.fields['inventory_item'].required = False
        self.fields['inventory_item'].empty_label = '-- Select from inventory --'
        self.fields['description'].required = False
        self.fields['unit_price'].required = False
        self.fields['profit_value'].required = False
        self.fields['rate'].required = False

        for field_name, field in self.fields.items():
            if field_name in ['tax_code']:
                field.widget.attrs['class'] = 'form-select form-select-sm item-tax-code'
            elif field_name not in ('inventory_item', 'profit_type', 'profit_value', 'rate', 'group_name', 'group_qty_multiplier', 'sort_order', 'description', 'quantity', 'unit_price', 'is_vat_inclusive'):
                pass

        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['tax_code'].empty_label = "-- No Tax (Out of Scope) --"

        self.fields['profit_type'].choices = [
            ('none', 'None'),
            ('percent', 'Percent (%)'),
            ('amount', 'AED per unit'),
        ]
        self.fields['profit_value'].label = 'Profit'
        self.fields['profit_value'].help_text = 'Percent markup on base, or AED added to base per unit (not one lump for the whole line).'

        self.fields['group_name'].required = False
        self.fields['group_name'].help_text = 'Shown when this estimate is printed / on the PDF; does not update inventory.'
        self.fields['group_qty_multiplier'].required = False
        self.fields['group_qty_multiplier'].label = 'Group ×'

        if not self.instance.pk:
            default_tax_code = get_default_estimate_csv_tax_code()
            if default_tax_code:
                self.fields['tax_code'].initial = default_tax_code.pk

    def clean(self):
        cleaned = super().clean()
        from apps.inventory.quantity import check_whole_quantity

        check_whole_quantity(self, cleaned)
        inv = cleaned.get('inventory_item')
        unit_price = cleaned.get('unit_price')
        if inv and unit_price is not None:
            item = EstimateItem(
                unit_price=unit_price,
                profit_type=cleaned.get('profit_type') or 'none',
                profit_value=cleaned.get('profit_value') or Decimal('0'),
            )
            rate = item.compute_rate()
            err = inv.quote_rate_bounds_error(unit_price, rate)
            if err:
                highlight = 'profit_value' if (
                    (cleaned.get('profit_type') or 'none') != 'none'
                    and (cleaned.get('profit_value') or 0) > 0
                ) else 'unit_price'
                self.add_error(highlight, err)
        mult = cleaned.get('group_qty_multiplier')
        if mult is not None and mult < Decimal('1'):
            self.add_error('group_qty_multiplier', 'Group multiplier must be at least 1.')
        return cleaned


def estimate_line_is_empty(cleaned_data, instance=None):
    """True when a line has no inventory, description, or base price."""
    if not cleaned_data or cleaned_data.get('DELETE'):
        return False
    inv = cleaned_data.get('inventory_item')
    desc = (cleaned_data.get('description') or '').strip()
    unit_price = cleaned_data.get('unit_price')
    if unit_price is None and instance is not None:
        unit_price = instance.unit_price
    try:
        price = Decimal(str(unit_price or '0'))
    except Exception:
        price = Decimal('0')
    return not inv and not desc and price <= 0


class EstimateItemInlineFormSet(BaseInlineFormSet):
    """Hide the default DELETE checkbox; removal is done via the row ✕ (still posts DELETE)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        default_tax_code = get_default_estimate_csv_tax_code()
        if not default_tax_code:
            return
        for form in self.forms:
            if form.instance.pk:
                continue
            if form.initial.get('tax_code'):
                continue
            form.initial['tax_code'] = default_tax_code.pk
            form.fields['tax_code'].initial = default_tax_code.pk

    def clean(self):
        super().clean()
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            if estimate_line_is_empty(form.cleaned_data, form.instance):
                if form.instance.pk:
                    form.cleaned_data['DELETE'] = True

    def save_new_objects(self, commit=True):
        self.new_objects = []
        for form in self.extra_forms:
            if not form.has_changed():
                continue
            if not form.cleaned_data or form.cleaned_data.get('DELETE'):
                continue
            if estimate_line_is_empty(form.cleaned_data):
                continue
            self.new_objects.append(self.save_new(form, commit=commit))
            if not commit:
                self.saved_forms.append(form)
        return self.new_objects

    def save(self, commit=True):
        # Parent estimate is saved in the view; do not re-save here (would overwrite header fields).
        return super(BaseInlineFormSet, self).save(commit=commit)

    def add_fields(self, form, index):
        super().add_fields(form, index)
        if self.can_delete and 'DELETE' in form.fields:
            form.fields['DELETE'].label = ''
            form.fields['DELETE'].widget.attrs.update(
                {'class': 'd-none', 'aria-hidden': 'true', 'tabindex': '-1'}
            )


EstimateItemFormSet = forms.inlineformset_factory(
    Estimate,
    EstimateItem,
    form=EstimateItemForm,
    formset=EstimateItemInlineFormSet,
    extra=0,
    can_delete=True,
    validate_min=False,
    min_num=0,
)


class InvoiceForm(forms.ModelForm):
    """Form for creating/editing invoices."""

    def _resolve_customer_preset_id(self):
        if self.instance.pk and self.instance.customer_id:
            return self.instance.customer_id
        if self.is_bound:
            raw = (self.data.get('customer') or '').strip()
            if raw.isdigit():
                return int(raw)
        raw = self.initial.get('customer')
        if raw is not None and str(raw).isdigit():
            return int(raw)
        return None

    project = forms.ModelChoiceField(
        queryset=Project.objects.none(),
        required=False,
        label='Project',
        widget=forms.Select(attrs={'class': 'form-select', 'id': 'id_project'}),
    )
    
    class Meta:
        model = Invoice
        fields = [
            'is_active', 'customer', 'estimate', 'invoice_date', 'due_date',
            'status', 'document_title', 'notes', 'terms_and_conditions', 'show_stamp_on_pdf',
            'prepared_by', 'prepared_by_signature', 'approved_by_name', 'approved_by_signature',
            'prices_include_vat',
            'discount_type', 'discount_value', 'round_off',
        ]
        widgets = {
            'invoice_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'document_title': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'TAX INVOICE',
                'list': 'invoice-title-suggestions',
                'id': 'id_document_title',
            }),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
            'terms_and_conditions': forms.Textarea(attrs={'rows': 8, 'class': 'form-control'}),
            'discount_type': forms.Select(attrs={'class': 'form-select', 'id': 'id_discount_type'}),
            'discount_value': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'min': '0', 'id': 'id_discount_value'},
            ),
            'round_off': forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'id': 'id_round_off'},
            ),
            'show_stamp_on_pdf': forms.CheckboxInput(
                attrs={'class': 'form-check-input', 'role': 'switch', 'id': 'id_show_stamp_on_pdf'},
            ),
            'prepared_by': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Name'}),
            'prepared_by_signature': forms.FileInput(attrs={'class': 'form-control', 'accept': 'image/*'}),
            'approved_by_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Name'}),
            'approved_by_signature': forms.FileInput(attrs={'class': 'form-control', 'accept': 'image/*'}),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        preset_customer_id = self._resolve_customer_preset_id()
        allowed_customer_ids = set()
        if preset_customer_id:
            allowed_customer_ids.add(preset_customer_id)
        # On a bound submit (e.g. editing a draft invoice/quotation), also allow
        # the customer the user actually selected. Without this the queryset is
        # pinned to the document's original customer, so changing it is rejected
        # as an invalid choice and the save silently fails.
        if self.is_bound:
            raw = (self.data.get(self.add_prefix('customer')) or '').strip()
            if raw.isdigit():
                allowed_customer_ids.add(int(raw))
        if allowed_customer_ids:
            self.fields['customer'].queryset = Customer.objects.filter(pk__in=allowed_customer_ids)
        else:
            self.fields['customer'].queryset = Customer.objects.none()
        self.fields['customer'].label_from_instance = lambda c: c.picker_option_label
        self.fields['customer'].empty_label = '— Select customer —'
        self.fields['customer'].widget.is_required = False
        self.fields['customer'].widget.attrs['class'] = 'form-select estimate-customer-select'
        self.fields['customer'].widget.attrs['id'] = 'id_customer'
        self.fields['estimate'].queryset = Estimate.objects.filter(is_active=True).select_related('customer').order_by('-created_at')
        self.fields['estimate'].required = False
        self.fields['estimate'].empty_label = '— No linked estimate —'
        self.fields['estimate'].widget.attrs['class'] = 'form-select invoice-estimate-select'
        self.fields['estimate'].label_from_instance = lambda est: f'{est.display_estimate_number} — {est.customer.display_name}'
        self.fields['status'].widget.attrs['class'] = 'form-select'
        self.fields['document_title'].label = 'Title bar (PDF header)'
        self.fields['document_title'].required = True
        if not self.instance.pk and not self.is_bound:
            self.fields['document_title'].initial = 'TAX INVOICE'
        self.fields['notes'].required = False
        self.fields['show_stamp_on_pdf'].required = False
        self.fields['show_stamp_on_pdf'].label = 'Show stamp on PDF'
        if not self.instance.pk and not self.is_bound:
            self.fields['show_stamp_on_pdf'].initial = True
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
            from apps.core.html_text import html_to_plain_breaks
            from apps.settings_app.models import InvoiceTermsTemplate

            default_terms = html_to_plain_breaks(
                InvoiceTermsTemplate.get_default_body() or ''
            )
            if default_terms:
                self.fields['terms_and_conditions'].initial = default_terms
        tax_inclusive = (
            self.instance.prices_include_vat
            if self.instance.pk
            else default_prices_include_vat()
        )
        if self.is_bound:
            tax_inclusive = self.data.get('prices_include_vat') == 'yes'
        self.fields['prices_include_vat'] = forms.ChoiceField(
            choices=[('yes', 'Yes'), ('no', 'No')],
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
        if not self.instance.pk:
            self.fields['discount_type'].initial = 'none'
            self.fields['discount_value'].initial = Decimal('0.00')
            self.fields['round_off'].initial = Decimal('0.00')
        self.fields['invoice_date'].input_formats = ['%Y-%m-%d']
        self.fields['due_date'].required = False
        self.fields['due_date'].input_formats = ['%Y-%m-%d']

        self.fields['project'].queryset = (
            Project.objects.filter(is_active=True)
            .exclude(status='cancelled')
            .select_related('customer')
            .order_by('-created_at')
        )
        from .picker_labels import invoice_project_choice_label

        self.fields['project'].label_from_instance = invoice_project_choice_label
        if not self.is_bound and self.initial.get('project'):
            self.fields['project'].initial = self.initial.get('project')
        if self.instance and self.instance.pk:
            linked = get_invoice_project(self.instance)
            if linked:
                self.fields['project'].initial = linked.pk
        elif not self.is_bound:
            self.fields['is_active'].initial = True

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            if 'is_active' in self.data:
                cleaned['is_active'] = True
            elif self.instance.pk:
                cleaned['is_active'] = self.instance.is_active
            else:
                cleaned['is_active'] = True
            cleaned['prices_include_vat'] = self.data.get('prices_include_vat') == 'yes'
        customer = cleaned.get('customer')
        project = cleaned.get('project')
        # Existing invoices keep the customer they already have.
        if customer and not (self.instance.pk and self.instance.customer_id == customer.pk):
            from apps.crm.customer_compliance import customer_documents_block_message

            blocked = customer_documents_block_message(customer)
            if blocked:
                self.add_error('customer', blocked)
        if project and customer and project.customer_id and project.customer_id != customer.pk:
            self.add_error(
                'project',
                'Selected project belongs to a different customer.',
            )
        document_title = (cleaned.get('document_title') or '').strip()
        if not document_title:
            self.add_error('document_title', 'Title bar text is required.')
        else:
            cleaned['document_title'] = document_title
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

    def save(self, commit=True):
        invoice = super().save(commit=commit)
        if commit:
            project = self.cleaned_data.get('project')
            if not project and invoice.estimate_id:
                from .invoice_project_link import resolve_estimate_project

                project = resolve_estimate_project(invoice.estimate)
            save_invoice_project_link(invoice, project)
        return invoice


class InvoiceItemForm(forms.ModelForm):
    """
    Form for invoice line items.
    Tax Code determines VAT rate - No Tax Code = 0% VAT (Out of Scope)
    """
    
    class Meta:
        model = InvoiceItem
        fields = [
            'inventory_item', 'description', 'quantity', 'unit_price', 'tax_code', 'is_vat_inclusive', 'account',
        ]
        widgets = {
            'inventory_item': forms.HiddenInput(attrs={'class': 'invoice-inventory-id-input'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control form-control-sm item-qty', 'step': '0.01', 'min': '0.01'}),
            'is_vat_inclusive': forms.HiddenInput(),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['inventory_item'].required = False
        self.fields['description'].required = False
        self.fields['unit_price'].required = False
        for field_name, field in self.fields.items():
            if field_name in ['tax_code']:
                field.widget.attrs['class'] = 'form-select'
            elif field_name == 'inventory_item':
                field.widget.attrs['class'] = 'invoice-inventory-id-input'
            else:
                field.widget.attrs['class'] = 'form-control'
        
        self.fields['tax_code'].queryset = TaxCode.objects.filter(is_active=True)
        self.fields['tax_code'].required = False
        self.fields['tax_code'].empty_label = "-- No Tax (Out of Scope) --"

        # Per-line revenue account: leaf accounts only, default to the mapped
        # sales-revenue account, user-changeable.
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
        self.fields['account'].empty_label = '-- Default sales account --'
        if not current_acc_id:
            default_sales = AccountMapping.get_account('sales_invoice_revenue', raise_error=False)
            if default_sales:
                self.fields['account'].initial = default_sales.pk

        qty = self.initial.get('quantity')
        if qty is None and getattr(self.instance, 'quantity', None) is not None:
            qty = self.instance.quantity
        if qty is not None:
            try:
                q = Decimal(str(qty))
                if q == q.to_integral_value():
                    self.initial['quantity'] = int(q)
            except Exception:
                pass

        if not self.instance.pk:
            default_tax_code = get_default_estimate_csv_tax_code()
            if default_tax_code:
                self.fields['tax_code'].initial = default_tax_code.pk

    def clean(self):
        cleaned_data = super().clean()
        from apps.inventory.quantity import check_whole_quantity

        check_whole_quantity(self, cleaned_data)
        description = (cleaned_data.get('description') or '').strip()
        unit_price = cleaned_data.get('unit_price')
        if not description and not unit_price:
            return cleaned_data
        if not description:
            self.add_error('description', 'Description is required.')
        if not unit_price and unit_price != 0:
            self.add_error('unit_price', 'Unit price is required.')
        return cleaned_data


class InvoiceItemInlineFormSet(BaseInlineFormSet):
    """Skip blank new rows: the form keeps one ready below the last line."""

    def _should_delete_form(self, form):
        if super()._should_delete_form(form):
            return True
        data = getattr(form, 'cleaned_data', None)
        if form.instance.pk or not data:
            return False
        return (
            not data.get('inventory_item')
            and not (data.get('description') or '').strip()
            and not data.get('unit_price')
        )


InvoiceItemFormSet = forms.inlineformset_factory(
    Invoice,
    InvoiceItem,
    form=InvoiceItemForm,
    formset=InvoiceItemInlineFormSet,
    extra=0,
    can_delete=True,
    validate_min=False,
    min_num=0,
)

InvoiceItemCreateFormSet = forms.inlineformset_factory(
    Invoice,
    InvoiceItem,
    form=InvoiceItemForm,
    formset=InvoiceItemInlineFormSet,
    extra=1,
    can_delete=True,
    validate_min=False,
    min_num=0,
)


class PrefilledInvoiceItemCreateFormSet(InvoiceItemCreateFormSet):
    """Optional initial rows when opening create invoice from a project / quotation."""

    def __init__(self, *args, prefill_rows=None, **kwargs):
        if prefill_rows and not args:
            kwargs.setdefault('initial', prefill_rows)
            kwargs['extra'] = max(len(prefill_rows), 1)
        super().__init__(*args, **kwargs)


# ============ TAX CREDIT NOTES ============

class CreditNoteForm(forms.ModelForm):
    class Meta:
        model = CreditNote
        fields = [
            'is_active', 'original_invoice', 'issue_date', 'trigger_event_date',
            'reason', 'reason_description',
        ]
        widgets = {
            'issue_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'trigger_event_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'reason_description': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        self.fields['original_invoice'].queryset = Invoice.objects.filter(
            is_active=True,
            status__in=CreditNote.CREDITABLE_INVOICE_STATUSES,
        ).select_related('customer').order_by('-invoice_date')
        self.fields['original_invoice'].empty_label = '— Select posted invoice —'
        self.fields['original_invoice'].label_from_instance = (
            lambda inv: f'{inv.invoice_number} — {inv.customer.display_name}'
        )
        self.fields['original_invoice'].widget.attrs['class'] = 'form-select credit-note-invoice-select'
        self.fields['reason'].widget.attrs['class'] = 'form-select'
        self.fields['reason_description'].widget.attrs['class'] = 'form-control'
        if self.instance.pk and self.instance.status != 'draft':
            for field in self.fields.values():
                field.disabled = True
        elif not self.is_bound and not self.instance.pk:
            self.fields['is_active'].initial = True

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            if 'is_active' in self.data:
                cleaned['is_active'] = True
            elif self.instance.pk:
                cleaned['is_active'] = self.instance.is_active
            else:
                cleaned['is_active'] = True
        invoice = cleaned.get('original_invoice')
        issue_date = cleaned.get('issue_date')
        trigger_date = cleaned.get('trigger_event_date')
        reason = cleaned.get('reason')
        reason_desc = (cleaned.get('reason_description') or '').strip()
        if reason == 'other' and not reason_desc:
            self.add_error('reason_description', 'Required when reason is Other.')
        if invoice and invoice.status not in CreditNote.CREDITABLE_INVOICE_STATUSES:
            self.add_error('original_invoice', 'Only posted invoices can be credited.')
        if issue_date and trigger_date and issue_date < trigger_date:
            self.add_error('issue_date', 'Issue date cannot be before the trigger event date.')
        return cleaned

