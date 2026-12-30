"""Shared rules for item quantities (qty on documents, stock moves, deliveries).

Quantities are decimals for every unit of measure (metre, kg, litre, …) unless
the unit is listed in ``settings.INVENTORY_WHOLE_QUANTITY_UNITS``. Serial-tracked
items are always whole (one model number per unit).

Input is never silently rounded: a value with more decimals than the qty
columns store is rejected with a validation error instead.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError

# Every qty column is DecimalField(decimal_places=2); keep these in step with it.
QTY_DECIMAL_PLACES = 2
QTY_QUANTUM = Decimal(1).scaleb(-QTY_DECIMAL_PLACES)  # Decimal('0.01')
QTY_STEP = str(QTY_QUANTUM)  # HTML <input step>
QTY_MIN = str(QTY_QUANTUM)  # smallest positive qty


def whole_quantity_units() -> frozenset:
    """Units (lower-case) that must be entered as whole numbers. Empty = decimals everywhere."""
    raw = getattr(settings, 'INVENTORY_WHOLE_QUANTITY_UNITS', ()) or ()
    if isinstance(raw, str):
        raw = raw.split(',')
    return frozenset(u.strip().lower() for u in raw if u and u.strip())


def quantize_qty(qty) -> Decimal:
    """Round a *computed* qty to storage precision (not for user input)."""
    qty = qty if isinstance(qty, Decimal) else Decimal(str(qty or 0))
    return qty.quantize(QTY_QUANTUM, rounding=ROUND_HALF_UP)


def parse_quantity(raw, *, label='Quantity', allow_zero=False, whole=False) -> Decimal:
    """
    Parse a user-entered qty exactly. Raises ValidationError instead of rounding:
    not a number, too many decimals, <= 0 (or < 0 with allow_zero), or a
    fraction when ``whole`` is required.
    """
    if isinstance(raw, Decimal):
        qty = raw
    else:
        s = '' if raw is None else str(raw).strip().replace(',', '')
        if not s:
            if allow_zero:
                return Decimal('0')
            raise ValidationError(f'{label}: enter a quantity.')
        try:
            qty = Decimal(s)
        except (InvalidOperation, ValueError, TypeError):
            raise ValidationError(f'{label}: enter a valid number.') from None
    if not qty.is_finite():
        raise ValidationError(f'{label}: enter a valid number.')
    if qty != qty.quantize(QTY_QUANTUM, rounding=ROUND_HALF_UP):
        raise ValidationError(
            f'{label}: use at most {QTY_DECIMAL_PLACES} decimal places (e.g. 1.5 or 0.75).'
        )
    if qty < 0 or (qty == 0 and not allow_zero):
        raise ValidationError(f'{label}: quantity must be greater than zero.')
    if whole and qty != qty.to_integral_value():
        raise ValidationError(f'{label}: enter a whole number for this item.')
    return qty.quantize(QTY_QUANTUM)


def check_whole_quantity(form, cleaned, item_field='inventory_item', qty_field='quantity'):
    """Form helper: add an error (never round) when a whole-unit item gets a fractional qty."""
    item = cleaned.get(item_field)
    qty = cleaned.get(qty_field)
    if item is None or qty is None or cleaned.get('DELETE'):
        return
    if item.requires_whole_quantity() and qty != qty.to_integral_value():
        form.add_error(
            qty_field,
            f'{item.name} is counted in whole units ({item.unit or "pcs"}). Enter a whole number.',
        )
