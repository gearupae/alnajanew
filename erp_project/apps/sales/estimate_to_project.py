"""
Create a project from an approved estimate, or link it to an existing one.

Estimate lines are never copied to the project: items reach the project Items table only
when they are requested from the project.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from apps.projects.models import Project


@transaction.atomic
def create_project_from_estimate(*, estimate, submitted_by=None):
    """
    Create a new Project and link estimate.project.
    `estimate` must be quotation-won and not already linked to a project.

    Project fields: ``contract_value`` = estimate selling total (incl. profit + VAT);
    ``budget`` = sum of line base prices (inventory selling price × qty, excl. profit and VAT);
    ``estimated_cost`` is left at zero for manual entry later.
    """
    name = f'{estimate.estimate_number} — {estimate.customer.name}'[:200]
    desc_parts = []
    if estimate.notes:
        desc_parts.append(estimate.notes.strip())
    desc_parts.append(f'Created from estimate {estimate.estimate_number}.')
    description = '\n\n'.join(desc_parts)[:5000]

    from apps.projects.conversion_approval import (
        project_conversion_approval_configured,
        queue_project_conversion_approval,
    )

    needs_conversion_approval = project_conversion_approval_configured()
    initial_status = 'draft' if needs_conversion_approval else 'planning'

    customer = estimate.customer
    payment_terms = 'Net 30'
    if customer and (customer.payment_terms or '').strip():
        payment_terms = customer.payment_terms.strip()

    project = Project.objects.create(
        name=name,
        description=description,
        customer=customer,
        manager=estimate.assigned_to,
        status=initial_status,
        start_date=estimate.date,
        contract_value=estimate.total_amount or Decimal('0.00'),
        budget=estimate.project_budget(),
        estimated_cost=Decimal('0.00'),
        payment_terms=payment_terms,
    )
    if estimate.assigned_to_id:
        project.members.add(estimate.assigned_to)

    estimate.project = project
    estimate.save(update_fields=['project'])

    from apps.sales.invoice_project_link import sync_estimate_invoices_to_project

    sync_estimate_invoices_to_project(estimate, project)

    if needs_conversion_approval and submitted_by:
        from apps.projects.operation_access import project_skips_approval_gates

        if not project_skips_approval_gates(project):
            queue_project_conversion_approval(submitted_by, project)
        else:
            from apps.projects.conversion_approval import approve_project_conversion

            approve_project_conversion(project)

    return project


@transaction.atomic
def link_estimate_to_existing_project(*, estimate, project, submitted_by=None):
    """
    Link a quotation-won estimate to an existing project.

    Does not run conversion approval (that applies only to newly created projects).
    Adds estimate contract total to ``contract_value`` and base-cost total to ``budget``.
    """
    estimate.project = project
    estimate.save(update_fields=['project'])

    from apps.sales.invoice_project_link import sync_estimate_invoices_to_project

    sync_estimate_invoices_to_project(estimate, project)

    project.sync_financials_from_linked_estimates()

    if estimate.assigned_to_id and not project.members.filter(pk=estimate.assigned_to_id).exists():
        project.members.add(estimate.assigned_to)

    return project
