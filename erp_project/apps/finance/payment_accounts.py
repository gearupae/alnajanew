"""
Single source of truth for which accounts belong to each payment method.

- Bank transfer / Cheque  -> BankAccount(kind='bank')      e.g. ADCB, Mashreq
- Cash                    -> cash/petty GL accounts         e.g. Cash in Hand, Petty Cash
- Credit card             -> CreditCard                     e.g. FAB, Ayana, Lakshmi

A BankAccount's ``kind`` (set in Settings -> Bank Accounts) is the only place the
bank-vs-cash split is defined, so every payment screen stays consistent.
"""
from __future__ import annotations

from .models import Account, BankAccount, CreditCard


def bank_accounts_qs():
    """Real bank accounts — for Bank transfer and Cheque."""
    return BankAccount.objects.filter(is_active=True, kind=BankAccount.KIND_BANK).order_by('name')


def cash_bank_accounts_qs():
    """Cash / petty-cash tills, as BankAccount records."""
    return BankAccount.objects.filter(is_active=True, kind=BankAccount.KIND_CASH).order_by('name')


def _bank_gl_ids():
    return BankAccount.objects.filter(
        is_active=True, kind=BankAccount.KIND_BANK
    ).values_list('gl_account_id', flat=True)


def cash_gl_accounts_qs():
    """
    Cash-account GL accounts for the Cash method.

    Every is_cash_account GL account except those that back a real bank account,
    so banks never show up under Cash and cash tills never show up under Bank.
    """
    return (
        Account.objects.filter(is_active=True, is_cash_account=True)
        .exclude(pk__in=list(_bank_gl_ids()))
        .order_by('code')
    )


def credit_cards_qs():
    """Company credit cards — for the Credit card method."""
    return CreditCard.objects.filter(is_active=True).order_by('name')
