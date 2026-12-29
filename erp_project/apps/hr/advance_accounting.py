"""Employee salary advance accounting.

A salary advance is a RECEIVABLE from the employee, held on the account mapped to
``payroll_employee_advance`` (Finance → Account Mapping). Every path that touches it:

    Issue (cash out)       Dr Employee Advance        / Cr funding Bank/Cash
    Payroll recovery       Dr Salary Payable          / Cr Employee Advance   (Payroll.post_to_accounting)
    Direct repayment       Dr Bank/Cash (chosen)      / Cr Employee Advance
    Repayment reversal     mirror of the repayment journal (JournalEntry.reverse)

Opening-balance advances (from the go-live trial balance) carry only the opening
receivable: no issue journal. No P&L and no VAT on any of these entries.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.hr.models_extended import AdvanceRepayment, EmployeeAdvance

CENT = Decimal('0.01')
EMPLOYEE_ADVANCE_MAPPING = 'payroll_employee_advance'
# Method -> mapping that names the account "Received into" starts on.
REPAYMENT_DEFAULT_MAPPINGS = {
    'bank': 'payroll_payment',
    'cash': 'payroll_advance_repayment_cash',
}


def employee_advance_account():
    """Mapped Employee Advance receivable (leaf). Fails loudly when unmapped."""
    from apps.finance.models import AccountMapping

    return AccountMapping.require_posting_account(
        EMPLOYEE_ADVANCE_MAPPING,
        not_configured_message=(
            'Employee Advance account is not mapped. Map "Payroll - Employee Salary Advance '
            '(Receivable)" (payroll_employee_advance) in Finance → Account Mapping.'
        ),
        context='employee advance receivable',
    )


def repayment_accounts():
    """Active bank / cash accounts that sit on an active cash-and-bank asset GL account."""
    from apps.finance.models import AccountType, BankAccount

    return BankAccount.objects.filter(
        is_active=True,
        gl_account__is_active=True,
        gl_account__account_type=AccountType.ASSET,
        gl_account__is_cash_account=True,
    ).select_related('gl_account').order_by('kind', 'name')


def default_repayment_accounts():
    """{method: account pk or None}: the mapped account, else the only one of that kind."""
    from apps.finance.models import AccountMapping

    accounts = list(repayment_accounts())
    defaults = {}
    for method, mapping in REPAYMENT_DEFAULT_MAPPINGS.items():
        of_kind = [a for a in accounts if a.kind == method]
        gl = AccountMapping.get_account(mapping, raise_error=False)
        match = next((a for a in of_kind if gl and a.gl_account_id == gl.pk), None)
        if match is None and len(of_kind) == 1:
            match = of_kind[0]
        defaults[method] = match.pk if match else None
    return defaults


def _funds_gl(bank_account, role):
    if not bank_account:
        raise ValidationError(f'Select the bank / cash account {role}.')
    if not bank_account.gl_account_id:
        raise ValidationError(f'{bank_account.name} has no linked GL account. Configure it in Finance → Bank Accounts.')
    return bank_account.gl_account


def _post_two_line_journal(*, date, reference, description, debit_account, credit_account,
                           amount, debit_desc, credit_desc, source_id, user):
    from apps.finance.models import Account, AccountingPeriod, FiscalYear, JournalEntry, JournalEntryLine

    FiscalYear.validate_posting_allowed(date)
    # Stamp the accounting period so JournalEntry.post() enforces its lock.
    period = AccountingPeriod.objects.filter(start_date__lte=date, end_date__gte=date).order_by('start_date').first()
    Account.ensure_accounts_leaf_for_posting([
        ('debit account', debit_account),
        ('credit account', credit_account),
    ])
    journal = JournalEntry.objects.create(
        date=date,
        reference=reference,
        description=description,
        entry_type='standard',
        source_module='payroll',
        source_id=source_id,
        period=period,
        created_by=user,
    )
    JournalEntryLine.objects.create(
        journal_entry=journal, account=debit_account, description=debit_desc,
        debit=amount, credit=Decimal('0.00'),
    )
    JournalEntryLine.objects.create(
        journal_entry=journal, account=credit_account, description=credit_desc,
        debit=Decimal('0.00'), credit=amount,
    )
    journal.calculate_totals()
    journal.post(user)  # enforces period / VAT-period locks; raises on any blocker
    return journal


def _refresh_bank_balance(bank_account):
    if bank_account is not None:
        bank_account.refresh_from_db(fields=['gl_account'])
        bank_account.gl_account.refresh_from_db(fields=['balance'])
        bank_account.update_balance()


def _apply_recovery(advance, delta):
    """Move ``delta`` (positive = recovered, negative = un-recovered) through the advance balances."""
    advance.amount_repaid = (advance.amount_repaid + delta).quantize(CENT)
    advance.amount_remaining = (advance.amount - advance.amount_repaid).quantize(CENT)
    if advance.amount_remaining <= 0:
        advance.amount_remaining = Decimal('0.00')
        advance.status = EmployeeAdvance.STATUS_FULLY_REPAID
    elif advance.status == EmployeeAdvance.STATUS_FULLY_REPAID:
        advance.status = EmployeeAdvance.STATUS_ACTIVE
    advance.save(update_fields=['amount_repaid', 'amount_remaining', 'status', 'updated_at'])


@transaction.atomic
def post_advance_issue(advance, user=None):
    """Dr Employee Advance / Cr funding Bank/Cash for a newly issued (non-opening) advance."""
    advance = EmployeeAdvance.objects.select_for_update().get(pk=advance.pk)
    if advance.is_opening_balance:
        raise ValidationError('Opening-balance advances carry no issue journal.')
    if advance.issue_journal_id:
        raise ValidationError('This advance has already been posted.')
    if advance.amount <= 0:
        raise ValidationError('Advance amount must be greater than zero.')
    funds = _funds_gl(advance.funding_account, 'the advance was paid from')
    receivable = employee_advance_account()
    emp = advance.employee
    journal = _post_two_line_journal(
        date=advance.date_issued,
        reference=f'EMP-ADV-{advance.pk}',
        description=f'Salary advance issued: {emp.full_name} ({emp.employee_code})',
        debit_account=receivable,
        credit_account=funds,
        amount=advance.amount,
        debit_desc=f'Employee advance — {emp.full_name}',
        credit_desc=f'Advance paid to {emp.full_name}',
        source_id=advance.pk,
        user=user,
    )
    advance.issue_journal = journal
    advance.save(update_fields=['issue_journal', 'updated_at'])
    _refresh_bank_balance(advance.funding_account)
    return journal


@transaction.atomic
def record_direct_repayment(advance, *, amount, date, payment_account, notes='', user=None):
    """Employee pays back in cash/bank outside payroll: Dr Bank/Cash / Cr Employee Advance."""
    advance = EmployeeAdvance.objects.select_for_update().get(pk=advance.pk)
    amount = Decimal(amount or 0).quantize(CENT)
    if advance.status != EmployeeAdvance.STATUS_ACTIVE or not advance.is_active:
        raise ValidationError(f'Advance is {advance.get_status_display().lower()}; nothing to repay.')
    if amount <= 0:
        raise ValidationError('Repayment amount must be greater than zero.')
    if amount > advance.amount_remaining:
        raise ValidationError(
            f'Repayment {amount:,.2f} exceeds the remaining balance {advance.amount_remaining:,.2f}.'
        )
    funds = _funds_gl(payment_account, 'the repayment was received into')
    if not repayment_accounts().filter(pk=payment_account.pk).exists():
        raise ValidationError(f'{payment_account.name} is not an active bank / cash account.')
    receivable = employee_advance_account()
    emp = advance.employee

    repayment = AdvanceRepayment.objects.create(
        advance=advance,
        amount=amount,
        date=date,
        notes=notes or '',
        source=AdvanceRepayment.SOURCE_DIRECT,
        payment_account=payment_account,
    )
    method = 'Cash' if payment_account.kind == 'cash' else 'Bank'
    journal = _post_two_line_journal(
        date=date,
        reference=f'EMP-ADV-REPAY-{repayment.pk}',
        description=f'Salary advance repayment ({method}): {emp.full_name} — advance #{advance.pk}',
        debit_account=funds,
        credit_account=receivable,
        amount=amount,
        debit_desc=f'Advance repaid by {emp.full_name}',
        credit_desc=f'Employee advance — {emp.full_name}',
        source_id=repayment.pk,
        user=user,
    )
    repayment.journal_entry = journal
    repayment.save(update_fields=['journal_entry', 'updated_at'])
    _apply_recovery(advance, amount)
    _refresh_bank_balance(payment_account)
    return repayment


@transaction.atomic
def reverse_direct_repayment(repayment, *, reason='', user=None):
    """Posted direct repayments are immutable: correct them only by reversing the journal."""
    repayment = AdvanceRepayment.objects.select_for_update().get(pk=repayment.pk)
    if repayment.source != AdvanceRepayment.SOURCE_DIRECT:
        raise ValidationError('Payroll recoveries are corrected through the payroll, not here.')
    if repayment.status != AdvanceRepayment.STATUS_POSTED or not repayment.journal_entry_id:
        raise ValidationError('Only posted direct repayments can be reversed.')
    advance = EmployeeAdvance.objects.select_for_update().get(pk=repayment.advance_id)
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError('Give a reason for the reversal.')
    reversal = repayment.journal_entry.reverse(user, reason=reason)  # respects period / FY / VAT locks
    repayment.status = AdvanceRepayment.STATUS_REVERSED
    repayment.reversal_journal = reversal
    repayment.reversed_at = timezone.now()
    repayment.reversed_by = user
    repayment.reversal_reason = reason
    repayment.save(update_fields=[
        'status', 'reversal_journal', 'reversed_at', 'reversed_by', 'reversal_reason', 'updated_at',
    ])
    _apply_recovery(advance, -repayment.amount)
    _refresh_bank_balance(repayment.payment_account)
    return reversal


def payroll_advance_recoveries(payroll):
    """[(advance, amount)] recovered by this payroll's advance-repayment deduction lines.

    Locks each advance and refuses to post a recovery larger than what is still
    outstanding (e.g. a direct repayment recorded after the draft was computed),
    so payroll and direct repayments can never recover the same money twice.
    """
    from apps.hr.models_extended import PayrollDeductionLine
    from apps.hr.payroll_processing import _ADVANCE_ID_LABEL

    totals = {}
    for line in payroll.deduction_lines.filter(code=PayrollDeductionLine.CODE_ADVANCE_REPAYMENT):
        m = _ADVANCE_ID_LABEL.search(line.label or '')
        if not m or line.amount <= 0:
            continue
        totals[int(m.group(1))] = totals.get(int(m.group(1)), Decimal('0.00')) + line.amount
    out = []
    for adv_id in sorted(totals):
        amt = totals[adv_id].quantize(CENT)
        adv = EmployeeAdvance.objects.select_for_update().filter(pk=adv_id).first()
        if adv is None:
            raise ValidationError(f'Payroll deducts an advance repayment for advance #{adv_id}, which no longer exists.')
        if AdvanceRepayment.objects.filter(payroll=payroll, advance=adv).exists():
            continue
        if adv.status != EmployeeAdvance.STATUS_ACTIVE or amt > adv.amount_remaining:
            raise ValidationError(
                f'Advance #{adv.pk} ({adv.employee.full_name}): payroll deducts {amt:,.2f} but only '
                f'{adv.amount_remaining:,.2f} remains outstanding. Recalculate the draft payroll before processing.'
            )
        out.append((adv, amt))
    return out
