"""Views for the Advances module."""
from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.generic import DetailView, ListView

from apps.core.mixins import PermissionRequiredMixin
from apps.core.utils import PermissionChecker

from .forms import (
    CustomerAdvanceApplicationForm,
    CustomerAdvanceForm,
    CustomerAdvancePostedEditForm,
    SecurityChequeEncashForm,
    SecurityChequeOutwardForm,
    SecurityChequeReturnForm,
    VendorAdvanceApplicationForm,
    VendorAdvanceForm,
)
from .models import (
    CustomerAdvance,
    CustomerAdvanceApplication,
    CustomerAdvanceAttachment,
    SecurityChequeOutward,
    VendorAdvance,
    VendorAdvanceApplication,
    VendorAdvanceAttachment,
)
from django.utils.dateparse import parse_date


def _can(user, module, ptype):
    return user.is_superuser or PermissionChecker.has_permission(user, module, ptype)


def _can_create_customer_advance(user):
    return _can(user, 'crm', 'create') or _can(user, 'crm', 'edit') or _can(user, 'sales', 'edit')


def _process_customer_advance_post(request, customer, redirect_to):
    if not _can_create_customer_advance(request.user):
        messages.error(request, 'Permission denied.')
        return redirect(redirect_to)

    form = CustomerAdvanceForm(request.POST, customer=customer, user=request.user)
    form.customer = customer
    if form.is_valid():
        adv = form.save(commit=False)
        adv.customer = customer
        adv.save()
        for f in (request.FILES.getlist('files') or request.FILES.getlist('file')):
            CustomerAdvanceAttachment.objects.create(
                advance=adv, file=f, filename=f.name, created_by=request.user,
            )
        if request.POST.get('post_now') == '1':
            try:
                adv.post_to_accounting(user=request.user)
                messages.success(
                    request,
                    f'Advance {adv.advance_number} recorded and posted to accounting.',
                )
            except Exception as exc:
                messages.warning(
                    request,
                    f'Advance {adv.advance_number} saved as draft. '
                    f'Post to accounting failed: {exc}',
                )
        else:
            messages.success(request, f'Advance {adv.advance_number} saved as draft.')
        return redirect(redirect_to)

    for field, errs in form.errors.items():
        for e in errs:
            messages.error(request, f'{field}: {e}')
    return redirect(redirect_to)


def _customer_advance_form_initial(customer, project=None, reference=''):
    initial = {'date': date.today()}
    if project:
        initial['project'] = project.pk
    if reference:
        initial['reference'] = reference
    return initial


# ===========================================================================
# MODULE 1 — Customer Advance
# ===========================================================================

@login_required
def customer_advance_tab(request, customer_pk):
    """
    Renders the Advances tab content for a Customer detail page.
    Called via a direct URL that returns a partial snippet OR full page.
    """
    from apps.crm.models import Customer
    customer = get_object_or_404(Customer, pk=customer_pk)

    if not _can(request.user, 'crm', 'view'):
        return render(request, 'advances/_403.html', status=403)

    advances = CustomerAdvance.objects.filter(
        customer=customer, is_active=True
    ).select_related('bank_account', 'journal_entry', 'project').order_by('-date')

    if request.method == 'POST':
        return _process_customer_advance_post(
            request,
            customer,
            redirect_to=reverse('crm:customer_detail', args=[customer_pk]),
        )

    form = CustomerAdvanceForm(
        initial=_customer_advance_form_initial(customer),
        customer=customer,
        user=request.user,
    )
    form.customer = customer
    return render(request, 'advances/_customer_advance_tab.html', {
        'customer': customer,
        'advances': advances,
        'form': form,
        'can_create': _can_create_customer_advance(request.user),
        'can_edit': _can(request.user, 'crm', 'edit'),
        'today': date.today().isoformat(),
    })


@login_required
def customer_advance_invoice_tab(request, invoice_pk):
    """Record customer advances from an invoice detail page."""
    from apps.sales.models import Invoice

    invoice = get_object_or_404(
        Invoice.objects.select_related('customer'),
        pk=invoice_pk,
        is_active=True,
    )

    if not _can(request.user, 'sales', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_list')

    redirect_to = reverse('sales:invoice_detail', args=[invoice_pk])
    if request.method != 'POST':
        return redirect(redirect_to)

    return _process_customer_advance_post(request, invoice.customer, redirect_to=redirect_to)


@login_required
def customer_advance_detail(request, pk):
    advance = get_object_or_404(
        CustomerAdvance.objects.select_related('customer', 'bank_account', 'project', 'journal_entry'),
        pk=pk,
        is_active=True,
    )

    if not _can(request.user, 'crm', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('crm:customer_list')

    applications = advance.applications.select_related('invoice', 'journal_entry')
    app_form = CustomerAdvanceApplicationForm(advance=advance, initial={'date': date.today()})

    return render(request, 'advances/customer_advance_detail.html', {
        'title': f'Customer Advance — {advance.advance_number}',
        'advance': advance,
        'applications': applications,
        'app_form': app_form,
        'can_edit': _can(request.user, 'crm', 'edit'),
        'today': date.today().isoformat(),
    })


@login_required
def customer_advance_receipt_pdf(request, pk):
    """
    Receipt payment voucher PDF/HTML using the same layout as sales invoice_pdf.
    """
    from django.http import HttpResponse
    from django.template.loader import get_template

    advance = get_object_or_404(
        CustomerAdvance.objects.select_related('customer', 'bank_account', 'journal_entry'),
        pk=pk,
        is_active=True,
    )

    if not _can(request.user, 'crm', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('crm:customer_list')

    from apps.core.pdf_branding import (
        compact_pdf_header_for_customer_advance,
        merge_pdf_branding_with_compact_header,
        pdf_media_absolute_url,
        pdf_meta_row,
    )

    def number_to_words(n):
        ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
                'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
                'Seventeen', 'Eighteen', 'Nineteen']
        tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

        if n < 20:
            return ones[n]
        elif n < 100:
            return tens[n // 10] + ('' if n % 10 == 0 else ' ' + ones[n % 10])
        elif n < 1000:
            return ones[n // 100] + ' Hundred' + ('' if n % 100 == 0 else ' and ' + number_to_words(n % 100))
        elif n < 1000000:
            return number_to_words(n // 1000) + ' Thousand' + ('' if n % 1000 == 0 else ' ' + number_to_words(n % 1000))
        elif n < 1000000000:
            return number_to_words(n // 1000000) + ' Million' + ('' if n % 1000000 == 0 else ' ' + number_to_words(n % 1000000))
        return str(n)

    try:
        amount_whole = int(advance.total_amount)
        amount_decimal = int((advance.total_amount - amount_whole) * 100)
        amount_words = number_to_words(amount_whole)
        if amount_decimal > 0:
            amount_words += f' and {amount_decimal}/100'
        amount_words += ' Dirhams Only'
    except (TypeError, ValueError, OverflowError):
        amount_words = ''

    vat_summary = {}
    if advance.vat_amount > 0 and advance.amount > 0:
        rate = float((advance.vat_amount / advance.amount) * 100)
        vat_summary[rate] = {'taxable': float(advance.amount), 'vat': float(advance.vat_amount)}
    elif advance.vat_amount > 0:
        vat_summary[5.0] = {'taxable': float(advance.amount), 'vat': float(advance.vat_amount)}

    if advance.amount > 0 and advance.vat_amount > 0:
        line_vat_rate = (advance.vat_amount / advance.amount) * 100
    else:
        line_vat_rate = Decimal('0')

    output_format = request.GET.get('format', 'html')
    header = compact_pdf_header_for_customer_advance(advance)
    if advance.customer and advance.customer.customer_number:
        header['pdf_header_meta_rows'].append(
            pdf_meta_row('Customer ID', advance.customer.customer_number)
        )

    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'advance': advance,
            'amount_words': amount_words,
            'vat_summary': vat_summary,
            'is_pdf': True,
            'line_vat_rate': line_vat_rate,
        },
        header,
        for_weasyprint=output_format == 'pdf',
    )

    # Receipt voucher: show the company logo as the faint watermark.
    _logo_url = pdf_media_absolute_url(
        request, getattr(context.get('company'), 'logo', None),
        for_weasyprint=output_format == 'pdf',
    )
    if _logo_url:
        context['pdf_show_watermark'] = True
        context['pdf_watermark_url'] = _logo_url
        context['pdf_watermark_page_url'] = _logo_url

    if output_format == 'pdf':
        try:
            from apps.core.pdf_branding import write_weasyprint_pdf

            template = get_template('advances/customer_advance_receipt_pdf.html')
            html_string = template.render(context)
            pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
            response = HttpResponse(pdf, content_type='application/pdf')
            safe_ref = advance.advance_number.replace('/', '-')
            response['Content-Disposition'] = f'inline; filename="Receipt_{safe_ref}.pdf"'
            return response
        except ImportError:
            messages.info(request, 'PDF generation requires WeasyPrint. Showing printable HTML version.')
            return render(request, 'advances/customer_advance_receipt_pdf.html', context)

    return render(request, 'advances/customer_advance_receipt_pdf.html', context)


@login_required
def customer_advance_post(request, pk):
    advance = get_object_or_404(CustomerAdvance, pk=pk, is_active=True)

    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)

    if request.method == 'POST':
        try:
            advance.post_to_accounting(user=request.user)
            messages.success(request, f'Advance {advance.advance_number} posted to accounting.')
        except ValidationError as exc:
            detail = '; '.join(getattr(exc, 'messages', [str(exc)]))
            messages.error(request, f'Error posting: {detail}')
        except Exception as exc:
            messages.error(request, f'Error posting: {exc}')
    return redirect('advances:customer_advance_detail', pk=pk)


@login_required
@require_POST
def customer_advance_clear_cheque(request, pk):
    advance = get_object_or_404(CustomerAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)
    clear_date = parse_date(request.POST.get('clear_date') or '')
    try:
        journal = advance.clear_cheque(clear_date, user=request.user)
        messages.success(request, f'Cheque cleared. Journal: {journal.entry_number}')
    except ValidationError as exc:
        messages.error(request, '; '.join(getattr(exc, 'messages', [str(exc)])))
    except Exception as exc:
        messages.error(request, f'Error clearing cheque: {exc}')
    return redirect('advances:customer_advance_detail', pk=pk)


@login_required
@require_POST
def customer_advance_reverse(request, pk):
    """Reverse a posted customer advance: un-apply all invoice allocations,
    back out VAT, and mark it reversed."""
    advance = get_object_or_404(CustomerAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)
    reason = (request.POST.get('reason') or '').strip()
    try:
        advance.reverse(user=request.user, reason=reason)
        messages.success(
            request,
            f'Advance {advance.advance_number} reversed. Any invoice allocations were '
            f'un-applied and the VAT backed out.',
        )
    except ValidationError as exc:
        messages.error(request, '; '.join(getattr(exc, 'messages', [str(exc)])))
    except Exception as exc:
        messages.error(request, f'Error reversing advance: {exc}')
    return redirect('advances:customer_advance_detail', pk=pk)


@login_required
@require_POST
def customer_advance_attachment_add(request, pk):
    advance = get_object_or_404(CustomerAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)
    files = request.FILES.getlist('files') or request.FILES.getlist('file')
    count = 0
    for f in files:
        CustomerAdvanceAttachment.objects.create(
            advance=advance, file=f, filename=f.name, created_by=request.user,
        )
        count += 1
    if count:
        messages.success(request, f'{count} attachment(s) uploaded.')
    else:
        messages.error(request, 'No file selected.')
    return redirect('advances:customer_advance_detail', pk=pk)


@login_required
@require_POST
def customer_advance_attachment_delete(request, pk, att_pk):
    advance = get_object_or_404(CustomerAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)
    att = get_object_or_404(CustomerAdvanceAttachment, pk=att_pk, advance=advance)
    att.delete()
    messages.success(request, 'Attachment removed.')
    return redirect('advances:customer_advance_detail', pk=pk)


@login_required
def customer_advance_edit(request, pk):
    advance = get_object_or_404(
        CustomerAdvance.objects.select_related('customer', 'bank_account', 'project'),
        pk=pk,
        is_active=True,
    )

    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)

    was_status = advance.status
    is_draft = advance.figures_editable  # full form (amount, VAT, date, account)
    form_class = CustomerAdvanceForm if is_draft else CustomerAdvancePostedEditForm

    if request.method == 'POST':
        form = form_class(
            request.POST,
            instance=advance,
            customer=advance.customer,
            user=request.user,
        )
        if is_draft:
            form.customer = advance.customer
        if form.is_valid():
            adv = form.save(commit=False)
            if is_draft:
                from django.db import transaction
                values = {f: getattr(adv, f) for f in form._meta.fields}
                post_now = was_status == 'posted' or bool(request.POST.get('post_now'))
                try:
                    with transaction.atomic():
                        fresh = CustomerAdvance.objects.select_for_update().get(pk=advance.pk)
                        fresh.reopen_for_edit(request.user)
                        for f, v in values.items():
                            setattr(fresh, f, v)
                        fresh.save()
                        if post_now:
                            fresh.post_to_accounting(user=request.user)
                except ValidationError as exc:
                    messages.error(request, '; '.join(exc.messages))
                    return redirect('advances:customer_advance_edit', pk=pk)
                if was_status == 'posted':
                    messages.success(request, f'Advance {fresh.advance_number} updated — old entry reversed and re-posted with the new figures.')
                elif post_now:
                    messages.success(request, f'Advance {fresh.advance_number} updated and posted.')
                elif was_status == 'reversed':
                    messages.success(request, f'Advance {fresh.advance_number} re-opened as draft with the new figures. Post it to book it.')
                else:
                    messages.success(request, f'Advance {fresh.advance_number} updated.')
            else:
                adv.save(update_fields=['project', 'reference', 'notes', 'updated_at'])
                messages.success(
                    request,
                    f'Advance {adv.advance_number} updated (reference, project, and notes only).',
                )
            return redirect('advances:customer_advance_detail', pk=pk)
    else:
        form = form_class(
            instance=advance,
            customer=advance.customer,
            user=request.user,
        )
        if is_draft:
            form.customer = advance.customer

    return render(request, 'advances/customer_advance_edit.html', {
        'title': f'Edit — {advance.advance_number}',
        'advance': advance,
        'form': form,
        'is_draft': is_draft,
        'was_status': was_status,
        'today': date.today().isoformat(),
    })


@login_required
def customer_advance_apply(request, pk):
    advance = get_object_or_404(CustomerAdvance, pk=pk, is_active=True)

    if not _can(request.user, 'crm', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:customer_advance_detail', pk=pk)

    if request.method == 'POST':
        form = CustomerAdvanceApplicationForm(request.POST, advance=advance)
        if form.is_valid():
            app = form.save(commit=False)
            app.advance = advance
            app.save()
            try:
                app.apply(user=request.user)
                messages.success(
                    request,
                    f'AED {app.amount_applied:,.2f} applied to {app.invoice.invoice_number}.',
                )
            except (ValidationError, Exception) as exc:
                app.delete()
                messages.error(request, f'Error applying: {exc}')
        else:
            for field, errs in form.errors.items():
                for e in errs:
                    messages.error(request, f'{field}: {e}')

    return redirect('advances:customer_advance_detail', pk=pk)


# ===========================================================================
# MODULE 2 — Vendor Advance
# ===========================================================================

@login_required
def vendor_detail(request, pk):
    """
    Vendor detail page (does not exist in purchase app) — created here.
    Includes the Advances tab.
    """
    from apps.purchase.models import Vendor, PurchaseOrder, VendorBill
    vendor = get_object_or_404(Vendor, pk=pk, is_active=True)

    if not _can(request.user, 'purchase', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:vendor_list')

    advances = VendorAdvance.objects.filter(
        vendor=vendor, is_active=True
    ).select_related('bank_account', 'credit_card', 'journal_entry').order_by('-date')

    recent_orders = PurchaseOrder.objects.filter(
        vendor=vendor, is_active=True
    ).order_by('-created_at')[:10]

    recent_bills = VendorBill.objects.filter(
        vendor=vendor, is_active=True
    ).order_by('-created_at')[:10]

    if request.method == 'POST':
        if not _can(request.user, 'purchase', 'create'):
            messages.error(request, 'Permission denied.')
            return redirect('advances:vendor_detail', pk=pk)

        form = VendorAdvanceForm(request.POST)
        if form.is_valid():
            adv = form.save(commit=False)
            adv.vendor = vendor
            adv.save()
            from apps.core.audit import audit_vendor_advance_create
            audit_vendor_advance_create(adv, request.user, request=request)
            for f in (request.FILES.getlist('files') or request.FILES.getlist('file')):
                VendorAdvanceAttachment.objects.create(
                    advance=adv, file=f, filename=f.name, created_by=request.user,
                )
            messages.success(request, f'Advance {adv.advance_number} created.')
            return redirect('advances:vendor_detail', pk=pk)
        else:
            for field, errs in form.errors.items():
                for e in errs:
                    messages.error(request, f'{field}: {e}')
    else:
        form = VendorAdvanceForm(initial={'date': date.today()})

    from apps.core.audit import vendor_audit_history_for_display

    return render(request, 'advances/vendor_detail.html', {
        'title': f'Vendor: {vendor.name}',
        'vendor': vendor,
        'advances': advances,
        'form': form,
        'recent_orders': recent_orders,
        'recent_bills': recent_bills,
        'audit_history': vendor_audit_history_for_display(vendor),
        'can_create': _can(request.user, 'purchase', 'create'),
        'can_edit': _can(request.user, 'purchase', 'edit'),
        'today': date.today().isoformat(),
    })


@login_required
def vendor_soa_print(request, pk):
    """Vendor statement — open bills / pending payables (HTML print or PDF)."""
    from django.http import HttpResponse
    from django.template.loader import get_template
    from django.utils import timezone

    from apps.purchase.models import Vendor
    from apps.core.pdf_branding import (
        compact_pdf_header_context,
        merge_pdf_branding_with_compact_header,
        pdf_meta_row,
        write_weasyprint_pdf,
    )

    from .vendor_soa import build_vendor_soa

    vendor = get_object_or_404(Vendor, pk=pk, is_active=True)

    if not _can(request.user, 'purchase', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:vendor_list')

    output_format = request.GET.get('format', 'html')
    for_weasyprint = output_format == 'pdf'
    generated_at = timezone.localtime()
    soa = build_vendor_soa(vendor)
    summary = soa['soa_summary']

    meta_rows = [
        pdf_meta_row('Statement date', generated_at.strftime('%d/%m/%Y')),
        pdf_meta_row('Pending payment', f"AED {summary['outstanding']:,.2f}"),
        pdf_meta_row('Open bills', str(summary['open_bill_count'])),
        pdf_meta_row('Advance on account', f"AED {summary['advance_balance']:,.2f}"),
        pdf_meta_row('Net payable', f"AED {summary['net_payable']:,.2f}"),
    ]
    if vendor.trn:
        meta_rows.append(pdf_meta_row('Vendor TRN', vendor.trn))

    header = compact_pdf_header_context(
        heading='STATEMENT OF ACCOUNT',
        number=vendor.vendor_number,
        party=vendor,
        to_label='Supplier',
        details_heading='Statement details',
        meta_rows=meta_rows,
    )

    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'vendor': vendor,
            'generated_at': generated_at,
            **soa,
        },
        header,
        for_weasyprint=for_weasyprint,
    )

    template_name = 'advances/vendor_soa_print.html'

    if output_format == 'pdf':
        try:
            import weasyprint  # noqa: F401

            template = get_template(template_name)
            html_string = template.render(context, request=request)
            pdf = write_weasyprint_pdf(html_string, request.build_absolute_uri('/'))
            response = HttpResponse(pdf, content_type='application/pdf')
            safe_ref = vendor.vendor_number.replace('/', '-')
            response['Content-Disposition'] = f'inline; filename="Vendor_SOA_{safe_ref}.pdf"'
            return response
        except ImportError:
            messages.info(request, 'PDF generation requires WeasyPrint. Showing printable HTML version.')
        except Exception as exc:
            messages.error(request, f'Could not generate PDF: {exc}')
            return redirect('advances:vendor_detail', pk=pk)

    return render(request, template_name, context)


@login_required
def vendor_advance_detail(request, pk):
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)

    if not _can(request.user, 'purchase', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:vendor_list')

    applications = advance.applications.select_related('bill', 'journal_entry')
    app_form = VendorAdvanceApplicationForm(advance=advance, initial={'date': date.today()})

    return render(request, 'advances/vendor_advance_detail.html', {
        'title': f'Vendor Advance — {advance.advance_number}',
        'advance': advance,
        'applications': applications,
        'app_form': app_form,
        'can_edit': _can(request.user, 'purchase', 'edit'),
        'today': date.today().isoformat(),
    })


@login_required
@transaction.atomic
def vendor_advance_edit(request, pk):
    """Edit a draft vendor advance. Posted advances are locked to the books."""
    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)

    # Lock the row on save so it cannot be posted while the edit is being written.
    queryset = VendorAdvance.objects.all()
    if request.method == 'POST':
        queryset = queryset.select_for_update()
    advance = get_object_or_404(queryset, pk=pk, is_active=True)

    if not advance.figures_editable:
        messages.error(
            request,
            'This advance is applied to a bill. Reverse it first (this un-applies it), then edit it.',
        )
        return redirect('advances:vendor_advance_detail', pk=pk)

    was_status = advance.status
    if request.method == 'POST':
        form = VendorAdvanceForm(request.POST, instance=advance)
        if form.is_valid():
            adv = form.save(commit=False)
            values = {f: getattr(adv, f) for f in form._meta.fields}
            post_now = was_status == 'posted' or bool(request.POST.get('post_now'))
            try:
                with transaction.atomic():
                    fresh = VendorAdvance.objects.select_for_update().get(pk=advance.pk)
                    fresh.reopen_for_edit(request.user)
                    for f, v in values.items():
                        setattr(fresh, f, v)
                    fresh.save()
                    if post_now:
                        fresh.post_to_accounting(user=request.user)
            except ValidationError as exc:
                messages.error(request, '; '.join(exc.messages))
                return redirect('advances:vendor_advance_edit', pk=pk)
            from apps.core.audit import audit_vendor_advance_update
            audit_vendor_advance_update(fresh, request.user, request=request)
            if was_status == 'posted':
                messages.success(request, f'Advance {fresh.advance_number} updated — old entry reversed and re-posted with the new figures.')
            elif post_now:
                messages.success(request, f'Advance {fresh.advance_number} updated and posted.')
            elif was_status == 'reversed':
                messages.success(request, f'Advance {fresh.advance_number} re-opened as draft with the new figures. Post it to book it.')
            else:
                messages.success(request, f'Advance {fresh.advance_number} updated.')
            return redirect('advances:vendor_advance_detail', pk=pk)
    else:
        form = VendorAdvanceForm(instance=advance)

    return render(request, 'advances/vendor_advance_edit.html', {
        'title': f'Edit — {advance.advance_number}',
        'advance': advance,
        'form': form,
        'was_status': was_status,
    })


@login_required
def vendor_advance_post(request, pk):
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)

    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)

    if request.method == 'POST':
        try:
            advance.post_to_accounting(user=request.user)
            advance.refresh_from_db()
            from apps.core.audit import audit_vendor_advance_post
            audit_vendor_advance_post(advance, request.user, request=request)
            messages.success(request, f'Advance {advance.advance_number} posted to accounting.')
        except (ValidationError, Exception) as exc:
            messages.error(request, f'Error posting: {exc}')
    return redirect('advances:vendor_advance_detail', pk=pk)


@login_required
@require_POST
def vendor_advance_clear_cheque(request, pk):
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)
    clear_date = parse_date(request.POST.get('clear_date') or '')
    try:
        journal = advance.clear_cheque(clear_date, user=request.user)
        messages.success(request, f'Cheque cleared. Journal: {journal.entry_number}')
    except ValidationError as exc:
        messages.error(request, '; '.join(getattr(exc, 'messages', [str(exc)])))
    except Exception as exc:
        messages.error(request, f'Error clearing cheque: {exc}')
    return redirect('advances:vendor_advance_detail', pk=pk)


@login_required
@require_POST
def vendor_advance_reverse(request, pk):
    """Reverse a posted vendor advance: un-apply all bill allocations,
    back out input VAT, and mark it reversed."""
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)
    reason = (request.POST.get('reason') or '').strip()
    try:
        advance.reverse(user=request.user, reason=reason)
        advance.refresh_from_db()
        from apps.core.audit import audit_vendor_advance_reverse
        audit_vendor_advance_reverse(advance, request.user, reason=reason, request=request)
        messages.success(
            request,
            f'Advance {advance.advance_number} reversed. Any bill allocations were '
            f'un-applied and the input VAT backed out.',
        )
    except ValidationError as exc:
        messages.error(request, '; '.join(getattr(exc, 'messages', [str(exc)])))
    except Exception as exc:
        messages.error(request, f'Error reversing advance: {exc}')
    return redirect('advances:vendor_advance_detail', pk=pk)


@login_required
@require_POST
def vendor_advance_attachment_add(request, pk):
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)
    files = request.FILES.getlist('files') or request.FILES.getlist('file')
    count = 0
    for f in files:
        VendorAdvanceAttachment.objects.create(
            advance=advance, file=f, filename=f.name, created_by=request.user,
        )
        count += 1
    if count:
        messages.success(request, f'{count} attachment(s) uploaded.')
    else:
        messages.error(request, 'No file selected.')
    return redirect('advances:vendor_advance_detail', pk=pk)


@login_required
@require_POST
def vendor_advance_attachment_delete(request, pk, att_pk):
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)
    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)
    att = get_object_or_404(VendorAdvanceAttachment, pk=att_pk, advance=advance)
    att.delete()
    messages.success(request, 'Attachment removed.')
    return redirect('advances:vendor_advance_detail', pk=pk)


@login_required
def vendor_advance_apply(request, pk):
    advance = get_object_or_404(VendorAdvance, pk=pk, is_active=True)

    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:vendor_advance_detail', pk=pk)

    if request.method == 'POST':
        form = VendorAdvanceApplicationForm(request.POST, advance=advance)
        if form.is_valid():
            app = form.save(commit=False)
            app.advance = advance
            app.save()
            try:
                app.apply(user=request.user)
                messages.success(
                    request,
                    f'AED {app.amount_applied:,.2f} applied to {app.bill.bill_number}.',
                )
            except (ValidationError, Exception) as exc:
                app.delete()
                messages.error(request, f'Error applying: {exc}')
        else:
            for field, errs in form.errors.items():
                for e in errs:
                    messages.error(request, f'{field}: {e}')

    return redirect('advances:vendor_advance_detail', pk=pk)


# ===========================================================================
# MODULE 3 — Security Cheque Outward
# ===========================================================================

class SecurityChequeListView(PermissionRequiredMixin, ListView):
    model = SecurityChequeOutward
    template_name = 'advances/security_cheque_list.html'
    context_object_name = 'cheques'
    module_name = 'finance'
    permission_type = 'view'
    paginate_by = 30

    def get_queryset(self):
        qs = SecurityChequeOutward.objects.filter(is_active=True)
        status = self.request.GET.get('status')
        if status:
            qs = qs.filter(status=status)
        q = self.request.GET.get('q')
        if q:
            qs = qs.filter(
                party_name__icontains=q
            ) | SecurityChequeOutward.objects.filter(
                cheque_number__icontains=q, is_active=True
            )
            qs = qs.distinct()
        return qs.order_by('-issued_date')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['title'] = 'Outgoing Cheques'
        ctx['status_choices'] = SecurityChequeOutward.STATUS_CHOICES
        ctx['can_create'] = _can(self.request.user, 'finance', 'create')
        ctx['can_edit'] = _can(self.request.user, 'finance', 'edit')
        ctx['selected_status'] = self.request.GET.get('status', '')
        ctx['q'] = self.request.GET.get('q', '')
        # Summary
        all_active = SecurityChequeOutward.objects.filter(is_active=True)
        ctx['total_issued'] = all_active.filter(status='issued').count()
        ctx['total_encashed'] = all_active.filter(status='encashed').count()
        ctx['total_returned'] = all_active.filter(status='returned').count()
        from django.db.models import Sum
        ctx['issued_amount'] = all_active.filter(status='issued').aggregate(
            t=Sum('amount')
        )['t'] or Decimal('0.00')
        return ctx


@login_required
def security_cheque_create(request):
    if not _can(request.user, 'finance', 'create'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:security_cheque_list')

    if request.method == 'POST':
        form = SecurityChequeOutwardForm(request.POST)
        if form.is_valid():
            cheque = form.save(commit=False)
            # Auto-populate party_name from selected vendor
            if cheque.vendor:
                cheque.party_name = cheque.vendor.name
            cheque.save()
            try:
                cheque.post_issue_journal(user=request.user)
                messages.success(
                    request,
                    f'Security cheque {cheque.cheque_number} created and journal posted.'
                )
            except (ValidationError, Exception) as exc:
                messages.warning(
                    request,
                    f'Cheque saved but journal error: {exc}',
                )
            return redirect('advances:security_cheque_detail', pk=cheque.pk)
        else:
            for field, errs in form.errors.items():
                for e in errs:
                    messages.error(request, f'{field}: {e}')
    else:
        form = SecurityChequeOutwardForm(initial={
            'issued_date': date.today(),
            'cheque_date': date.today(),
        })

    return render(request, 'advances/security_cheque_form.html', {
        'title': 'New Security Cheque Outward',
        'form': form,
    })


@login_required
def security_cheque_detail(request, pk):
    cheque = get_object_or_404(SecurityChequeOutward, pk=pk, is_active=True)

    if not _can(request.user, 'finance', 'view'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:security_cheque_list')

    encash_form = SecurityChequeEncashForm(initial={'encash_date': date.today()})
    return_form = SecurityChequeReturnForm(initial={'return_date': date.today()})

    return render(request, 'advances/security_cheque_detail.html', {
        'title': f'Security Cheque — {cheque.cheque_number}',
        'cheque': cheque,
        'encash_form': encash_form,
        'return_form': return_form,
        'can_edit': _can(request.user, 'finance', 'edit'),
    })


@login_required
def security_cheque_encash(request, pk):
    cheque = get_object_or_404(SecurityChequeOutward, pk=pk, is_active=True)

    if not _can(request.user, 'finance', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:security_cheque_detail', pk=pk)

    if request.method == 'POST':
        form = SecurityChequeEncashForm(request.POST)
        if form.is_valid():
            bank_account = form.cleaned_data['bank_account']
            encash_date = form.cleaned_data['encash_date']
            try:
                cheque.post_encash_journal(
                    bank_account=bank_account,
                    encash_date=encash_date,
                    user=request.user,
                )
                messages.success(
                    request,
                    f'Cheque {cheque.cheque_number} marked as encashed and journal posted.'
                )
            except (ValidationError, Exception) as exc:
                messages.error(request, f'Error: {exc}')
        else:
            for field, errs in form.errors.items():
                for e in errs:
                    messages.error(request, f'{field}: {e}')

    return redirect('advances:security_cheque_detail', pk=pk)


@login_required
def security_cheque_return(request, pk):
    cheque = get_object_or_404(SecurityChequeOutward, pk=pk, is_active=True)

    if not _can(request.user, 'finance', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('advances:security_cheque_detail', pk=pk)

    if request.method == 'POST':
        form = SecurityChequeReturnForm(request.POST)
        if form.is_valid():
            return_date = form.cleaned_data['return_date']
            try:
                cheque.post_return_journal(return_date=return_date, user=request.user)
                messages.success(
                    request,
                    f'Cheque {cheque.cheque_number} marked as returned and journal posted.'
                )
            except (ValidationError, Exception) as exc:
                messages.error(request, f'Error: {exc}')
        else:
            for field, errs in form.errors.items():
                for e in errs:
                    messages.error(request, f'{field}: {e}')

    return redirect('advances:security_cheque_detail', pk=pk)


@login_required
def customer_advance_vat_api(request):
    """
    Quick JSON endpoint: given an entered amount and whether it is VAT-inclusive,
    return net, VAT (5%) and total. Called from the advance forms via JavaScript.

    exclusive (inclusive != '1'): entered amount is net; vat = 5% of net.
    inclusive (inclusive == '1'): entered amount is gross; net/vat back-calculated.
    """
    from .models import split_amount_vat

    try:
        entered = Decimal(str(request.GET.get('amount', '0')))
        inclusive = request.GET.get('inclusive') in ('1', 'true', 'True', 'on')
        net, vat = split_amount_vat(entered, inclusive)
        total = (net + vat).quantize(Decimal('0.01'))
        return JsonResponse({'net': str(net), 'vat': str(vat), 'total': str(total)})
    except Exception:
        return JsonResponse({'net': '0.00', 'vat': '0.00', 'total': '0.00'})


# ===========================================================================
# Available advances for invoice / bill create screens (AJAX)
# ===========================================================================

@login_required
def available_customer_advances_api(request, customer_pk):
    """Posted customer advances with a balance, for the invoice create screen."""
    from apps.crm.models import Customer
    from .pending import available_customer_advances

    if not _can(request.user, 'sales', 'view'):
        return JsonResponse({'advances': []}, status=403)
    customer = Customer.objects.filter(pk=customer_pk).first()
    return JsonResponse({'advances': available_customer_advances(customer)})


@login_required
def available_vendor_advances_api(request, vendor_pk):
    """Posted vendor advances with a balance, for the bill create screen."""
    from apps.purchase.models import Vendor
    from .pending import available_vendor_advances

    if not _can(request.user, 'purchase', 'view'):
        return JsonResponse({'advances': []}, status=403)
    vendor = Vendor.objects.filter(pk=vendor_pk).first()
    return JsonResponse({'advances': available_vendor_advances(vendor)})


# ===========================================================================
# Apply an advance to a specific bill / invoice, from the document overview
# ===========================================================================

@login_required
@require_POST
def apply_advance_to_invoice(request, invoice_pk):
    """Apply a chosen posted customer advance to this invoice (VAT-safe)."""
    from decimal import Decimal
    from datetime import date as _date
    from apps.sales.models import Invoice

    invoice = get_object_or_404(Invoice, pk=invoice_pk)
    if not _can(request.user, 'sales', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('sales:invoice_detail', pk=invoice_pk)

    advance = CustomerAdvance.objects.filter(
        pk=request.POST.get('advance_id'), customer_id=invoice.customer_id,
        status='posted', is_active=True,
    ).first()
    if not advance:
        messages.error(request, 'Select a valid posted advance for this customer.')
        return redirect('sales:invoice_detail', pk=invoice_pk)

    try:
        net = Decimal(str(request.POST.get('amount') or '0')).quantize(Decimal('0.01'))
    except Exception:
        net = Decimal('0.00')
    bal = advance.balance
    if net <= 0 or net > bal:
        net = bal
    # Cap so the gross (net + proportional VAT) never exceeds the balance due.
    inv_balance = (invoice.total_amount - invoice.paid_amount).quantize(Decimal('0.01'))
    max_net = advance.max_net_for_gross(inv_balance)
    if net > max_net:
        net = max_net
    if net <= 0:
        messages.error(request, 'Nothing to apply — the invoice has no balance due.')
        return redirect('sales:invoice_detail', pk=invoice_pk)

    app = CustomerAdvanceApplication.objects.create(
        advance=advance, invoice=invoice, date=_date.today(),
        amount_applied=net, notes='Applied from invoice overview.',
    )
    try:
        app.apply(user=request.user)
        messages.success(
            request,
            f'Advance {advance.advance_number}: AED {net:,.2f} applied to {invoice.invoice_number}.',
        )
    except (ValidationError, Exception) as exc:
        app.delete()
        messages.error(request, f'Could not apply advance: {exc}')
    return redirect('sales:invoice_detail', pk=invoice_pk)


@login_required
@require_POST
def apply_advance_to_bill(request, bill_pk):
    """Apply a chosen posted vendor advance to this bill (no VAT on vendor advances)."""
    from decimal import Decimal
    from datetime import date as _date
    from apps.purchase.models import VendorBill

    bill = get_object_or_404(VendorBill, pk=bill_pk)
    if not _can(request.user, 'purchase', 'edit'):
        messages.error(request, 'Permission denied.')
        return redirect('purchase:bill_detail', pk=bill_pk)

    advance = VendorAdvance.objects.filter(
        pk=request.POST.get('advance_id'), vendor_id=bill.vendor_id,
        status='posted', is_active=True,
    ).first()
    if not advance:
        messages.error(request, 'Select a valid posted advance for this vendor.')
        return redirect('purchase:bill_detail', pk=bill_pk)

    try:
        amt = Decimal(str(request.POST.get('amount') or '0')).quantize(Decimal('0.01'))
    except Exception:
        amt = Decimal('0.00')
    bal = advance.balance
    if amt <= 0 or amt > bal:
        amt = bal
    bill_balance = (bill.total_amount - bill.paid_amount).quantize(Decimal('0.01'))
    max_net = advance.max_net_for_gross(bill_balance)
    if amt > max_net:
        amt = max_net
    if amt <= 0:
        messages.error(request, 'Nothing to apply — the bill has no balance due.')
        return redirect('purchase:bill_detail', pk=bill_pk)

    app = VendorAdvanceApplication.objects.create(
        advance=advance, bill=bill, date=_date.today(),
        amount_applied=amt, notes='Applied from bill overview.',
    )
    try:
        app.apply(user=request.user)
        messages.success(
            request,
            f'Advance {advance.advance_number}: AED {amt:,.2f} applied to {bill.bill_number}.',
        )
    except (ValidationError, Exception) as exc:
        app.delete()
        messages.error(request, f'Could not apply advance: {exc}')
    return redirect('purchase:bill_detail', pk=bill_pk)
