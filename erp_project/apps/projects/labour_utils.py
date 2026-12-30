"""Project labour cost from technician attendance × implied hourly rate."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from apps.hr.models import Employee


def implied_hourly_rate_from_basic(basic: Decimal, working_days: int | None = None) -> Decimal:
    """
    Consistent with payroll OT: monthly basic / payroll working days / 8 hours.
    """
    if not basic or basic <= 0:
        return Decimal('0.00')
    wd = int(working_days or 0)
    if wd <= 0:
        try:
            from apps.hr.payroll_processing import get_payroll_settings
            from apps.hr.salary_payroll_utils import working_days_divisor_from_settings

            wd = working_days_divisor_from_settings(get_payroll_settings())
        except Exception:
            wd = 30
    hourly = Decimal(basic) / Decimal(wd) / Decimal('8')
    return hourly.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def active_technician_projects(user):
    from apps.projects.models import Project

    if not user:
        return Project.objects.none()
    return Project.objects.filter(
        is_active=True,
        technicians=user,
        status__in=['planning', 'in_progress'],
    )


def infer_project_for_technician(user):
    """When a tech is on exactly one active project, attribute punches without a project."""
    qs = active_technician_projects(user)
    if qs.count() == 1:
        return qs.first()
    return None


def primary_technician_project(user):
    """Pick the best active project for bulk attendance / labour when not explicitly chosen."""
    if not user:
        return None
    qs = active_technician_projects(user)
    in_progress = qs.filter(status='in_progress').order_by('-start_date', '-pk').first()
    if in_progress:
        return in_progress
    return qs.order_by('-start_date', '-pk').first()


def labour_attendance_queryset(employee: Employee, project):
    """Attendance sessions explicitly clocked to this project only."""
    from apps.hr.models_extended import AttendanceRecord

    user_id = employee.user_id
    if not user_id or not project.technicians.filter(pk=user_id).exists():
        return AttendanceRecord.objects.none()

    qs = AttendanceRecord.objects.filter(
        employee=employee,
        project=project,
        is_active=True,
        check_in__isnull=False,
        check_out__isnull=False,
    )
    if project.end_date:
        qs = qs.filter(date__lte=project.end_date)
    return qs


def sum_labour_hours(records) -> Decimal:
    from apps.hr.attendance_utils import record_working_hours

    total = Decimal('0.00')
    for rec in records:
        total += record_working_hours(rec)
    return total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def project_labour_summary(project):
    """
    Per-technician totals: attendance rows with this project, sum working_hours,
    cost = hours × implied hourly rate from employee basic_salary.
    Returns (rows, total_hours, total_cost) where rows is list[dict].
    """
    technicians = list(
        project.technicians.filter(is_active=True).order_by('first_name', 'last_name', 'username')
    )

    rows = []
    total_hours = Decimal('0.00')
    total_cost = Decimal('0.00')

    for user in technicians:
        emp = (
            Employee.objects.filter(user=user, is_active=True)
            .only('id', 'user_id', 'first_name', 'last_name', 'employee_code', 'basic_salary')
            .first()
        )
        display = user.get_full_name() or user.username
        if not emp:
            rows.append(
                {
                    'display_name': display,
                    'employee_code': '—',
                    'hours': Decimal('0.00'),
                    'hourly_rate': Decimal('0.00'),
                    'labour_cost': Decimal('0.00'),
                }
            )
            continue

        attendance = labour_attendance_queryset(emp, project)
        hrs = sum_labour_hours(attendance)
        hourly = implied_hourly_rate_from_basic(emp.basic_salary or Decimal('0'))
        cost = (hrs * hourly).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        total_hours += hrs
        total_cost += cost
        rows.append(
            {
                'display_name': f'{emp.full_name} ({emp.employee_code})',
                'employee_code': emp.employee_code,
                'hours': hrs,
                'hourly_rate': hourly,
                'labour_cost': cost,
            }
        )

    return rows, total_hours.quantize(Decimal('0.01')), total_cost.quantize(Decimal('0.01'))
