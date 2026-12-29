"""Mirror approved consumable requests onto a project's Items table (ProjectItemLine)."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max


def _request_group_name(consumable_request) -> str:
    return f'Consumable — {consumable_request.request_number}'[:200]


def _request_rows(consumable_request) -> list[tuple]:
    """(item, quantity, unit cost) for each requested line."""
    from apps.inventory.models import Item

    if consumable_request.items.exists():
        raw = [
            (li.item, li.quantity, li.unit_cost)
            for li in consumable_request.items.select_related('item')
        ]
    elif consumable_request.item_id and consumable_request.quantity:
        raw = [(consumable_request.item, consumable_request.quantity, consumable_request.unit_cost)]
    else:
        raw = []

    rows = []
    for item, qty, unit_cost in raw:
        if not item:
            continue
        uc = unit_cost or Decimal('0')
        if uc <= 0:
            uc = item.purchase_price or Decimal('0')
        rows.append((item, Item.normalize_quantity(item, qty or Decimal('0')), uc))
    return rows


def _create_project_lines(project, group_name, rows) -> int:
    from apps.projects.models import ProjectItemLine

    agg = ProjectItemLine.objects.filter(project_id=project.pk).aggregate(mx=Max('sort_order'))
    sort_next = (agg['mx'] or 0) + 1
    ProjectItemLine.objects.bulk_create([
        ProjectItemLine(
            project_id=project.pk,
            sort_order=sort_next + i,
            group_name=group_name,
            description=(item.name or '')[:500],
            inventory_item=item,
            quantity=qty,
            unit_price=uc,
            rate=uc,
            line_net=(qty * uc).quantize(Decimal('0.01')),
            vat_amount=Decimal('0'),
        )
        for i, (item, qty, uc) in enumerate(rows)
    ])
    return len(rows)


def sync_consumable_request_to_project_item_lines(consumable_request) -> int:
    """
    Append consumable lines to ``project.item_lines`` when ``consumable_request.project`` is set.

    Uses ``group_name`` ``Consumable — {request_number}`` so the same request is not duplicated
    if sync runs from both approve and dispense workflows.

    Returns the number of ``ProjectItemLine`` rows created.
    """
    from apps.projects.models import ProjectItemLine

    project = consumable_request.project
    if not project:
        return 0

    group_name = _request_group_name(consumable_request)
    if ProjectItemLine.objects.filter(project_id=project.pk, group_name=group_name).exists():
        return 0

    return _create_project_lines(project, group_name, _request_rows(consumable_request))


@transaction.atomic
def resync_consumable_request_project_item_lines(consumable_request) -> None:
    """
    Make the project Items table match an edited request: changed items and quantities,
    removed lines, and a changed (or cleared) project. A deleted or rejected request
    keeps no lines on any project.

    Raises ValidationError, changing nothing, when this would leave less on a project
    than has already been delivered there. Lines whose item is unchanged keep their price.
    """
    from apps.projects.item_delivery import project_item_delivered_qty, project_item_required_qty
    from apps.projects.models import ProjectItemLine

    group_name = _request_group_name(consumable_request)
    withdrawn = not consumable_request.is_active or consumable_request.status == 'rejected'
    project = None if withdrawn else consumable_request.project
    rows = _request_rows(consumable_request) if project else []
    old_lines = list(
        ProjectItemLine.objects.select_for_update(of=('self',))
        .filter(group_name=group_name)
        .select_related('project', 'inventory_item')
    )

    new_qty = defaultdict(Decimal)
    for item, qty, _ in rows:
        new_qty[item.pk] += qty

    old_scope = {}
    for line in old_lines:
        if line.inventory_item_id:
            key = (line.project_id, line.inventory_item_id)
            _, _, old_qty = old_scope.get(key, (None, None, Decimal('0')))
            old_scope[key] = (line.project, line.inventory_item, old_qty + line.quantity)
    for (project_id, item_id), (old_project, item, old_qty) in old_scope.items():
        kept = new_qty[item_id] if project and project.pk == project_id else Decimal('0')
        if kept >= old_qty:
            continue
        delivered = project_item_delivered_qty(old_project, item)
        required = project_item_required_qty(old_project, item) or Decimal('0')
        if required - old_qty + kept < delivered:
            raise ValidationError(
                f'{item.name}: {delivered} already delivered to project '
                f'{old_project.project_code}. Return the items to stock first, or keep '
                f'enough of them on this request.'
            )

    reusable = defaultdict(list)
    for line in old_lines:
        if project and line.project_id == project.pk and line.inventory_item_id:
            reusable[line.inventory_item_id].append(line)

    kept_pks = set()
    to_create = []
    for item, qty, uc in rows:
        if not reusable[item.pk]:
            to_create.append((item, qty, uc))
            continue
        line = reusable[item.pk].pop(0)
        kept_pks.add(line.pk)
        if line.quantity != qty:
            line.quantity = qty
            line.line_net = (qty * (line.rate or Decimal('0'))).quantize(Decimal('0.01'))
            line.save(update_fields=['quantity', 'line_net'])

    ProjectItemLine.objects.filter(
        pk__in=[line.pk for line in old_lines if line.pk not in kept_pks]
    ).delete()
    if to_create:
        _create_project_lines(project, group_name, to_create)
