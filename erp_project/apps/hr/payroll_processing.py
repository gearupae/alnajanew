"""
Payroll computations: attendance deductions, leave deductions, UAE ILOE, KSA GOSI, gratuity (provision).
Updates Payroll allowances, deductions, gross_salary, and net_salary from computed lines.
"""
from __future__ import annotations

import logging
import re
from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from apps.hr.uae_gratuity import (
    TERMINATION_TERMINATED,
    calculate_monthly_gratuity_provision,
    calculate_uae_gratuity,
)
from django.db import transaction
from django.db.models import Sum

from apps.hr.leave_payroll_deductions import (
    half_pay_leave_deduction,
    tiered_sick_leave_deduction,
    unpaid_leave_working_days_in_month_strict,
)
from apps.hr.leave_utils import _daterange, is_company_weekend
from apps.hr.salary_payroll_utils import (
    amount_for_payroll_hours,
    display_hourly_rate,
    payroll_hourly_rate,
    payroll_hours_from_days,
    structural_allowances_total,
    total_salary_for_daily_rate,
    working_days_divisor_from_settings,
)
from apps.hr.models import LeaveRequest, Payroll
from apps.hr.models_extended import (
    AdvanceRepayment,
    AttendanceRecord,
    AttendanceSettings,
    AttendanceSummary,
    EmployeeAdvance,
    EmployeeHRProfile,
    GOSIRecord,
    GratuityRecord,
    KSACompliance,
    PayrollAllowanceLine,
    PayrollDeductionLine,
    PayrollEmployerContribution,
    PayrollSettings,
    UAECompliance,
)

logger = logging.getLogger(__name__)

ILOE_BASIC_THRESHOLD = Decimal('16000')


def compute_iloe_deduction(basic: Decimal) -> tuple[Decimal, str]:
    """
    UAE ILOE employee charge: fixed premium + 5% VAT (not % of basic).
    Category A: basic <= 16,000 → AED 5 + VAT = 5.25
    Category B: basic > 16,000 → AED 10 + VAT = 10.50
    """
    basic = (basic or Decimal('0')).quantize(Decimal('0.01'))
    if basic <= ILOE_BASIC_THRESHOLD:
        premium = Decimal('5.00')
        cat = 'A'
    else:
        premium = Decimal('10.00')
        cat = 'B'
    vat = (premium * Decimal('0.05')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    total = (premium + vat).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return total, cat


def get_payroll_settings() -> PayrollSettings:
    obj, _ = PayrollSettings.objects.get_or_create(pk=1)
    return obj


def _month_first(d: date) -> date:
    return date(d.year, d.month, 1)


def month_label(month_start: date) -> str:
    return month_start.strftime('%B %Y')


def month_has_attendance_records(month_start: date) -> bool:
    """True when any active attendance row exists in the calendar month."""
    month_start = _month_first(month_start)
    return AttendanceRecord.objects.filter(
        date__year=month_start.year,
        date__month=month_start.month,
        is_active=True,
    ).exists()


def employee_has_attendance_records(employee, month_start: date) -> bool:
    month_start = _month_first(month_start)
    return AttendanceRecord.objects.filter(
        employee=employee,
        date__year=month_start.year,
        date__month=month_start.month,
        is_active=True,
    ).exists()


def _approved_leave_dates(employee, month_start: date, month_end: date) -> set[date]:
    dates: set[date] = set()
    qs = LeaveRequest.objects.filter(
        employee=employee,
        status='approved',
        is_active=True,
        start_date__lte=month_end,
        end_date__gte=month_start,
    )
    for lr in qs:
        start = max(lr.start_date, month_start)
        end = min(lr.end_date, month_end)
        for d in _daterange(start, end):
            if not is_company_weekend(d):
                dates.add(d)
    return dates


def payroll_absent_days_from_attendance(employee, month_start: date) -> Decimal:
    """
    Absent days for payroll drafts: explicit Absent, half day as 0.5, and working days
    with no attendance mark. Sundays, public holidays, approved leave, and days before
    joining are not counted as absent.
    """
    from apps.hr.attendance_utils import holiday_on_date_for_employee

    month_start = _month_first(month_start)
    _, last = monthrange(month_start.year, month_start.month)
    month_end = date(month_start.year, month_start.month, last)
    join = getattr(employee, 'date_of_joining', None)
    leave_dates = _approved_leave_dates(employee, month_start, month_end)

    records_by_date: dict[date, list] = {}
    for rec in AttendanceRecord.objects.filter(
        employee=employee,
        date__gte=month_start,
        date__lte=month_end,
        is_active=True,
    ):
        records_by_date.setdefault(rec.date, []).append(rec)

    absent = Decimal('0')
    for d in _daterange(month_start, month_end):
        if join and d < join:
            continue
        if is_company_weekend(d):
            continue
        if holiday_on_date_for_employee(d, employee):
            continue
        if d in leave_dates:
            continue
        recs = records_by_date.get(d) or []
        if not recs:
            absent += Decimal('1')
            continue
        statuses = {(r.status or '').lower() for r in recs}
        if statuses & {'present', 'late'} or any(r.check_in for r in recs):
            if 'half_day' in statuses and not (statuses & {'present', 'late'}):
                absent += Decimal('0.5')
            continue
        if 'half_day' in statuses:
            absent += Decimal('0.5')
            continue
        if statuses <= {'weekend', 'holiday'}:
            continue
        absent += Decimal('1')
    return absent.quantize(Decimal('0.01'))


def payroll_late_count_from_attendance(employee, month_start: date) -> int:
    month_start = _month_first(month_start)
    return (
        AttendanceRecord.objects.filter(
            employee=employee,
            date__year=month_start.year,
            date__month=month_start.month,
            is_active=True,
            status='late',
        )
        .values('date')
        .distinct()
        .count()
    )


def attendance_payroll_block_message(payroll) -> str | None:
    """User-facing reason payroll cannot be processed, or None when attendance is ready."""
    month_start = _month_first(payroll.month)
    label = month_label(month_start)
    if not month_has_attendance_records(month_start):
        return f'No attendance recorded for {label}.'
    if not employee_has_attendance_records(payroll.employee, month_start):
        return f'No attendance recorded for {payroll.employee.full_name} for {label}.'
    summary = AttendanceSummary.objects.filter(employee=payroll.employee, month=month_start).first()
    if not summary or not summary.is_finalized:
        return (
            f'Attendance for {label} is not finalized. '
            f'Generate and finalize the monthly attendance summary before processing payroll.'
        )
    return None


def validate_attendance_finalized_for_payroll(payroll):
    """Block payroll processing until attendance for the month is recorded and finalized."""
    from django.core.exceptions import ValidationError

    message = attendance_payroll_block_message(payroll)
    if message:
        raise ValidationError(message)


def validation_error_text(exc) -> str:
    """Plain text from ValidationError (Django's str() wraps messages in a list)."""
    from django.core.exceptions import ValidationError

    if isinstance(exc, ValidationError):
        return ' '.join(str(m) for m in exc.messages)
    return str(exc)


def _years_of_service(join: date | None, as_of: date) -> Decimal:
    from apps.hr.uae_gratuity import years_of_service_decimal

    return years_of_service_decimal(join, as_of)


def calculate_gratuity_uae(basic_monthly: Decimal, years_of_service: Decimal) -> Decimal:
    """Legacy helper — full accrued gratuity from basic and years (no cap/resignation)."""
    daily = (basic_monthly / Decimal('30')).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    if years_of_service < 1:
        return Decimal('0').quantize(Decimal('0.01'))
    if years_of_service <= 5:
        prov = daily * Decimal('21') * years_of_service
    else:
        y = years_of_service
        prov = daily * Decimal('21') * Decimal('5') + daily * Decimal('30') * (y - Decimal('5'))
    cap = (basic_monthly * Decimal('24')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return min(prov.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP), cap)


@transaction.atomic
def apply_payroll_computations(payroll: Payroll) -> None:
    """
    Rebuild auto deduction lines + employer contributions + gratuity snapshot for draft payroll.
    Preserves manual_adjust from Payroll.deductions field as a separate line (HR-entered misc deductions).
    """
    if payroll.status != 'draft':
        return

    payroll.refresh_from_db()
    # HR-entered misc deductions (loans etc.) from draft form — added on top of auto-calculated lines.
    from apps.hr.payroll_deductions import total_manual_deductions_amount

    if payroll.deduction_lines.exists():
        manual_misc = total_manual_deductions_amount(payroll)
    else:
        manual_misc = (payroll.deductions or Decimal('0')).quantize(Decimal('0.01'))

    PayrollAllowanceLine.objects.filter(
        payroll=payroll,
        source=PayrollAllowanceLine.SOURCE_ATTENDANCE,
        code=PayrollAllowanceLine.CODE_OVERTIME,
    ).delete()

    PayrollDeductionLine.objects.filter(payroll=payroll).delete()
    PayrollEmployerContribution.objects.filter(payroll=payroll).delete()
    GOSIRecord.objects.filter(payroll=payroll).delete()
    GratuityRecord.objects.filter(payroll=payroll).delete()

    settings = get_payroll_settings()
    emp = payroll.employee

    profile = EmployeeHRProfile.objects.filter(employee=emp).first()
    entity = getattr(emp, 'location', None) or (profile.employment_entity if profile else 'uae')
    uc = UAECompliance.objects.filter(employee=emp).first()
    kc = KSACompliance.objects.filter(employee=emp).first()

    month_start = _month_first(payroll.month)
    from apps.hr.attendance_utils import recalculate_summary_for_employee_month

    summary = recalculate_summary_for_employee_month(
        emp, month_start.year, month_start.month, skip_if_finalized=True
    )
    att_set = AttendanceSettings.objects.get_or_create(pk=1)[0]

    basic = payroll.basic_salary
    total_pkg = total_salary_for_daily_rate(payroll)
    hourly = payroll_hourly_rate(total_pkg, settings)
    hourly_disp = display_hourly_rate(total_pkg, settings)

    has_attendance = employee_has_attendance_records(emp, month_start)
    if not has_attendance:
        absent_hours = payroll_hours_from_days(working_days_divisor_from_settings(settings))
        absent_amt = amount_for_payroll_hours(total_pkg, absent_hours, settings)
        if absent_amt > 0:
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_ABSENT,
                label=f'No attendance recorded ({absent_hours} hrs @ AED {hourly_disp}/hr)',
                amount=absent_amt,
            )
    else:
        absent_days = payroll_absent_days_from_attendance(emp, month_start)
        absent_hours = payroll_hours_from_days(absent_days)
        absent_amt = amount_for_payroll_hours(total_pkg, absent_hours, settings)
        if absent_days > 0:
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_ABSENT,
                label=f'Absent Deduction ({absent_hours} hrs @ AED {hourly_disp}/hr)',
                amount=absent_amt,
            )

    late_count = payroll_late_count_from_attendance(emp, month_start) if has_attendance else 0
    late_amt = (att_set.late_deduction_amount * Decimal(late_count)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if late_count > 0 and att_set.late_deduction_amount > 0:
        PayrollDeductionLine.objects.create(
            payroll=payroll,
            code=PayrollDeductionLine.CODE_LATE,
            label=f'Late ({late_count}x)',
            amount=late_amt,
        )

    if has_attendance and entity == 'uae':
        from apps.hr.overtime_payroll import compute_uae_overtime_allowance_for_month

        ot_amt, ot_desc, _ot_h = compute_uae_overtime_allowance_for_month(
            employee=emp,
            month_first=month_start,
            basic_salary=basic,
            att_set=att_set,
        )
        if ot_amt > 0 and ot_desc:
            PayrollAllowanceLine.objects.create(
                payroll=payroll,
                code=PayrollAllowanceLine.CODE_OVERTIME,
                description=ot_desc,
                amount=ot_amt,
                is_taxable=False,
                source=PayrollAllowanceLine.SOURCE_ATTENDANCE,
            )
    elif has_attendance:
        hourly_equiv = hourly.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        ot_hours = summary.total_overtime_hours if summary else Decimal('0')
        ot_amt = (
            (ot_hours or Decimal('0')) * hourly_equiv * (att_set.overtime_rate_multiplier or Decimal('1'))
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if ot_amt > 0:
            PayrollAllowanceLine.objects.create(
                payroll=payroll,
                code=PayrollAllowanceLine.CODE_OVERTIME,
                description='Overtime (attendance)',
                amount=ot_amt,
                is_taxable=False,
                source=PayrollAllowanceLine.SOURCE_ATTENDANCE,
            )

    if has_attendance:
        ul_days = unpaid_leave_working_days_in_month_strict(emp, month_start)
        ul_hours = payroll_hours_from_days(ul_days)
        unpaid_amt = amount_for_payroll_hours(total_pkg, ul_hours, settings)
        if ul_days > 0:
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_UNPAID_LEAVE,
                label=f'Unpaid Leave ({ul_hours} hrs @ AED {hourly_disp}/hr)',
                amount=unpaid_amt,
            )

        half_amt, half_wd = half_pay_leave_deduction(emp, month_start, hourly)
        if half_amt > 0:
            half_hours = payroll_hours_from_days(half_wd) * Decimal('0.5')
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_HALF_PAY_LEAVE,
                label=f'Half pay leave ({half_hours} hrs @ AED {hourly_disp}/hr)',
                amount=half_amt,
            )

        tier_amt, tier_days = tiered_sick_leave_deduction(emp, month_start, hourly)
        if tier_amt > 0:
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_SICK_TIERED,
                label=f'Sick Leave Half Pay Deduction ({tier_days} days)',
                amount=tier_amt,
            )

    if has_attendance and entity == 'uae' and (uc is None or uc.iloe_applicable) and settings.iloe_deduct_via_payroll:
        iloe_total, iloe_cat = compute_iloe_deduction(basic)
        if iloe_total > 0:
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_ILOE,
                label=f'ILOE Insurance (Cat {iloe_cat})',
                amount=iloe_total,
            )

    loc_norm = (getattr(emp, 'location', None) or '').strip().lower()
    if has_attendance and loc_norm == 'ksa':
        if kc is None or not kc.gosi_applicable:
            logger.warning(
                'GOSI skipped: no KSA compliance or GOSI not applicable for employee %s (%s)',
                emp.pk,
                emp.full_name,
            )
        else:
            gosi_gross = basic
            if kc.nationality == 'saudi':
                emp_pct = Decimal('0.10')
                er_pct = Decimal('0.12')
            else:
                emp_pct = Decimal('0')
                er_pct = Decimal('0.02')

            emp_gosi = (gosi_gross * emp_pct).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            er_gosi = (gosi_gross * er_pct).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            total_gosi = (emp_gosi + er_gosi).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            nat_code = kc.nationality or 'non_saudi'

            if emp_gosi > 0:
                PayrollDeductionLine.objects.update_or_create(
                    payroll=payroll,
                    code=PayrollDeductionLine.CODE_GOSI_EMPLOYEE,
                    defaults={
                        'label': 'GOSI Employee Contribution',
                        'amount': emp_gosi,
                    },
                )
            if er_gosi > 0:
                PayrollEmployerContribution.objects.update_or_create(
                    payroll=payroll,
                    code=PayrollEmployerContribution.CODE_GOSI_EMPLOYER,
                    defaults={
                        'label': 'GOSI Employer Contribution',
                        'amount': er_gosi,
                    },
                )

            co = payroll.company or getattr(emp, 'company', None)
            GOSIRecord.objects.update_or_create(
                payroll=payroll,
                defaults={
                    'employee': emp,
                    'company': co,
                    'month': month_start,
                    'basic_salary': gosi_gross,
                    'nationality': nat_code,
                    'gosi_number': (kc.gosi_number or '')[:80],
                    'iqama_number': (kc.iqama_number or '')[:20],
                    'employee_rate': emp_pct,
                    'employer_rate': er_pct,
                    'employee_contribution': emp_gosi,
                    'employer_contribution': er_gosi,
                    'total_contribution': total_gosi,
                    'gross_up_basic_for_rates': gosi_gross,
                },
            )

    if has_attendance:
        for adv in EmployeeAdvance.objects.filter(
            employee=emp,
            status=EmployeeAdvance.STATUS_ACTIVE,
            amount_remaining__gt=0,
        ).order_by('pk'):
            rem = adv.amount_remaining
            deduction = adv.monthly_deduction
            if deduction > rem:
                deduction = rem
            if deduction <= 0:
                continue
            PayrollDeductionLine.objects.create(
                payroll=payroll,
                code=PayrollDeductionLine.CODE_ADVANCE_REPAYMENT,
                label=f'Advance repayment ({adv.get_advance_type_display()}) [id:{adv.pk}]',
                amount=deduction,
            )

    if manual_misc > 0:
        PayrollDeductionLine.objects.create(
            payroll=payroll,
            code=PayrollDeductionLine.CODE_MANUAL,
            label='Manual / other deductions',
            amount=manual_misc,
        )

    total_d = (
        PayrollDeductionLine.objects.filter(payroll=payroll).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    ).quantize(Decimal('0.01'))

    total_allow = (
        PayrollAllowanceLine.objects.filter(payroll=payroll).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    ).quantize(Decimal('0.01'))
    payroll.allowances = total_allow
    payroll.gross_salary = (basic + structural_allowances_total(payroll)).quantize(Decimal('0.01'))

    payroll.deductions = total_d
    payroll.save(update_fields=['allowances', 'deductions', 'gross_salary'])
    payroll.calculate_net()

    as_of_day = monthrange(payroll.month.year, payroll.month.month)[1]
    as_of_date = date(payroll.month.year, payroll.month.month, as_of_day)
    if entity == 'uae' and (uc is None or uc.gratuity_applicable) and not getattr(emp, 'is_uae_national', False):
        yrs = _years_of_service(emp.date_of_joining, as_of_date)
        monthly_prov = calculate_monthly_gratuity_provision(emp, as_of_date)
        eosg = calculate_uae_gratuity(emp, as_of_date=as_of_date, termination_type=TERMINATION_TERMINATED)
        GratuityRecord.objects.create(
            employee=emp,
            payroll=payroll,
            as_of_date=as_of_date,
            years_of_service=yrs,
            provision_amount=monthly_prov,
            notes=(
                f'Monthly employer provision (UAE EOSG). '
                f'Full accrued if terminated today: AED {eosg["final_gratuity"]}.'
            ),
        )


def process_payroll(payroll: Payroll, user=None):
    """
    Calculate and post a draft payroll as one step; returns the journal.

    All or nothing: apply_payroll_computations reads Payroll.deductions as the manual
    amount and writes the full total back to it. If posting then failed and that total
    was kept, the next attempt would add every deduction a second time.
    """
    validate_attendance_finalized_for_payroll(payroll)
    with transaction.atomic():
        apply_payroll_computations(payroll)
        payroll.refresh_from_db()
        return payroll.post_to_accounting(user=user)


_ADVANCE_ID_LABEL = re.compile(r'\[id:(\d+)\]')


@transaction.atomic
def finalize_advance_repayments_for_payroll(payroll: Payroll) -> None:
    """After payroll is posted (processed), record repayments and update advance balances."""
    if payroll.status != 'processed':
        return
    for line in payroll.deduction_lines.filter(code=PayrollDeductionLine.CODE_ADVANCE_REPAYMENT):
        m = _ADVANCE_ID_LABEL.search(line.label or '')
        if not m:
            continue
        adv_id = int(m.group(1))
        try:
            adv = EmployeeAdvance.objects.select_for_update().get(pk=adv_id)
        except EmployeeAdvance.DoesNotExist:
            continue
        amt = line.amount
        if AdvanceRepayment.objects.filter(payroll=payroll, advance=adv).exists():
            continue
        AdvanceRepayment.objects.create(
            advance=adv,
            payroll=payroll,
            amount=amt,
            date=payroll.month,
            notes='',
            source=AdvanceRepayment.SOURCE_PAYROLL,
            journal_entry=payroll.journal_entry,
        )
        from apps.hr.advance_accounting import _apply_recovery

        _apply_recovery(adv, amt)


def estimate_payroll_deductions_preview(
    *,
    employee_pk: int,
    month_first: date,
    basic_salary: Decimal,
    allowances_total: Decimal,
    manual_misc: Decimal,
) -> dict:
    """
    Non-persistent deduction breakdown for the payroll add/edit form.
    Mirrors apply_payroll_computations logic without writing PayrollDeductionLine rows.
    """
    from apps.hr.models import Employee

    emp = Employee.objects.filter(pk=employee_pk, is_active=True).select_related().first()
    if not emp:
        return {
            'absent': Decimal('0'),
            'late': Decimal('0'),
            'unpaid_leave': Decimal('0'),
            'half_pay_leave': Decimal('0'),
            'sick_tiered': Decimal('0'),
            'iloe': Decimal('0'),
            'gosi_employee': Decimal('0'),
            'advance': Decimal('0'),
            'manual': manual_misc,
            'total': manual_misc,
            'estimated_net': basic_salary + allowances_total - manual_misc,
            'attendance_finalized': False,
        }

    settings = get_payroll_settings()
    profile = EmployeeHRProfile.objects.filter(employee=emp).first()
    entity = getattr(emp, 'location', None) or (profile.employment_entity if profile else 'uae')
    uc = UAECompliance.objects.filter(employee=emp).first()
    kc = KSACompliance.objects.filter(employee=emp).first()

    month_start = _month_first(month_first)
    summary = AttendanceSummary.objects.filter(employee=emp, month=month_start).first()
    att_set = AttendanceSettings.objects.get_or_create(pk=1)[0]

    total_pkg = (basic_salary + allowances_total).quantize(Decimal('0.01'))
    finalized = bool(summary and summary.is_finalized)
    hourly = payroll_hourly_rate(total_pkg, settings)

    has_attendance = employee_has_attendance_records(emp, month_start)
    if not has_attendance:
        absent_amt = amount_for_payroll_hours(
            total_pkg,
            payroll_hours_from_days(working_days_divisor_from_settings(settings)),
            settings,
        )
        late_amt = Decimal('0')
        unpaid_amt = Decimal('0')
        half_amt = Decimal('0')
        tier_amt = Decimal('0')
        iloe_amt = Decimal('0')
        gosi_amt = Decimal('0')
        advance_amt = Decimal('0')
    else:
        absent_days = payroll_absent_days_from_attendance(emp, month_start)
        absent_amt = amount_for_payroll_hours(total_pkg, payroll_hours_from_days(absent_days), settings)
        late_count = payroll_late_count_from_attendance(emp, month_start)
        late_amt = (att_set.late_deduction_amount * Decimal(late_count)).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        unpaid_amt = Decimal('0')
        half_amt = Decimal('0')
        tier_amt = Decimal('0')
        ul_days = unpaid_leave_working_days_in_month_strict(emp, month_start)
        unpaid_amt = amount_for_payroll_hours(total_pkg, payroll_hours_from_days(ul_days), settings)
        half_amt, _ = half_pay_leave_deduction(emp, month_start, hourly)
        tier_amt, _ = tiered_sick_leave_deduction(emp, month_start, hourly)

        iloe_amt = Decimal('0')
        if entity == 'uae' and (uc is None or uc.iloe_applicable) and settings.iloe_deduct_via_payroll:
            iloe_total, _ = compute_iloe_deduction(basic_salary)
            iloe_amt = iloe_total

        gosi_amt = Decimal('0')
        loc_prev = (getattr(emp, 'location', None) or '').strip().lower()
        if loc_prev == 'ksa' and kc is not None and kc.gosi_applicable:
            emp_pct = Decimal('0.10') if kc.nationality == 'saudi' else Decimal('0')
            gosi_amt = (basic_salary * emp_pct).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        advance_amt = Decimal('0')
        for adv in EmployeeAdvance.objects.filter(
            employee=emp,
            status=EmployeeAdvance.STATUS_ACTIVE,
            amount_remaining__gt=0,
        ).order_by('pk'):
            rem = adv.amount_remaining
            d = adv.monthly_deduction
            if d > rem:
                d = rem
            advance_amt += d

    manual = (manual_misc or Decimal('0')).quantize(Decimal('0.01'))
    total = (
        absent_amt
        + late_amt
        + unpaid_amt
        + half_amt
        + tier_amt
        + iloe_amt
        + gosi_amt
        + advance_amt
        + manual
    ).quantize(Decimal('0.01'))
    est_net = (basic_salary + allowances_total - total).quantize(Decimal('0.01'))

    return {
        'absent': absent_amt,
        'late': late_amt,
        'unpaid_leave': unpaid_amt,
        'half_pay_leave': half_amt,
        'sick_tiered': tier_amt,
        'iloe': iloe_amt,
        'gosi_employee': gosi_amt,
        'advance': advance_amt,
        'manual': manual,
        'total': total,
        'estimated_net': est_net,
        'attendance_finalized': finalized,
    }

