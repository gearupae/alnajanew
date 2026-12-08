"""Excel export for Settings → Users (superuser operations / onboarding)."""
from __future__ import annotations

import re
from io import BytesIO

from django.conf import settings
from django.contrib.auth import get_user_model

User = get_user_model()

SITE_BASE = getattr(settings, 'USER_EXPORT_SITE_BASE_URL', 'https://alnajah.telldb.com').rstrip('/')


def _export_email(user) -> str:
    email = (user.email or '').strip()
    if email:
        return email
    safe = re.sub(r'[^a-zA-Z0-9._-]+', '', user.username or '') or f'user{user.pk}'
    return f'{safe}@noemail.alnajah.local'


def _password_reference(_user) -> str:
    """Reference login password for the export sheet (not read from the database)."""
    return getattr(settings, 'USER_EXPORT_LOGIN_PASSWORD', 'admin123')


def _user_queryset():
    return (
        User.objects.all()
        .select_related('employee_profile')
        .prefetch_related('user_roles__role')
        .order_by('username')
    )


def build_users_workbook_bytes() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    login_pw = _password_reference(None)

    wb = Workbook()
    ws_info = wb.active
    ws_info.title = 'Instructions'

    title_font = Font(bold=True, size=14)
    heading_font = Font(bold=True, size=11)
    link_font = Font(color='0563C1', underline='single')
    wrap = Alignment(wrap_text=True, vertical='top')

    ws_info.column_dimensions['A'].width = 100

    def _link_row(row_idx: int, label: str, url: str):
        cell = ws_info.cell(row=row_idx, column=1, value=f'{label}: {url}')
        cell.alignment = wrap
        cell.font = link_font
        cell.hyperlink = url

    info_row = 1
    ws_info.cell(row=info_row, column=1, value='Al Najah ERP — User accounts & access').font = title_font
    info_row += 2
    ws_info.cell(row=info_row, column=1, value='Passwords in the Users sheet:').font = heading_font
    info_row += 1
    ws_info.cell(
        row=info_row,
        column=1,
        value=(
            f'Current login password for all listed users: {login_pw} (username unchanged). '
            'After a user changes their password in Edit User, this sheet may be out of date — re-export from Settings → Users.'
        ),
    ).alignment = wrap
    info_row += 2
    ws_info.cell(row=info_row, column=1, value='Change roles (which role(s) a user has):').font = heading_font
    info_row += 1
    ws_info.cell(row=info_row, column=1, value='1. Settings → Users → Edit (pencil) → Roles → Save.').alignment = wrap
    info_row += 1
    _link_row(info_row, 'Users list', f'{SITE_BASE}/settings/users/')
    info_row += 2
    ws_info.cell(row=info_row, column=1, value='Change module permissions (per role):').font = heading_font
    info_row += 1
    ws_info.cell(
        row=info_row,
        column=1,
        value='1. Settings → Roles → Permissions on a role → tick View / Create / Edit / Delete / Approve.',
    ).alignment = wrap
    info_row += 1
    _link_row(info_row, 'Roles', f'{SITE_BASE}/settings/roles/')
    info_row += 2
    ws_info.cell(row=info_row, column=1, value='Change password:').font = heading_font
    info_row += 1
    ws_info.cell(
        row=info_row,
        column=1,
        value='1. Settings → Users → Edit user → Password + Confirm password → Save.',
    ).alignment = wrap
    info_row += 1
    _link_row(info_row, 'User guide', f'{SITE_BASE}/settings/user-guide/')
    info_row += 2
    ws_info.cell(row=info_row, column=1, value='Deactivate user (super admin only):').font = heading_font
    info_row += 1
    ws_info.cell(
        row=info_row,
        column=1,
        value=f'Ban/check button on {SITE_BASE}/settings/users/ (super admin only).',
    ).alignment = wrap

    ws = wb.create_sheet('Users')
    headers = [
        'Username',
        'Full name',
        'Email (export)',
        'HR employee #',
        'Roles',
        'Active',
        'Superuser',
        'Last login',
        'Password (reference)',
        'Edit user (link)',
    ]
    header_fill = PatternFill(start_color='171717', end_color='171717', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF')

    for col, label in enumerate(headers, start=1):
        c = ws.cell(row=1, column=col, value=label)
        c.fill = header_fill
        c.font = header_font

    for row_idx, user in enumerate(_user_queryset(), start=2):
        roles = ', '.join(ur.role.name for ur in user.user_roles.all() if getattr(ur, 'role', None))
        emp = getattr(user, 'employee_profile', None)
        edit_url = f'{SITE_BASE}/settings/users/{user.pk}/edit/'

        values = [
            user.username,
            user.get_full_name() or '',
            _export_email(user),
            emp.employee_code if emp else '',
            roles,
            'Yes' if user.is_active else 'No',
            'Yes' if user.is_superuser else 'No',
            user.last_login.strftime('%d/%m/%Y %H:%M') if user.last_login else '',
            _password_reference(user),
            edit_url,
        ]
        for col, val in enumerate(values, start=1):
            cell = ws.cell(row=row_idx, column=col, value=val)
            if col == 10:
                cell.hyperlink = edit_url
                cell.font = link_font

    from openpyxl.utils import get_column_letter

    widths = {1: 18, 2: 22, 3: 32, 4: 14, 5: 28, 6: 8, 7: 10, 8: 18, 9: 36, 10: 42}
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()