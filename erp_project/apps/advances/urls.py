from django.urls import path
from . import views

app_name = 'advances'

urlpatterns = [
    # -----------------------------------------------------------------------
    # Customer Advance
    # -----------------------------------------------------------------------
    # Advance tab data for a customer — POST creates, GET used by detail template
    path(
        'customer-advances/for/<int:customer_pk>/',
        views.customer_advance_tab,
        name='customer_advance_tab',
    ),
    path(
        'customer-advances/from-invoice/<int:invoice_pk>/',
        views.customer_advance_invoice_tab,
        name='customer_advance_invoice_tab',
    ),
    path(
        'customer-advances/<int:pk>/',
        views.customer_advance_detail,
        name='customer_advance_detail',
    ),
    path(
        'customer-advances/<int:pk>/edit/',
        views.customer_advance_edit,
        name='customer_advance_edit',
    ),
    path(
        'customer-advances/<int:pk>/post/',
        views.customer_advance_post,
        name='customer_advance_post',
    ),
    path(
        'customer-advances/<int:pk>/apply/',
        views.customer_advance_apply,
        name='customer_advance_apply',
    ),
    path(
        'customer-advances/<int:pk>/reverse/',
        views.customer_advance_reverse,
        name='customer_advance_reverse',
    ),
    path(
        'customer-advances/<int:pk>/clear-cheque/',
        views.customer_advance_clear_cheque,
        name='customer_advance_clear_cheque',
    ),
    path(
        'customer-advances/<int:pk>/attachments/add/',
        views.customer_advance_attachment_add,
        name='customer_advance_attachment_add',
    ),
    path(
        'customer-advances/<int:pk>/attachments/<int:att_pk>/delete/',
        views.customer_advance_attachment_delete,
        name='customer_advance_attachment_delete',
    ),
    path(
        'customer-advances/<int:pk>/receipt/',
        views.customer_advance_receipt_pdf,
        name='customer_advance_receipt_pdf',
    ),

    # -----------------------------------------------------------------------
    # Vendor Detail + Vendor Advance
    # -----------------------------------------------------------------------
    path(
        'vendors/<int:pk>/',
        views.vendor_detail,
        name='vendor_detail',
    ),
    path(
        'vendors/<int:pk>/soa/',
        views.vendor_soa_print,
        name='vendor_soa_print',
    ),
    path(
        'vendor-advances/<int:pk>/',
        views.vendor_advance_detail,
        name='vendor_advance_detail',
    ),
    path(
        'vendor-advances/<int:pk>/edit/',
        views.vendor_advance_edit,
        name='vendor_advance_edit',
    ),
    path(
        'vendor-advances/<int:pk>/post/',
        views.vendor_advance_post,
        name='vendor_advance_post',
    ),
    path(
        'vendor-advances/<int:pk>/apply/',
        views.vendor_advance_apply,
        name='vendor_advance_apply',
    ),
    path(
        'vendor-advances/<int:pk>/reverse/',
        views.vendor_advance_reverse,
        name='vendor_advance_reverse',
    ),
    path(
        'vendor-advances/<int:pk>/clear-cheque/',
        views.vendor_advance_clear_cheque,
        name='vendor_advance_clear_cheque',
    ),
    path(
        'vendor-advances/<int:pk>/attachments/add/',
        views.vendor_advance_attachment_add,
        name='vendor_advance_attachment_add',
    ),
    path(
        'vendor-advances/<int:pk>/attachments/<int:att_pk>/delete/',
        views.vendor_advance_attachment_delete,
        name='vendor_advance_attachment_delete',
    ),

    # -----------------------------------------------------------------------
    # Security Cheques Outward
    # -----------------------------------------------------------------------
    path(
        'security-cheques/',
        views.SecurityChequeListView.as_view(),
        name='security_cheque_list',
    ),
    path(
        'security-cheques/create/',
        views.security_cheque_create,
        name='security_cheque_create',
    ),
    path(
        'security-cheques/<int:pk>/',
        views.security_cheque_detail,
        name='security_cheque_detail',
    ),
    path(
        'security-cheques/<int:pk>/encash/',
        views.security_cheque_encash,
        name='security_cheque_encash',
    ),
    path(
        'security-cheques/<int:pk>/return/',
        views.security_cheque_return,
        name='security_cheque_return',
    ),

    # -----------------------------------------------------------------------
    # API helpers
    # -----------------------------------------------------------------------
    path(
        'api/customer/<int:customer_pk>/available/',
        views.available_customer_advances_api,
        name='available_customer_advances',
    ),
    path(
        'api/vendor/<int:vendor_pk>/available/',
        views.available_vendor_advances_api,
        name='available_vendor_advances',
    ),
    path(
        'apply-to-invoice/<int:invoice_pk>/',
        views.apply_advance_to_invoice,
        name='apply_advance_to_invoice',
    ),
    path(
        'apply-to-bill/<int:bill_pk>/',
        views.apply_advance_to_bill,
        name='apply_advance_to_bill',
    ),
    path('api/vat-calc/', views.customer_advance_vat_api, name='vat_calc'),
]
