"""
Inventory URL configuration.
"""
from django.urls import path
from . import product_form
from . import views
from . import aging_views

app_name = 'inventory'

urlpatterns = [
    # Categories
    path('categories/', views.CategoryListView.as_view(), name='category_list'),
    path('categories/<int:pk>/edit/', views.CategoryUpdateView.as_view(), name='category_edit'),
    path('categories/<int:pk>/delete/', views.category_delete, name='category_delete'),
    
    # Warehouses
    path('warehouses/', views.WarehouseListView.as_view(), name='warehouse_list'),
    path('warehouses/<int:pk>/', views.WarehouseDetailView.as_view(), name='warehouse_detail'),
    path('warehouses/<int:pk>/edit/', views.WarehouseUpdateView.as_view(), name='warehouse_edit'),
    path('warehouses/<int:pk>/delete/', views.warehouse_delete, name='warehouse_delete'),
    
    # Items
    path('items/', views.ItemListView.as_view(), name='item_list'),
    path('items/export/csv/', views.item_export_csv, name='item_export_csv'),
    path('groups/', views.item_group_manage, name='item_group_manage'),
    path('api/item-picker-search/', views.item_picker_search, name='item_picker_search'),
    path('api/item-variant-catalog/', views.item_variant_catalog, name='item_variant_catalog'),
    path('items/create/', views.ItemCreateView.as_view(), name='item_create'),
    path('products/<int:pk>/', views.product_detail, name='product_detail'),
    path('products/new/', product_form.product_form, name='product_create'),
    path('products/<int:pk>/edit/', product_form.product_form, name='product_edit'),
    path('items/<int:pk>/', views.ItemDetailView.as_view(), name='item_detail'),
    path('items/<int:pk>/register-serials/', views.item_register_on_hand_serials, name='item_register_serials'),
    path('items/<int:pk>/edit/', views.ItemUpdateView.as_view(), name='item_edit'),
    path('items/<int:pk>/delete/', views.item_delete, name='item_delete'),
    path('items/<int:pk>/approve/', views.item_approve, name='item_approve'),
    path('items/<int:pk>/reject/', views.item_reject, name='item_reject'),
    
    # Stock
    path('stock/', views.StockListView.as_view(), name='stock_list'),
    path('stock/<int:pk>/', views.StockDetailView.as_view(), name='stock_detail'),
    path('stock/adjustment/', views.stock_adjustment, name='stock_adjustment'),
    
    # Movements
    path('movements/', views.MovementListView.as_view(), name='movement_list'),
    path('movements/export/', views.movement_export_excel, name='movement_export'),
    path('movements/<int:pk>/', views.movement_detail, name='movement_detail'),
    path('movements/<int:pk>/post/', views.movement_post_to_accounting, name='movement_post'),
    path('movements/<int:pk>/approve/', views.movement_approve, name='movement_approve'),
    path('movements/<int:pk>/reject/', views.movement_reject, name='movement_reject'),
    
    # Stock Transfers
    path('transfers/', views.stock_transfer, name='stock_transfer'),
    
    # Item Condition
    path('items/<int:pk>/condition/', views.item_change_condition, name='item_change_condition'),
    
    # Consumable Requests
    path('consumables/', views.ConsumableRequestListView.as_view(), name='consumable_request_list'),
    path('consumables/create/', views.consumable_request_create, name='consumable_request_create'),
    path('consumables/<int:pk>/', views.consumable_request_detail, name='consumable_request_detail'),
    path('consumables/<int:pk>/edit/', views.consumable_request_edit, name='consumable_request_edit'),
    path('consumables/<int:pk>/delete/', views.consumable_request_delete, name='consumable_request_delete'),
    path('consumables/<int:pk>/approve/', views.consumable_request_approve, name='consumable_request_approve'),
    path('consumables/<int:pk>/dispense/', views.consumable_request_dispense, name='consumable_request_dispense'),
    path('consumables/<int:pk>/reject/', views.consumable_request_reject, name='consumable_request_reject'),
    
    # Consumable Dashboard & Reports
    path('consumables/dashboard/', views.consumable_dashboard, name='consumable_dashboard'),
    path('consumables/reports/monthly-requests/', views.consumable_monthly_request_report, name='consumable_monthly_request_report'),
    path('consumables/reports/monthly-consumption/', views.consumable_monthly_consumption_report, name='consumable_monthly_consumption_report'),
    path('consumables/reports/monthly-cost/', views.consumable_monthly_cost_report, name='consumable_monthly_cost_report'),
    path('consumables/reports/inventory/', views.consumable_inventory_reports_page, name='consumable_inventory_reports'),
    path('consumables/reports/inventory/api/', views.consumable_inventory_report_api, name='consumable_inventory_report_api'),
    path('consumables/reports/inventory/export/pdf/', views.consumable_inventory_report_export_pdf, name='consumable_inventory_report_export_pdf'),
    path('consumables/reports/inventory/export/xlsx/', views.consumable_inventory_report_export_xlsx, name='consumable_inventory_report_export_xlsx'),
    path('storage-locations/create/', views.storage_location_create, name='storage_location_create'),

    # Inventory Aging Report (new — standalone page, no changes to existing reports)
    path('consumables/reports/inventory/aging/', aging_views.inventory_aging_report, name='inventory_aging_report'),
    path('consumables/reports/inventory/aging/export/xlsx/', aging_views.inventory_aging_report_xlsx, name='inventory_aging_report_xlsx'),
    path('consumables/reports/inventory/aging/export/pdf/', aging_views.inventory_aging_report_pdf, name='inventory_aging_report_pdf'),
]


