"""
URL configuration for ERP Project.
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth.views import LogoutView

from apps.core.auth_views import ERPLoginView
from apps.sales.views import estimate_public_pdf_download, estimate_public_view

urlpatterns = [
    path('admin/', admin.site.urls),
    
    # Authentication
    path('login/', ERPLoginView.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),

    # Public quotation (no login) — short URL for customers
    path('q/<uuid:token>/', estimate_public_view, name='estimate_public_view'),
    path('q/<uuid:token>/pdf/', estimate_public_pdf_download, name='estimate_public_pdf_download'),

    # Apps
    path('', include('apps.core.urls')),
    path('settings/', include('apps.settings_app.urls')),
    path('crm/', include('apps.crm.urls')),
    path('contracts/', include('apps.contracts.urls')),
    path('sales/', include('apps.sales.urls')),
    path('purchase/', include('apps.purchase.urls')),
    path('inventory/', include('apps.inventory.urls')),
    path('stock-take/', include('apps.stock_take.urls')),
    path('api/scan/v1/', include('apps.scan_api.urls', namespace='scan_api')),
    path('finance/', include('apps.finance.urls')),
    path('projects/', include('apps.projects.urls')),
    path('assets/', include('apps.assets.urls')),
    path('property/', include('apps.property.urls')),
    path('hr/', include('apps.hr.urls')),
    path('documents/', include('apps.documents.urls')),
    path('service-request/', include('apps.service_request.urls')),
    path('fleet/', include('apps.fleet.urls')),
    path('advances/', include('apps.advances.urls')),
    path('ai/', include('apps.ai_estimator.urls')),
    path('reports/', include('apps.reports.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

