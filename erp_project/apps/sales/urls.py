"""
Sales URL configuration.
"""
from django.urls import path
from django.views.generic import RedirectView

from . import views
from . import credit_note_views

app_name = 'sales'

urlpatterns = [
    path('', RedirectView.as_view(pattern_name='sales:estimate_list', permanent=False)),
    # Estimates (formerly quotations)
    path('estimates/', views.EstimateListView.as_view(), name='estimate_list'),
    path('estimates/items/sample.csv', views.estimate_items_sample_csv, name='estimate_items_sample_csv'),
    path('estimates/create/', views.EstimateCreateView.as_view(), name='estimate_create'),
    path('estimates/<int:pk>/', views.EstimateDetailView.as_view(), name='estimate_detail'),
    path('estimates/<int:pk>/edit/', views.EstimateUpdateView.as_view(), name='estimate_edit'),
    path('estimates/<int:pk>/approve-edit/', views.estimate_approve_edit, name='estimate_approve_edit'),
    path('estimates/<int:pk>/reject-edit/', views.estimate_reject_edit, name='estimate_reject_edit'),
    path('estimates/<int:pk>/duplicate/', views.estimate_duplicate, name='estimate_duplicate'),
    path('estimates/<int:pk>/delete/', views.estimate_delete, name='estimate_delete'),
    path('estimates/<int:pk>/convert/', views.estimate_convert_to_invoice, name='estimate_convert'),
    path('estimates/<int:pk>/convert-project/', views.estimate_convert_to_project, name='estimate_convert_project'),
    path('estimates/<int:pk>/status/<str:status>/', views.estimate_update_status, name='estimate_status'),
    path('estimates/<int:pk>/request-revision/', views.estimate_request_revision, name='estimate_request_revision'),
    path('estimates/<int:pk>/cancel-revision/', views.estimate_cancel_revision, name='estimate_cancel_revision'),
    path('estimates/<int:pk>/set-status/', views.estimate_set_status, name='estimate_set_status'),
    path('estimates/<int:pk>/pdf/download/', views.estimate_pdf_download, name='estimate_pdf_download'),
    path('estimates/<int:pk>/pdf/', views.estimate_pdf, name='estimate_pdf'),
    path(
        'estimates/<int:pk>/revisions/<int:snapshot_id>/',
        views.estimate_revision_detail,
        name='estimate_revision_detail',
    ),
    path(
        'estimates/<int:pk>/revisions/<int:snapshot_id>/pdf/',
        views.estimate_revision_pdf,
        name='estimate_revision_pdf',
    ),
    path('estimates/<int:pk>/pdf/proforma/', views.estimate_proforma_pdf, name='estimate_proforma_pdf'),
    path('estimates/<int:pk>/proforma/create/', views.estimate_proforma_create, name='estimate_proforma_create'),
    path(
        'estimates/<int:pk>/proforma/<int:proforma_pk>/pdf/',
        views.estimate_proforma_invoice_pdf,
        name='estimate_proforma_invoice_pdf',
    ),
    path(
        'estimates/<int:pk>/proforma/<int:proforma_pk>/edit/',
        views.estimate_proforma_edit,
        name='estimate_proforma_edit',
    ),
    path('estimates/<int:pk>/send-email/', views.estimate_send_email, name='estimate_send_email'),
    path('api/inventory-item/<int:pk>/', views.inventory_item_json, name='inventory_item_json'),

    # Legacy /quotations/ URLs → estimates (permanent redirect)
    path('quotations/', RedirectView.as_view(pattern_name='sales:estimate_list', permanent=True)),
    path('quotations/create/', RedirectView.as_view(pattern_name='sales:estimate_create', permanent=True)),
    path('quotations/<int:pk>/', RedirectView.as_view(pattern_name='sales:estimate_detail', permanent=True)),
    path('quotations/<int:pk>/edit/', RedirectView.as_view(pattern_name='sales:estimate_edit', permanent=True)),
    path('quotations/<int:pk>/delete/', RedirectView.as_view(pattern_name='sales:estimate_delete', permanent=True)),
    path('quotations/<int:pk>/convert/', RedirectView.as_view(pattern_name='sales:estimate_convert', permanent=True)),
    path('quotations/<int:pk>/status/<str:status>/', RedirectView.as_view(pattern_name='sales:estimate_status', permanent=True)),
    path('quotations/<int:pk>/pdf/', RedirectView.as_view(pattern_name='sales:estimate_pdf', permanent=True)),
    path('quotations/<int:pk>/pdf/proforma/', RedirectView.as_view(pattern_name='sales:estimate_proforma_pdf', permanent=True)),
    
    # Invoices
    path('invoices/', views.InvoiceListView.as_view(), name='invoice_list'),
    path('invoices/create/', views.InvoiceCreateView.as_view(), name='invoice_create'),
    path('invoices/<int:pk>/', views.InvoiceDetailView.as_view(), name='invoice_detail'),
    path('invoices/<int:pk>/edit/', views.InvoiceUpdateView.as_view(), name='invoice_edit'),
    path('invoices/<int:pk>/delete/', views.invoice_delete, name='invoice_delete'),
    path('invoices/<int:pk>/post/', views.invoice_post, name='invoice_post'),
    path('invoices/<int:pk>/submit-approval/', views.invoice_submit_approval, name='invoice_submit_approval'),
    path('invoices/<int:pk>/approve/', views.invoice_approve, name='invoice_approve'),
    path('invoices/<int:pk>/signatures/', views.invoice_save_signatures, name='invoice_save_signatures'),
    path('invoices/<int:pk>/reject/', views.invoice_reject, name='invoice_reject'),
    path('invoices/<int:pk>/status/<str:status>/', views.invoice_update_status, name='invoice_status'),
    path('invoices/<int:pk>/pdf/', views.invoice_pdf, name='invoice_pdf'),
    path('invoices/<int:pk>/stamp/', views.invoice_toggle_stamp, name='invoice_toggle_stamp'),
    path('invoices/<int:pk>/receive-payment/', views.invoice_receive_payment, name='invoice_receive_payment'),
    path(
        'invoices/<int:invoice_pk>/payments/<int:payment_pk>/receipt/',
        views.invoice_payment_receipt_pdf,
        name='invoice_payment_receipt_pdf',
    ),

    # Tax Credit Notes
    path('credit-notes/', credit_note_views.CreditNoteListView.as_view(), name='credit_note_list'),
    path('credit-notes/create/', credit_note_views.CreditNoteCreateView.as_view(), name='credit_note_create'),
    path('credit-notes/<int:pk>/', credit_note_views.CreditNoteDetailView.as_view(), name='credit_note_detail'),
    path('credit-notes/<int:pk>/edit/', credit_note_views.CreditNoteUpdateView.as_view(), name='credit_note_edit'),
    path('credit-notes/<int:pk>/approve/', credit_note_views.credit_note_approve, name='credit_note_approve'),
    path('credit-notes/<int:pk>/post/', credit_note_views.credit_note_post, name='credit_note_post'),
    path('credit-notes/<int:pk>/pdf/', credit_note_views.credit_note_pdf, name='credit_note_pdf'),
    path('invoices/<int:pk>/credit-note-data/', credit_note_views.invoice_credit_note_data_json, name='invoice_credit_note_data_json'),
    path('invoices/<int:pk>/credit-note-lines/', credit_note_views.invoice_credit_note_lines_json, name='invoice_credit_note_lines_json'),
]
