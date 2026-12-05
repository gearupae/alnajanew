"""
Load the Al Najah project list (projects as at 30-11-2026) into the ERP.

Input is a JSON bundle built from the client's "PROJECT LIST.xlsx" (kept outside git):
  {"projects": [{sl, code, name, customer: {customer_number}|{new}|null, start_date, status,
                 manager_employee, contract_value, opening_received, balance, description}],
   "new_customers": [...]}

For each project it sets the contract value and the amount received before go-live
(Project.opening_received_amount), so Received / Balance in the ERP match the list.
No accounting entries are posted: the customer receivables are already in the
go-live opening balances.

Customers named in the list that are not in the ERP are created (company name only).
The salesperson becomes the project manager (via the employee's user login).

Runs as a DRY RUN by default (rolled back); pass --commit to keep. Re-running is refused
while imported projects exist, unless --replace is given (deletes the previously
imported projects first; customers are kept).

Usage: python manage.py alnajah_load_projects --data /path/alnajah_projects_bundle.json [--commit] [--replace]
"""
import json
from collections import Counter
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

MARKER = 'Imported from project list'


class _DryRun(Exception):
    pass


class Command(BaseCommand):
    help = 'Load the Al Najah project list (contract value + amount received before go-live).'

    def add_arguments(self, parser):
        parser.add_argument('--data', required=True)
        parser.add_argument('--commit', action='store_true')
        parser.add_argument('--replace', action='store_true')

    def handle(self, *args, **opts):
        bundle = json.load(open(opts['data'], encoding='utf-8'))
        mode = 'COMMIT' if opts['commit'] else 'DRY RUN (rolled back at the end)'
        self.stdout.write(f'=== Al Najah project list — {mode} ===')
        try:
            with transaction.atomic():
                self._run(bundle, opts['replace'])
                if not opts['commit']:
                    raise _DryRun
        except _DryRun:
            self.stdout.write(self.style.WARNING('DRY RUN OK — nothing was saved. Re-run with --commit to apply.'))
            return
        self.stdout.write(self.style.SUCCESS('COMMITTED. Projects are live.'))

    def _run(self, bundle, replace):
        from apps.crm.models import Customer
        from apps.hr.models import Employee
        from apps.projects.models import Project
        from apps.projects.project_receipt_metrics import project_receipt_totals

        existing = Project.objects.filter(description__startswith=MARKER)
        if existing.exists():
            if not replace:
                raise CommandError(f'{existing.count()} imported projects already exist; use --replace to reload them.')
            self.stdout.write(f'Removing {existing.count()} previously imported projects')
            existing.delete()

        actor = get_user_model().objects.filter(is_superuser=True, is_active=True).order_by('pk').first()

        # customers
        customers = {c.customer_number: c for c in Customer.objects.all()}
        new = {}
        for name in bundle['new_customers']:
            hit = Customer.objects.filter(company__iexact=name).first() or Customer.objects.filter(name__iexact=name).first()
            new[name] = hit or Customer.objects.create(
                customer_number='', name='', company=name[:200], customer_type='customer', status='active',
                notes='Created from the project list (PROJECT LIST.xlsx) at go-live; contact details to be added.',
                created_by=actor,
            )
        created = sum(1 for c in new.values() if c.notes.startswith('Created from the project list'))
        self.stdout.write(f'1) Customers: {created} created from the project list, '
                          f'{len(new) - created} already existed by name')

        # managers (salesperson -> employee's user login)
        managers = {}
        for emp_name in {p['manager_employee'] for p in bundle['projects'] if p['manager_employee']}:
            first, _, last = emp_name.partition(' ')
            emp = Employee.objects.filter(first_name__iexact=first, last_name__iexact=last).first()
            if not emp or not emp.user_id:
                raise CommandError(f'Salesperson employee/login not found: {emp_name}')
            managers[emp_name] = emp.user

        # projects
        taken = set(Project.objects.values_list('project_code', flat=True))
        made = []
        for p in bundle['projects']:
            cust = None
            if p['customer']:
                if 'customer_number' in p['customer']:
                    cust = customers.get(p['customer']['customer_number'])
                    if cust is None:
                        raise CommandError(f"Customer {p['customer']['customer_number']} not found ({p['name']})")
                else:
                    cust = new[p['customer']['new']]
            code = p['code']
            if code and code in taken:
                raise CommandError(f'Project code already used: {code}')
            proj = Project(
                project_code=code, name=p['name'], description=p['description'], customer=cust,
                manager=managers.get(p['manager_employee']), status=p['status'],
                start_date=date.fromisoformat(p['start_date']) if p['start_date'] else None,
                billing_type='fixed', payment_terms='',
                contract_value=Decimal(p['contract_value']), opening_received_amount=Decimal(p['opening_received']),
                created_by=actor,
            )
            proj.save()
            taken.add(proj.project_code)
            made.append((proj, p))
        st = Counter(proj.status for proj, _ in made)
        self.stdout.write(f'2) Projects: {len(made)} ({", ".join(f"{k} {v}" for k, v in sorted(st.items()))}); '
                          f'{sum(1 for _, p in made if not p["code"])} given an automatic code')

        # verify: ERP Received / Balance == project list for every project
        errors = []
        tot = Counter()
        for proj, p in made:
            r = project_receipt_totals(proj)
            if r['received_amount'] != Decimal(p['opening_received']) or r['balance_amount'] != Decimal(p['balance']):
                errors.append(f"{proj.project_code}: ERP received {r['received_amount']} balance {r['balance_amount']} "
                              f"vs list {p['opening_received']} / {p['balance']}")
            tot['contract'] += proj.contract_value
            tot['received'] += r['received_amount']
            tot['balance'] += r['balance_amount']
        if errors:
            raise CommandError('Verification failed:\n  ' + '\n  '.join(errors))
        self.stdout.write(self.style.SUCCESS(
            f"3) Verified: Received and Balance match the list on all {len(made)} projects — "
            f"contract {tot['contract']:,.2f}, received {tot['received']:,.2f}, balance {tot['balance']:,.2f}"))
        for w in bundle.get('warnings', []):
            self.stdout.write(self.style.WARNING(f'  ! {w}'))
