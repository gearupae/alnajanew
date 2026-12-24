from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as CoreValidationError
from django.db.models import Q, Sum, F, IntegerField
from django.db import models
from datetime import datetime, date
from .models import Department, Designation, Employee, LeaveType, LeaveRequest, Payroll
from .models_extended import EmployeeBankDetail, PayrollTemplate
from .salary_payroll_utils import template_allowances_total
from apps.settings_app.models import Role, Company


class MonthInput(forms.DateInput):
    """Custom widget for month input that converts YYYY-MM to first day of month."""
    input_type = 'month'
    
    def value_from_datadict(self, data, files, name):
        value = data.get(name)
        if value:
            # Convert YYYY-MM format to YYYY-MM-01 (first day of month)
            try:
                # Parse the month value (YYYY-MM)
                if isinstance(value, str) and len(value) == 7 and value.count('-') == 1:
                    year, month = value.split('-')
                    # Validate year and month
                    year_int = int(year)
                    month_int = int(month)
                    if 1 <= month_int <= 12:
                        # Return first day of the month in YYYY-MM-DD format
                        return f"{year}-{month:0>2}-01"
            except (ValueError, AttributeError, TypeError):
                pass
        return value
    
    def format_value(self, value):
        """Format date value to YYYY-MM for month input."""
        if value:
            if isinstance(value, str):
                # If already in YYYY-MM-DD format, extract YYYY-MM
                if len(value) >= 7:
                    return value[:7]
            elif hasattr(value, 'strftime'):
                # If it's a date object, format as YYYY-MM
                return value.strftime('%Y-%m')
        return value


def _resolve_hidden_is_active(form):
    if 'is_active' in form.data:
        return True
    if form.instance.pk:
        return form.instance.is_active
    return True


class DepartmentForm(forms.ModelForm):
    class Meta:
        model = Department
        fields = ['is_active', 'name', 'code', 'manager']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True

        User = get_user_model()
        self.fields['manager'].queryset = User.objects.filter(is_active=True).order_by(
            'first_name', 'last_name', 'username'
        )
        self.fields['manager'].required = False
        self.fields['manager'].empty_label = '— None —'

        for name, field in self.fields.items():
            if name == 'is_active':
                continue
            field.widget.attrs['class'] = 'form-select' if name == 'manager' else 'form-control'

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class DesignationForm(forms.ModelForm):
    class Meta:
        model = Designation
        fields = ['name', 'department']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['department'].queryset = Department.objects.filter(is_active=True).order_by('name')
        self.fields['department'].empty_label = '-- Select Department --'
        for name, field in self.fields.items():
            field.widget.attrs['class'] = 'form-select' if name == 'department' else 'form-control'

class EmployeeForm(forms.ModelForm):
    class Meta:
        model = Employee
        fields = [
            'is_active',
            'employee_code',
            'user',
            'first_name',
            'last_name',
            'email',
            'phone',
            'gender',
            'department',
            'designation',
            'date_of_birth',
            'date_of_joining',
            'probation_period_days',
            'status',
            'basic_salary',
            'salary_template',
            'company',
            'location',
            'contract_type',
            'termination_type',
            'is_uae_national',
            'emirates_id',
            'visa_number',
            'visa_expiry',
            'signature',
        ]
        labels = {
            'user': 'User',
            'is_uae_national': 'Is UAE national',
            'probation_period_days': 'Probation period days',
        }
        widgets = {
            # Match contracts/finance: explicit form-control + ISO format for HTML5 date inputs
            'date_of_birth': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'},
                format='%Y-%m-%d',
            ),
            'date_of_joining': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'},
                format='%Y-%m-%d',
            ),
            'visa_expiry': forms.DateInput(
                attrs={'type': 'date', 'class': 'form-control'},
                format='%Y-%m-%d',
            ),
        }
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True
        
        # Filter to only show active departments
        department_queryset = Department.objects.filter(is_active=True)
        
        # If editing, include the current department even if inactive
        if self.instance and self.instance.pk:
            if self.instance.department_id:
                department_queryset = Department.objects.filter(
                    Q(is_active=True) | Q(pk=self.instance.department_id)
                )
        
        self.fields['department'].queryset = department_queryset.order_by('name')
        self.fields['department'].empty_label = '-- Select Department --'

        self.fields['salary_template'].queryset = PayrollTemplate.objects.filter(is_active=True).order_by('name')
        self.fields['salary_template'].required = False
        self.fields['salary_template'].empty_label = '— None —'
        self.fields['salary_template'].widget.attrs['class'] = 'form-select'
        self.fields['salary_template'].help_text = (
            'Optional. Allowances will be pulled from the selected template when generating payroll.'
        )

        User = get_user_model()
        user_qs = User.objects.filter(is_active=True).order_by('username', 'email')
        if self.instance and self.instance.pk and self.instance.user_id:
            user_qs = User.objects.filter(Q(is_active=True) | Q(pk=self.instance.user_id)).order_by(
                'username', 'email'
            )
        self.fields['user'].queryset = user_qs
        self.fields['user'].required = False
        self.fields['user'].empty_label = '— None —'
        self.fields['user'].widget.attrs['class'] = 'form-select'
        self.fields['user'].help_text = (
            'Link this person’s ERP login for clock in/out, self-service, and payslips.'
        )

        role_qs = Role.objects.filter(is_active=True).order_by('name')
        if not self.instance.pk or not self.instance.user_id:
            self.fields.pop('user', None)
            self.fields['portal_role'] = forms.ModelChoiceField(
                label='ERP access role (optional override)',
                queryset=role_qs,
                required=False,
                empty_label='— Auto from designation —',
                widget=forms.Select(attrs={'class': 'form-select'}),
                help_text='Leave blank to assign the ERP role from designation automatically.',
            )

        def _tpl_label(obj):
            tot = template_allowances_total(obj)
            return f'{obj.name} (AED {tot:,.2f} allowances)'

        self.fields['salary_template'].label_from_instance = _tpl_label
        
        # Sync Roles from settings_app to Designations
        from .designation_utils import ensure_role_designations, designations_queryset

        ensure_role_designations()

        dept_id = None
        if self.data.get('department'):
            dept_id = self.data.get('department') or None
        elif self.instance and self.instance.department_id:
            dept_id = self.instance.department_id

        include_desig = self.instance.designation_id if self.instance and self.instance.pk else None
        designation_queryset = designations_queryset(dept_id, include_desig)
        self.fields['designation'].queryset = designation_queryset
        self.fields['designation'].empty_label = '-- Select Designation --'
        self.fields['designation'].label_from_instance = lambda obj: obj.name
        self.fields['designation'].help_text = (
            'Job title for HR/org chart. The matching ERP access role is assigned automatically when a login exists.'
        )

        company_qs = Company.objects.filter(is_active=True).filter(
            Q(country='uae') | Q(country='')
        )
        if self.instance and self.instance.pk and self.instance.company_id:
            company_qs = Company.objects.filter(
                Q(is_active=True) | Q(pk=self.instance.company_id)
            ).filter(Q(country='uae') | Q(country='') | Q(pk=self.instance.company_id))
        self.fields['company'].queryset = company_qs.order_by('name')
        self.fields['company'].empty_label = '-- Select Company --'

        self.fields['employee_code'].required = False

        for name, field in self.fields.items():
            if name in [
                'department',
                'designation',
                'status',
                'gender',
                'company',
                'location',
                'user',
                'portal_role',
                'contract_type',
                'termination_type',
            ]:
                field.widget.attrs['class'] = 'form-select'
            elif name in ('is_uae_national', 'is_active'):
                field.widget.attrs['class'] = 'form-check-input'
            elif name in ('date_of_birth', 'date_of_joining', 'visa_expiry'):
                field.input_formats = ['%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y']
            else:
                field.widget.attrs['class'] = 'form-control'

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        dept = cleaned.get('department')
        desig = cleaned.get('designation')
        if dept and desig and desig.department_id != dept.pk:
            self.add_error(
                'designation',
                'Select a designation that belongs to the chosen department.',
            )
        return cleaned

    def clean_employee_code(self):
        raw = (self.cleaned_data.get('employee_code') or '').strip()
        if not raw:
            if self.instance.pk:
                return self.instance.employee_code
            return ''
        qs = Employee.objects.filter(employee_code__iexact=raw)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('This employee code is already in use.')
        return raw

    def clean_user(self):
        u = self.cleaned_data.get('user')
        if u is None:
            return u
        qs = Employee.objects.filter(user=u, is_active=True)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('This login is already linked to another employee.')
        return u

    def clean_emirates_id(self):
        value = (self.cleaned_data.get('emirates_id') or '').strip()
        if not value:
            return value
        from apps.hr.models_extended import validate_emirates_id_format

        validate_emirates_id_format(value)
        return value

    def save(self, commit=True):
        instance = super().save(commit=False)
        if not instance.location:
            instance.location = 'uae'
        if instance.status == 'terminated':
            instance.is_active = False
        if commit:
            instance.save()
        return instance


class EmployeeBankDetailForm(forms.ModelForm):
    """Optional bank details; persisted only when at least one field is filled."""

    class Meta:
        model = EmployeeBankDetail
        fields = ['bank_name', 'account_number', 'iban', 'routing_bank_code']
        labels = {
            'bank_name': 'Bank name',
            'account_number': 'Account number',
            'iban': 'IBAN',
            'routing_bank_code': 'Routing / agent ID',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for _name, field in self.fields.items():
            field.required = False
            field.widget.attrs.setdefault('class', 'form-control')
        self.fields['routing_bank_code'].help_text = EmployeeBankDetail._meta.get_field(
            'routing_bank_code'
        ).help_text

    def save_for_employee(self, employee):
        if not self.is_valid():
            raise ValueError('save_for_employee requires a valid form')
        cleaned = self.cleaned_data
        has_any = any((cleaned.get(f) or '').strip() for f in self.Meta.fields)
        existing = getattr(employee, 'bank_detail', None)
        if not has_any:
            if existing:
                existing.delete()
            return None
        obj = super().save(commit=False)
        obj.employee = employee
        obj.save()
        return obj


class LeaveTypeForm(forms.ModelForm):
    class Meta:
        model = LeaveType
        fields = [
            'name',
            'code',
            'location',
            'days_allowed',
            'pay_type',
            'gender_restricted',
            'religion_restricted',
            'requires_medical_certificate',
            'probation_allowed',
            'min_service_days',
            'once_in_service',
            'carry_forward_allowed',
            'carry_forward_cap',
            'is_probation_only',
            'is_gender_specific',
            'gender_required',
            'is_paid',
            'description',
            'is_active',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        select_fields = ('location', 'pay_type', 'gender_restricted', 'gender_required')
        for name, field in self.fields.items():
            if name in select_fields:
                field.widget.attrs['class'] = 'form-select'
            elif isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'form-check-input'
            elif isinstance(field.widget, forms.Textarea):
                field.widget.attrs.setdefault('class', 'form-control')
                field.widget.attrs.setdefault('rows', 3)
            else:
                field.widget.attrs.setdefault('class', 'form-control')

    def clean(self):
        cleaned = super().clean()
        if self.is_bound:
            cleaned['is_active'] = _resolve_hidden_is_active(self)
        return cleaned


class LeaveRequestForm(forms.ModelForm):
    overflow_action = forms.ChoiceField(
        required=False,
        choices=[
            ('', ''),
            ('reduce', 'Reduce my leave to fit my balance (adjust end date)'),
            ('split', 'Split: paid balance days + remainder as Unpaid Leave'),
        ],
        widget=forms.HiddenInput(),
    )

    class Meta:
        model = LeaveRequest
        fields = [
            'is_active', 'employee', 'leave_type', 'covering_employee',
            'start_date', 'end_date', 'is_half_day', 'start_time', 'end_time',
            'reason', 'medical_certificate',
        ]
        widgets = {
            'start_date': forms.DateInput(attrs={'type': 'date'}),
            'end_date': forms.DateInput(attrs={'type': 'date'}),
            'start_time': forms.TimeInput(attrs={'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'type': 'time'}),
            'reason': forms.Textarea(attrs={'rows': 2}),
            'medical_certificate': forms.ClearableFileInput(attrs={'class': 'form-control'}),
        }
        labels = {
            'covering_employee': 'Covering employee',
            'medical_certificate': 'Medical certificate',
            'is_half_day': 'Is half day',
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        self.is_admin = kwargs.pop('is_admin', False)
        super().__init__(*args, **kwargs)

        from apps.hr.leave_context_service import leave_types_queryset_for_employee

        employee = None
        if self.instance and self.instance.pk and self.instance.employee_id:
            employee = self.instance.employee
        elif self.user and not self.is_admin:
            try:
                employee = Employee.objects.get(user=self.user, is_active=True)
            except Employee.DoesNotExist:
                pass
        elif self.is_admin and self.data.get('employee'):
            employee = Employee.objects.filter(pk=self.data.get('employee'), is_active=True).first()

        self.fields['leave_type'].queryset = leave_types_queryset_for_employee(employee)
        self.fields['leave_type'].empty_label = (
            '-- Select employee first --' if self.is_admin and not employee else '-- Select Leave Type --'
        )

        active_employees = Employee.objects.filter(is_active=True)
        if self.is_bound:
            self.fields['employee'].queryset = active_employees.order_by('first_name', 'last_name')
        elif self.instance.pk and self.instance.employee_id:
            self.fields['employee'].queryset = active_employees.filter(pk=self.instance.employee_id)
        else:
            self.fields['employee'].queryset = Employee.objects.none()
        self.fields['employee'].empty_label = '-- Select Employee --'
        self.fields['employee'].widget.attrs['class'] = 'form-select leave-employee-select'

        if self.is_bound:
            self.fields['covering_employee'].queryset = active_employees.order_by('first_name', 'last_name')
        elif self.instance.pk and self.instance.covering_employee_id:
            self.fields['covering_employee'].queryset = active_employees.filter(
                pk=self.instance.covering_employee_id
            )
        else:
            self.fields['covering_employee'].queryset = Employee.objects.none()
        self.fields['covering_employee'].required = False
        self.fields['covering_employee'].empty_label = '— None —'
        self.fields['covering_employee'].widget.attrs['class'] = 'form-select leave-covering-employee-select'

        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True
        self.fields['is_half_day'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})

        if self.user and not self.is_admin:
            try:
                employee = Employee.objects.get(user=self.user, is_active=True)
                self.fields['employee'].initial = employee.pk
                self.fields['employee'].widget = forms.HiddenInput()
            except Employee.DoesNotExist:
                pass

        for name, field in self.fields.items():
            if name in ['employee', 'leave_type', 'covering_employee']:
                field.widget.attrs.setdefault('class', 'form-select')
            elif name in ('is_active', 'is_half_day'):
                field.widget.attrs.setdefault('class', 'form-check-input')
            elif name == 'medical_certificate':
                field.widget.attrs.setdefault('class', 'form-control')
            elif name != 'overflow_action':
                field.widget.attrs.setdefault('class', 'form-control')

    def clean(self):
        from apps.hr.leave_context_service import (
            adjusted_end_date_if_reduce,
            is_effectively_unpaid,
            validate_leave_request_dates_and_balance,
        )

        cleaned_data = super().clean()
        if self.is_bound:
            cleaned_data['is_active'] = _resolve_hidden_is_active(self)
            cleaned_data['is_half_day'] = 'is_half_day' in self.data
        start_date = cleaned_data.get('start_date')
        end_date = cleaned_data.get('end_date')
        leave_type = cleaned_data.get('leave_type')
        employee = cleaned_data.get('employee')

        raw_overflow = (self.data.get('overflow_action') or '').strip().lower()
        if raw_overflow in ('reduce', 'split'):
            cleaned_data['overflow_action'] = raw_overflow
        else:
            cleaned_data['overflow_action'] = ''

        if not (start_date and end_date and leave_type and employee):
            return cleaned_data

        overflow_action = cleaned_data.get('overflow_action') or ''
        allow_past_start = bool(self.instance.pk)

        eff_end = end_date
        eff_overflow = overflow_action
        if overflow_action == 'reduce' and not is_effectively_unpaid(leave_type):
            eff_end = adjusted_end_date_if_reduce(employee, leave_type, start_date, end_date)
            cleaned_data['end_date'] = eff_end
            eff_overflow = ''

        api_overflow = overflow_action if overflow_action == 'split' else ''

        try:
            validate_leave_request_dates_and_balance(
                employee=employee,
                leave_type=leave_type,
                start_date=start_date,
                end_date=cleaned_data['end_date'],
                overflow_action=api_overflow,
                exclude_leave_pk=self.instance.pk if self.instance.pk else None,
                allow_past_start=allow_past_start,
            )
        except CoreValidationError as exc:
            if getattr(exc, 'message_dict', None):
                raise forms.ValidationError(exc.message_dict)
            raise forms.ValidationError(list(exc.messages))

        reliever = cleaned_data.get('covering_employee')
        if employee and reliever and reliever.pk == employee.pk:
            raise forms.ValidationError({'covering_employee': 'Reliever cannot be the same employee as the applicant.'})

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.medical_certificate:
            instance.medical_certificate_uploaded = True
        if commit:
            instance.save()
        return instance


class PublicLeaveApplicationForm(forms.Form):
    employee_code = forms.CharField(max_length=80)
    leave_type = forms.ModelChoiceField(queryset=LeaveType.objects.none())
    start_date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    end_date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    reason = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}))
    overflow_action = forms.ChoiceField(
        required=False,
        choices=[
            ('', ''),
            ('reduce', 'reduce'),
            ('split', 'split'),
        ],
        widget=forms.HiddenInput(),
    )
    medical_certificate = forms.FileField(required=False, label='Attachment (e.g. medical certificate)')
    reliever = forms.ModelChoiceField(
        queryset=Employee.objects.none(),
        required=False,
        label='Reliever',
        empty_label='— Reliever (optional) —',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['employee_code'].widget.attrs.update({
            'class': 'form-control',
            'autocomplete': 'off',
            'placeholder': 'Search by code or name…',
            'aria-autocomplete': 'list',
            'aria-controls': 'leave-emp-suggest-menu',
            'aria-expanded': 'false',
        })
        self.fields['medical_certificate'].widget.attrs.setdefault('class', 'form-control')
        self.fields['leave_type'].empty_label = '— Select leave type —'
        self.fields['leave_type'].queryset = LeaveType.objects.none()
        self.fields['leave_type'].widget.attrs.setdefault('class', 'form-select')
        self.fields['reliever'].queryset = Employee.objects.filter(is_active=True).order_by('first_name', 'last_name')
        self.fields['reliever'].widget.attrs.setdefault('class', 'form-select')

    def clean(self):
        from apps.hr.leave_context_service import (
            adjusted_end_date_if_reduce,
            is_effectively_unpaid,
            validate_leave_request_dates_and_balance,
        )

        cleaned_data = super().clean()
        from apps.hr.public_attendance_resolve import resolve_employee_for_public_attendance

        raw = (cleaned_data.get('employee_code') or '').strip()
        if ' — ' in raw:
            raw = raw.split(' — ', 1)[0].strip()
        if not raw:
            raise forms.ValidationError({'employee_code': 'Employee code is required.'})
        emp, err = resolve_employee_for_public_attendance(raw)
        if not emp:
            raise forms.ValidationError({'employee_code': err or 'Employee not found.'})
        cleaned_data['employee_code'] = emp.employee_code

        cleaned_data['employee'] = emp
        reliever = cleaned_data.get('reliever')
        if reliever and reliever.pk == emp.pk:
            raise forms.ValidationError({'reliever': 'Reliever cannot be the same person as the applicant.'})

        leave_type = cleaned_data.get('leave_type')
        start_date = cleaned_data.get('start_date')
        end_date = cleaned_data.get('end_date')

        raw_overflow = (self.data.get('overflow_action') or '').strip().lower()
        cleaned_data['overflow_action'] = raw_overflow if raw_overflow in ('reduce', 'split') else ''

        if not (leave_type and start_date and end_date):
            return cleaned_data

        overflow_action = cleaned_data['overflow_action']
        eff_end = end_date
        if overflow_action == 'reduce' and not is_effectively_unpaid(leave_type):
            eff_end = adjusted_end_date_if_reduce(emp, leave_type, start_date, end_date)
            cleaned_data['end_date'] = eff_end

        api_overflow = overflow_action if overflow_action == 'split' else ''

        try:
            validate_leave_request_dates_and_balance(
                employee=emp,
                leave_type=leave_type,
                start_date=start_date,
                end_date=cleaned_data['end_date'],
                overflow_action=api_overflow,
                exclude_leave_pk=None,
                allow_past_start=False,
            )
        except CoreValidationError as exc:
            if getattr(exc, 'message_dict', None):
                raise forms.ValidationError(exc.message_dict)
            raise forms.ValidationError(list(exc.messages))

        return cleaned_data


class PayrollForm(forms.ModelForm):
    class Meta:
        model = Payroll
        fields = ['is_active', 'employee', 'company', 'month', 'basic_salary', 'deductions']
        widgets = {
            'month': MonthInput(attrs={'type': 'month'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.settings_app.models import Company

        self.fields['is_active'].label = 'Is active'
        self.fields['is_active'].widget = forms.CheckboxInput(attrs={'class': 'form-check-input'})
        if not self.instance.pk:
            self.fields['is_active'].initial = True

        active_employees = Employee.objects.filter(is_active=True)
        if self.is_bound:
            self.fields['employee'].queryset = active_employees.order_by('first_name', 'last_name')
        elif self.instance.pk and self.instance.employee_id:
            self.fields['employee'].queryset = active_employees.filter(pk=self.instance.employee_id)
        else:
            self.fields['employee'].queryset = Employee.objects.none()
        self.fields['employee'].empty_label = '-- Select Employee --'
        self.fields['employee'].widget.attrs['class'] = 'form-select payroll-employee-select'
        self.fields['company'].queryset = Company.objects.filter(is_active=True).order_by('name')
        self.fields['company'].required = False
        self.fields['company'].empty_label = '(From employee)'

        for name, field in self.fields.items():
            if name == 'is_active':
                continue
            if name == 'company':
                field.widget.attrs['class'] = 'form-select'
            elif name == 'employee':
                pass
            else:
                field.widget.attrs['class'] = 'form-control'
    
    def clean_month(self):
        """Ensure month is converted to first day of month if needed."""
        month_value = self.cleaned_data.get('month')
        if not month_value:
            return month_value
        
        # If it's a string in YYYY-MM format (from widget), convert to date
        if isinstance(month_value, str):
            if len(month_value) == 7 and month_value.count('-') == 1:
                try:
                    year, month = month_value.split('-')
                    return datetime(int(year), int(month), 1).date()
                except (ValueError, AttributeError):
                    raise forms.ValidationError('Please enter a valid month.')
            # If it's already in YYYY-MM-DD format, parse it
            elif len(month_value) == 10:
                try:
                    date_obj = datetime.strptime(month_value, '%Y-%m-%d').date()
                    # Ensure it's the first day of the month
                    return datetime(date_obj.year, date_obj.month, 1).date()
                except (ValueError, AttributeError):
                    pass
        
        # If it's already a date object, ensure it's the first day of the month
        if hasattr(month_value, 'day'):
            if month_value.day != 1:
                return datetime(month_value.year, month_value.month, 1).date()
        
        return month_value
    
    def clean(self):
        cleaned_data = super().clean()
        if self.is_bound:
            cleaned_data['is_active'] = _resolve_hidden_is_active(self)
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        if commit:
            instance.save()
        return instance

