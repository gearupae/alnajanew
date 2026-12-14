"""Ensure cash / petty-cash GL accounts can be selected as payment sources."""

from django.db.models import Q

from .models import Account, AccountCategory, AccountType, BankAccount

SWEATHA_PETTY_CASH_NAME = 'Petty Cash – Sweatha'

_CASH_NAME_Q = (
    Q(name__icontains='petty cash')
    | Q(name__icontains='sweatha')
    | Q(name__icontains='swetha')
    | Q(name__icontains='cash in hand')
    | Q(name__icontains='cash on hand')
    | Q(name__icontains='cash in office')
)


def _bank_name_for_cash_gl(account: Account) -> str:
    name = (account.name or '').lower()
    if 'petty' in name or 'sweatha' in name or 'swetha' in name:
        return 'Petty Cash'
    return 'Cash'


def _display_name_for_cash_gl(account: Account) -> str:
    name = (account.name or '').lower()
    if 'petty' in name or 'sweatha' in name or 'swetha' in name:
        return account.name
    if (
        account.code == '1010'
        or 'cash on hand' in name
        or 'cash in hand' in name
        or 'cash in office' in name
    ):
        return 'Cash in Hand'
    return account.name


def ensure_sweatha_petty_cash_gl():
    """Create Petty Cash – Sweatha GL if this database does not already have one."""
    existing = (
        Account.objects.filter(is_active=True)
        .filter(Q(name__icontains='petty cash'))
        .filter(Q(name__icontains='sweatha') | Q(name__icontains='swetha'))
        .first()
    )
    if existing:
        return existing

    parent = (
        Account.objects.filter(code='1001').first()
        or Account.objects.filter(code='1000').first()
        or Account.objects.filter(account_category=AccountCategory.CASH_BANK, parent__isnull=True).first()
    )
    code = '1020'
    if Account.objects.filter(code=code).exists():
        code = '1025'
        n = 1025
        while Account.objects.filter(code=str(n)).exists():
            n += 1
        code = str(n)

    return Account.objects.create(
        code=code,
        name=SWEATHA_PETTY_CASH_NAME,
        account_type=AccountType.ASSET,
        account_category=AccountCategory.CASH_BANK,
        parent=parent,
        is_cash_account=True,
        is_active=True,
        description='Sweatha petty cash fund',
    )


def cash_gl_accounts_for_payments():
    """Active cash / petty-cash GL accounts used as payment sources."""
    return (
        Account.objects.filter(is_active=True)
        .filter(Q(is_cash_account=True) | Q(account_category='cash_bank') | _CASH_NAME_Q)
        .filter(_CASH_NAME_Q | Q(code='1010'))
        .exclude(name__icontains='bank')
        .order_by('code', 'name')
    )


def ensure_cash_payment_bank_accounts():
    """
    Create BankAccount wrappers for cash-in-hand and petty-cash GL accounts
    so expense-claim (and similar) payment dropdowns can credit them.
    """
    created = []
    ensure_sweatha_petty_cash_gl()
    for account in cash_gl_accounts_for_payments():
        display_name = _display_name_for_cash_gl(account)
        bank_name = _bank_name_for_cash_gl(account)
        existing = BankAccount.objects.filter(gl_account=account).first()
        if existing:
            updates = []
            if existing.name != display_name:
                existing.name = display_name
                updates.append('name')
            if existing.bank_name != bank_name:
                existing.bank_name = bank_name
                updates.append('bank_name')
            if existing.kind != BankAccount.KIND_CASH:
                existing.kind = BankAccount.KIND_CASH
                updates.append('kind')
            if updates:
                existing.save(update_fields=updates)
            continue
        created.append(
            BankAccount.objects.create(
                name=display_name,
                bank_name=bank_name,
                kind=BankAccount.KIND_CASH,
                gl_account=account,
                currency=getattr(account, 'currency', None) or 'AED',
            )
        )
    return created


def payment_bank_account_queryset():
    """Active bank + cash sources for 'Paid from' dropdowns."""
    ensure_cash_payment_bank_accounts()
    return BankAccount.objects.filter(is_active=True).select_related('gl_account').order_by(
        'bank_name', 'name'
    )
