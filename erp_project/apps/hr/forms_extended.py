"""Additional HR forms (attendance, compliance, payroll settings)."""

import json
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from apps.hr.attendance_utils import attendance_overlap_message, bulk_present_block_message
from apps.hr.models import Employee
from apps.hr.models_extended import (
    AttendanceRecord,
    AttendanceSettings,
    EmployeeAdvance,
    EmployeeHolding,
    Holiday,
    EmployeeHRProfile,
    KSACompliance,
    PayrollSettings,
    PayrollTemplate,
    UAECompliance,
)
from apps.hr.payroll_allowances import normalize_template_allowance_lines_json
from apps.projects.models import Project


def _resolve_hidden_is_active(form):
    if 'is_active' in form.data:
        return True
    if form.instance.pk:
        return form.instance.is_active
    return True


class PayrollSettingsForm(forms.ModelForm):
    class Meta:
        model = PayrollSettings
        fields = [
            'late_deduction_amount',
            'working_days_in_month',
            'overtime_rate_multiplier',
            'hr_notification_email',
            'iloe_deduct_via_payroll',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name == 'iloe_deduct_via_payroll':
                field.widget.attrs['class'] = 'form-check-input'
            else:
                field.widget.attrs['class'] = 'form-control'
        if 'working_days_in_month' in self.fields:
            self.fields['working_days_in_month'].label = 'Working days in month'
            self.fields['working_days_in_month'].help_text = (
                'Hourly salary = monthly salary ÷ this value ÷ 8 hours.'
            )


class PayrollTemplateForm(forms.ModelForm):
    """Allowance lines JSON is kept in hidden field `allowance_lines` (filled by JS on submit)."""

    allowance_lines = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={'id': 'allowance-lines-json'}),
    )

    class Meta:
        model = PayrollTemplate
        fields = ['name', 'company', 'location', 'basic_salary', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'company': forms.Select(attrs={'class': 'form-select'}),
            'location': forms.Select(attrs={'class': 'form-select'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['company'].required = False
        self.fields['company'].empty_label = '(Any company)'
        self.fields['basic_salary'] = forms.DecimalField(
            max_digits=12,
            decimal_places=2,
            required=False,
            widget=forms.NumberInput(
                attrs={'class': 'form-control', 'step': '0.01', 'placeholder': 'Optional'}
            ),
            help_text='Optional. Totals below use allowances only; add basic here if you want it included in the package preview.',
        )
        if self.instance and self.instance.pk:
            self.fields['basic_salary'].initial = self.instance.basic_salary
        al = normalize_template_allowance_lines_json(
            (self.instance.allowance_lines or []) if self.instance and self.instance.pk else []
        )
        self.fields['allowance_lines'].initial = json.dumps(al)

    def clean_basic_salary(self):
        v = self.cleaned_data.get('basic_salary')
        if v is None:
            return Decimal('0.00')
        return v.quantize(Decimal('0.01'))

    def clean(self):
        cleaned = super().clean()
        name = (cleaned.get('name') or '').strip()
        company = cleaned.get('company')
        if not name:
            return cleaned
        qs = PayrollTemplate.objects.filter(is_active=True, name=name, company=company)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(
                {'name': 'A template with this name already exists for this company.'}
            )
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class PayrollManualDeductionForm(forms.Form):
    employee = forms.ModelChoiceField(
        queryset=Employee.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select payroll-deduction-employee-select'}),
        label='Employee',
    )
    month = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'month', 'class': 'form-control'}),
        label='Payroll month',
        input_formats=['%Y-%m'],
    )
    code = forms.ChoiceField(
        choices=[],
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='Deduction type',
    )
    description = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Optional description'}),
        label='Description',
    )
    amount = forms.DecimalField(
        min_value=Decimal('0.01'),
        decimal_places=2,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        label='Amount (AED)',
    )

    def __init__(self, *args, **kwargs):
        from apps.hr.payroll_deductions import MANUAL_DEDUCTION_CHOICES

        super().__init__(*args, **kwargs)
        active_employees = Employee.objects.filter(is_active=True)
        if self.is_bound:
            self.fields['employee'].queryset = active_employees.order_by('first_name', 'last_name')
        else:
            self.fields['employee'].queryset = Employee.objects.none()
        self.fields['code'].choices = MANUAL_DEDUCTION_CHOICES

    def clean_month(self):
        from datetime import datetime

        month_value = self.cleaned_data.get('month')
        if not month_value:
            return month_value
        if isinstance(month_value, str) and len(month_value) == 7 and month_value.count('-') == 1:
            year, month = month_value.split('-')
            return datetime(int(year), int(month), 1).date()
        if hasattr(month_value, 'day') and month_value.day != 1:
            return datetime(month_value.year, month_value.month, 1).date()
        return month_value


class PayrollCommissionForm(forms.Form):
    employee = forms.ModelChoiceField(
        queryset=Employee.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select payroll-commission-employee-select'}),
        label='Employee',
    )
    month = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'month', 'class': 'form-control'}),
        label='Payroll month',
        input_formats=['%Y-%m'],
    )
    description = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Optional description'}),
        label='Description',
    )
    amount = forms.DecimalField(
        min_value=Decimal('0.01'),
        decimal_places=2,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        label='Commission (AED)',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        active_employees = Employee.objects.filter(is_active=True)
        if self.is_bound:
            self.fields['employee'].queryset = active_employees.order_by('first_name', 'last_name')
        else:
            self.fields['employee'].queryset = Employee.objects.none()

    def clean_month(self):
        from datetime import datetime

        month_value = self.cleaned_data.get('month')
        if not month_value:
            return month_value
        if isinstance(month_value, str) and len(month_value) == 7 and month_value.count('-') == 1:
            year, month = month_value.split('-')
            return datetime(int(year), int(month), 1).date()
        if hasattr(month_value, 'day') and month_value.day != 1:
            return datetime(month_value.year, month_value.month, 1).date()
        return month_value


class EmployeeHoldingForm(forms.ModelForm):
    class Meta:
        model = EmployeeHolding
        fields = [
            'category',
            'inventory_item',
            'item_name',
            'asset_tag',
            'serial_number',
            'quantity',
            'allocated_date',
            'notes',
        ]
        widgets = {
            'category': forms.Select(attrs={'class': 'form-select'}),
            'inventory_item': forms.Select(attrs={'class': 'form-select holding-inventory-item'}),
            'item_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Cordless drill, laptop bag'}),
            'asset_tag': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Company asset tag'}),
            'serial_number': forms.TextInput(attrs={'class': 'form-control'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0.01'}),
            'allocated_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.inventory.models import Item

        self.fields['inventory_item'].queryset = (
            Item.usable().order_by('item_code', 'name')
        )
        self.fields['inventory_item'].required = False
        self.fields['inventory_item'].empty_label = '— Custom / non-stock item —'
        self.fields['inventory_item'].label_from_instance = lambda obj: f'{obj.item_code} — {obj.name}'
        self.fields['item_name'].required = False
        _df = ['%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y']
        self.fields['allocated_date'].input_formats = _df

    def clean(self):
        cleaned = super().clean()
        inv = cleaned.get('inventory_item')
        name = (cleaned.get('item_name') or '').strip()
        if not inv and not name:
            raise ValidationError('Enter an item name or choose an inventory item.')
        if inv and not name:
            cleaned['item_name'] = inv.name
        return cleaned


class EmployeeAdvanceForm(forms.ModelForm):
    class Meta:
        model = EmployeeAdvance
        fields = [
            'employee',
            'advance_type',
            'amount',
            'reason',
            'approved_by',
            'date_issued',
            'repayment_months',
            'funding_account',
            'notes',
        ]
        widgets = {
            'funding_account': forms.Select(attrs={'class': 'form-select'}),
            'employee': forms.Select(attrs={'class': 'form-select'}),
            'advance_type': forms.Select(attrs={'class': 'form-select'}),
            'amount': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'reason': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
            'approved_by': forms.Select(attrs={'class': 'form-select'}),
            'date_issued': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'repayment_months': forms.NumberInput(attrs={'class': 'form-control', 'min': 1}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        from django.contrib.auth.models import User

        super().__init__(*args, **kwargs)
        from apps.hr.models import Employee

        active_employees = Employee.objects.filter(is_active=True)
        if self.is_bound:
            self.fields['employee'].queryset = active_employees.order_by('first_name', 'last_name')
        elif self.instance.pk and self.instance.employee_id:
            self.fields['employee'].queryset = active_employees.filter(pk=self.instance.employee_id)
        else:
            self.fields['employee'].queryset = Employee.objects.none()
        self.fields['employee'].widget.attrs['class'] = 'form-select payroll-advance-employee-select'
        self.fields['approved_by'].queryset = User.objects.filter(is_active=True).order_by('username')
        self.fields['approved_by'].required = False
        self.fields['approved_by'].empty_label = '— None —'
        _df = ['%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y']
        self.fields['date_issued'].input_formats = _df
        from apps.finance.models import BankAccount

        self.fields['funding_account'].queryset = BankAccount.objects.filter(is_active=True).order_by('kind', 'name')
        self.fields['funding_account'].label = 'Paid from (bank / cash)'
        self.fields['funding_account'].required = not self.instance.is_opening_balance
        self.fields['funding_account'].label_from_instance = _bank_account_label


def _bank_account_label(ba):
    return f"{ba.name} ({'Cash' if ba.kind == 'cash' else 'Bank'})"


class AdvanceDirectRepaymentForm(forms.Form):
    """Employee returns (part of) an advance in cash / bank, outside payroll."""

    METHOD_CHOICES = [('bank', 'Bank'), ('cash', 'Cash')]

    amount = forms.DecimalField(
        max_digits=15, decimal_places=2, min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0.01'}),
    )
    date = forms.DateField(
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
        input_formats=['%Y-%m-%d', '%d/%m/%Y'],
    )
    method = forms.ChoiceField(choices=METHOD_CHOICES, widget=forms.Select(attrs={'class': 'form-select'}))
    payment_account = forms.ModelChoiceField(
        queryset=None, label='Received into', empty_label='— Select bank / cash account —',
        widget=forms.Select(attrs={'class': 'form-select'}),
        error_messages={
            'required': 'Select the bank / cash account the repayment was received into.',
            'invalid_choice': 'Choose an active bank / cash account.',
        },
    )
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2}))

    def __init__(self, *args, advance=None, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.hr.advance_accounting import default_repayment_accounts, repayment_accounts

        self.advance = advance
        accounts = repayment_accounts()
        self.fields['payment_account'].queryset = accounts
        # Used by the page to list the method's accounts and pick its default.
        self.account_options = {
            'kinds': {str(a.pk): a.kind for a in accounts},
            'defaults': default_repayment_accounts(),
        }
        self.initial.setdefault(
            'payment_account', self.account_options['defaults'].get(self.initial.get('method')),
        )
        self.fields['payment_account'].label_from_instance = _bank_account_label
        if advance is not None:
            self.fields['amount'].widget.attrs['max'] = str(advance.amount_remaining)

    def clean(self):
        cleaned = super().clean()
        acct, method, amount = cleaned.get('payment_account'), cleaned.get('method'), cleaned.get('amount')
        if acct and method and acct.kind != method:
            self.add_error('payment_account', f'Choose a {method} account for a {method} repayment.')
        if self.advance is not None and amount is not None and amount > self.advance.amount_remaining:
            self.add_error(
                'amount', f'Cannot exceed the remaining balance ({self.advance.amount_remaining:,.2f}).'
            )
        return cleaned


class AdvanceRepaymentReversalForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2}))


class AttendanceSettingsForm(forms.ModelForm):
    class Meta:
        model = AttendanceSettings
        fields = [
            'shift_start',
            'shift_end',
            'working_hours_per_day',
            'late_threshold_minutes',
            'half_day_hours',
            'overtime_threshold_hours',
            'late_deduction_amount',
            'overtime_rate_normal',
            'overtime_rate_night',
            'overtime_rate_holiday',
            'overtime_rate_multiplier',
            'auto_mark_absent',
            'working_days_in_month',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name == 'auto_mark_absent':
                field.widget.attrs['class'] = 'form-check-input'
            elif name in ('shift_start', 'shift_end'):
                field.widget.attrs['class'] = 'form-control'
                field.widget.attrs.setdefault('type', 'time')
            else:
                field.widget.attrs.setdefault('class', 'form-control')


class HolidayForm(forms.ModelForm):
    class Meta:
        model = Holiday
        fields = ['name', 'date', 'location', 'is_recurring']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name == 'location':
                field.widget.attrs['class'] = 'form-select'
            elif name == 'is_recurring':
                field.widget.attrs['class'] = 'form-check-input'
            elif name != 'date':
                field.widget.attrs.setdefault('class', 'form-control')


class AttendanceRecordForm(forms.ModelForm):
    class Meta:
        model = AttendanceRecord
        fields = [
            'is_active',
            'employee',
            'date',
            'check_in',
            'check_out',
            'status',
            'notes',
            'project',
            'overtime_type',
            'source',
        ]
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'check_in': forms.TimeInput(attrs={'type': 'time', 'class': 'form-control'}),
            'check_out': forms.TimeInput(attrs={'type': 'time', 'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True

        self.fields['employee'].queryset = Employee.objects.filter(is_active=True).order_by('first_name', 'last_name')
        self.fields['employee'].widget.attrs['data-placeholder'] = 'Search by employee code or name…'
        self.fields['project'].queryset = Project.objects.filter(is_active=True).order_by('project_code', 'name')
        self.fields['project'].required = False
        self.fields['project'].label = 'Project (labour / site)'
        self.fields['project'].empty_label = '---------'
        self.fields['project'].widget.attrs['data-placeholder'] = 'Search by project code or name…'
        for name, field in self.fields.items():
            if name in ('is_active',):
                continue
            if name not in self.Meta.widgets:
                field.widget.attrs.setdefault(
                    'class',
                    'form-select' if name in ('employee', 'status', 'source', 'overtime_type', 'project') else 'form-control',
                )
        if self.instance.pk:
            self.fields['source'].disabled = True
            self.fields['source'].help_text = 'Set when the record was created (manual entry, punch, import, etc.).'

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        if self.instance.pk and self.fields['source'].disabled:
            cleaned['source'] = self.instance.source

        employee = cleaned.get('employee')
        ad = cleaned.get('date')
        if (cleaned.get('status') or '').lower() == 'absent':
            cleaned['check_in'] = None
            cleaned['check_out'] = None
        check_in = cleaned.get('check_in')
        check_out = cleaned.get('check_out')
        if employee and ad:
            bulk = AttendanceRecord.objects.filter(
                employee=employee,
                date=ad,
                is_active=True,
                source='bulk_present',
            ).first()
            if bulk and not (self.instance.pk and self.instance.pk == bulk.pk):
                raise forms.ValidationError(bulk_present_block_message())
            if check_in:
                exclude_pk = self.instance.pk if self.instance and self.instance.pk else None
                overlap = attendance_overlap_message(
                    employee,
                    ad,
                    check_in,
                    check_out,
                    exclude_pk=exclude_pk,
                )
                if overlap:
                    raise forms.ValidationError(overlap)
        return cleaned


AttendanceMarkForm = AttendanceRecordForm


class UAEComplianceForm(forms.ModelForm):
    class Meta:
        model = UAECompliance
        fields = [
            'emirates_id_expiry',
            'visa_type',
            'passport_number',
            'passport_expiry',
            'labour_card_number',
            'labour_card_expiry',
            'medical_insurance_provider',
            'medical_insurance_policy_number',
            'medical_insurance_expiry',
            'unified_number',
            'unified_number_expiry',
            'bank_iban',
            'bank_routing_code',
            'iloe_insurance_provider',
            'iloe_insurance_policy_number',
            'iloe_insurance_expiry',
            'iloe_applicable',
            'gratuity_applicable',
        ]
        widgets = {
            'emirates_id_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'passport_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'labour_card_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'medical_insurance_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'unified_number_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'iloe_insurance_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'visa_type': forms.Select(attrs={'class': 'form-select'}),
            'iloe_applicable': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'gratuity_applicable': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _date_formats = ['%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y']
        for name, field in self.fields.items():
            if name in self.Meta.widgets:
                if isinstance(field.widget, forms.DateInput):
                    field.input_formats = _date_formats
                continue
            field.widget.attrs.setdefault('class', 'form-control')


class KSAComplianceForm(forms.ModelForm):
    class Meta:
        model = KSACompliance
        fields = [
            'iqama_number',
            'iqama_expiry',
            'iqama_profession',
            'work_permit_number',
            'work_permit_expiry',
            'work_permit_classification',
            'passport_number',
            'passport_expiry',
            'medical_insurance_provider',
            'medical_insurance_policy_number',
            'medical_insurance_expiry',
            'muqeem_number',
            'muqeem_expiry',
            'absher_id',
            'nationality',
            'gosi_number',
            'gosi_applicable',
            'nitaqat_category',
            'qiwa_contract_registered',
            'mudad_wps_enrolled',
        ]
        help_texts = {
            'nationality': 'Saudi vs non-Saudi drives GOSI rates on payroll (10%+12% vs 0%+2%).',
            'gosi_number': 'GOSI registration number for reporting.',
            'gosi_applicable': (
                'Uncheck only if this employee is excluded from GOSI. '
                'Saudi: 10% employee + 12% employer deducted on payroll processing. '
                'Non-Saudi: 0% employee + 2% employer (hazard) deducted.'
            ),
            'iqama_number': '9-digit Iqama / national ID for KSA.',
        }
        widgets = {
            'iqama_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'work_permit_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'passport_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'medical_insurance_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'muqeem_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
            ),
            'nationality': forms.Select(attrs={'class': 'form-select'}),
            'work_permit_classification': forms.Select(attrs={'class': 'form-select'}),
            'nitaqat_category': forms.Select(attrs={'class': 'form-select'}),
            'gosi_applicable': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'qiwa_contract_registered': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'mudad_wps_enrolled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _date_formats = ['%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y']
        for name, field in self.fields.items():
            if name in self.Meta.widgets:
                if isinstance(field.widget, forms.DateInput):
                    field.input_formats = _date_formats
                continue
            field.widget.attrs.setdefault('class', 'form-control')


class EmployeeHRProfileForm(forms.ModelForm):
    class Meta:
        model = EmployeeHRProfile
        fields = ['employment_entity', 'gosi_employee_category', 'nationality_display']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select')

