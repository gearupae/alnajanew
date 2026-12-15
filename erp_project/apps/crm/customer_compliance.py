"""B2B customer TRN / trade document checks for sales follow-on actions."""
from __future__ import annotations


def customer_is_b2b(customer) -> bool:
    if not customer:
        return False
    return (getattr(customer, 'business_segment', None) or '').strip().lower() == 'b2b'


def customer_is_b2c(customer) -> bool:
    """No business type set counts as B2C (the edit form defaults to it too)."""
    if not customer:
        return False
    return (getattr(customer, 'business_segment', None) or '').strip().lower() in ('', 'b2c')


def b2b_compliance_missing_labels(customer) -> list[str]:
    """Human-readable list of missing B2B compliance items (empty if OK or not B2B)."""
    if not customer or not customer_is_b2b(customer):
        return []
    missing = []
    if not (getattr(customer, 'trn', None) or '').strip():
        missing.append('VAT (TRN) number')
    if not (getattr(customer, 'trade_license_number', None) or '').strip():
        missing.append('Trade license number')
    if not _file_uploaded(getattr(customer, 'trn_document', None)):
        missing.append('TRN document')
    if not _file_uploaded(getattr(customer, 'trade_license_document', None)):
        missing.append('Trade license document')
    return missing


def customer_b2b_required_missing(
    *,
    business_segment,
    email='',
    phone='',
) -> list[tuple[str, str]]:
    """(field_name, label) pairs missing for B2B accounts."""
    if (business_segment or '').strip().lower() != 'b2b':
        return []
    missing: list[tuple[str, str]] = []
    if not (phone or '').strip():
        missing.append(('phone', 'Contact'))
    return missing


def customer_contact_missing_labels(*, email, phone, customer_type=None, business_segment='') -> list[str]:
    """Deprecated helper — use customer_b2b_required_missing."""
    return [label for _field, label in customer_b2b_required_missing(
        business_segment=business_segment,
        email=email,
        phone=phone,
    ) if label in ('Email', 'Contact')]


def project_conversion_compliance_missing_labels(customer) -> list[str]:
    """
    Required before a customer goes on a new project or invoice.
    B2C (or no business type) is exempt. Everyone else needs TRN + TRN document; B2B also needs
    trade license details.
    """
    if not customer:
        return ['Customer record']
    if customer_is_b2c(customer):
        return []
    missing = []
    if not (getattr(customer, 'trn', None) or '').strip():
        missing.append('VAT (TRN) number')
    if not _file_uploaded(getattr(customer, 'trn_document', None)):
        missing.append('TRN document')
    if customer_is_b2b(customer):
        if not (getattr(customer, 'trade_license_number', None) or '').strip():
            missing.append('Trade license number')
        if not _file_uploaded(getattr(customer, 'trade_license_document', None)):
            missing.append('Trade license document')
    return missing


def customer_documents_block_message(customer) -> str:
    """
    Error text when a customer may not be put on a new project or invoice because
    required documents are missing. Empty when the customer is fine to use.
    """
    missing = project_conversion_compliance_missing_labels(customer)
    if not missing:
        return ''
    return (
        f'{customer.picker_option_label} cannot be added to a project or invoice. '
        f'Missing: {", ".join(missing)}. Add them on the customer record first.'
    )


def b2b_has_compliance_for_project_conversion(customer) -> bool:
    """True when customer has everything required to convert a quotation to a project."""
    return len(project_conversion_compliance_missing_labels(customer)) == 0


def customer_requires_activation_documents(customer) -> bool:
    """Leads may stay active while documents are collected; customers may not."""
    return (getattr(customer, 'customer_type', None) or '').strip() == 'customer'


def customer_vat_documentation_missing_labels(customer) -> list[str]:
    missing = []
    if not (getattr(customer, 'trn', None) or '').strip():
        missing.append('VAT (TRN) number')
    if not _file_uploaded(getattr(customer, 'trn_document', None)):
        missing.append('TRN document')
    return missing


def customer_activation_blocking_labels(customer) -> list[str]:
    """
    Required before turning a CRM *customer* on (is_active / status Active).
    B2C (or no business type) is exempt. Everyone else needs VAT number + TRN certificate; B2B also needs
    trade license fields. Lead records are not blocked (prospecting).
    """
    if not customer or not customer_requires_activation_documents(customer):
        return []
    if customer_is_b2c(customer):
        return []
    missing = list(customer_vat_documentation_missing_labels(customer))
    if customer_is_b2b(customer):
        if not (getattr(customer, 'trade_license_number', None) or '').strip():
            missing.append('Trade license number')
        if not _file_uploaded(getattr(customer, 'trade_license_document', None)):
            missing.append('Trade license document')
    return missing


def deactivate_customers_missing_activation_compliance(queryset=None):
    """Set status inactive when active customers are missing required documents."""
    from .models import Customer

    qs = queryset if queryset is not None else Customer.objects.all()
    qs = qs.filter(is_active=True).exclude(status='inactive')
    deactivated = 0
    for customer in qs.iterator():
        if not customer_activation_blocking_labels(customer):
            continue
        apply_status_activation_sync(customer, status='inactive')
        customer.save(update_fields=['status', 'is_active', 'updated_at'])
        deactivated += 1
    return deactivated


def customer_is_selectable_for_projects(customer) -> bool:
    """Customers available on projects, estimates pickers, etc."""
    if not customer or not customer.is_active:
        return False
    if (getattr(customer, 'status', None) or 'active') == 'inactive':
        return False
    if customer_activation_blocking_labels(customer):
        return False
    return True


def customer_activation_compliance_ok(customer) -> bool:
    """True when an active B2B account has required documents (B2C always OK)."""
    return len(customer_activation_blocking_labels(customer)) == 0


def activation_blocking_labels_from_form(cleaned_data, instance, data) -> list[str]:
    """Evaluate B2B activation requirements from a CustomerForm clean() payload."""
    seg = (cleaned_data.get('business_segment') or getattr(instance, 'business_segment', '') or '').strip()
    if seg.lower() != 'b2b':
        return []

    class _Snap:
        pass

    snap = _Snap()
    snap.customer_type = (
        cleaned_data.get('customer_type')
        or getattr(instance, 'customer_type', None)
        or 'lead'
    )
    snap.business_segment = seg
    snap.trn = (cleaned_data.get('trn') or '').strip()
    snap.trade_license_number = (cleaned_data.get('trade_license_number') or '').strip()
    trn_cleared = data.get('trn_document-clear') in ('on', 'true', '1')
    tl_cleared = data.get('trade_license_document-clear') in ('on', 'true', '1')
    snap.trn_document = None if trn_cleared else (cleaned_data.get('trn_document') or getattr(instance, 'trn_document', None))
    snap.trade_license_document = None if tl_cleared else (
        cleaned_data.get('trade_license_document') or getattr(instance, 'trade_license_document', None)
    )
    return customer_activation_blocking_labels(snap)


def apply_status_activation_sync(customer, *, status: str | None = None, is_active: bool | None = None) -> None:
    """Keep Customer.status and Customer.is_active aligned."""
    if status is not None:
        customer.status = status
        if status == 'inactive':
            customer.is_active = False
        elif status in ('active', 'prospect'):
            customer.is_active = True
    if is_active is not None:
        customer.is_active = is_active
        if is_active:
            if customer.status == 'inactive':
                customer.status = 'active'
        elif customer.status == 'active':
            customer.status = 'inactive'


def b2b_compliance_warning_message(customer) -> str:
    missing = b2b_compliance_missing_labels(customer)
    if not missing:
        return ''
    items = ', '.join(missing)
    return (
        f'This B2B customer is missing: {items}. '
        'Please add them under CRM → Customers before converting this quotation to a project. '
        'The quotation was marked won.'
    )


def _file_uploaded(field) -> bool:
    try:
        return bool(field and field.name)
    except Exception:
        return False
