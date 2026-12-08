"""
Core URL configuration.
"""
from django.urls import path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path(
        'dashboard/',
        RedirectView.as_view(pattern_name='dashboard', permanent=False),
        name='dashboard_alias',
    ),
    path('notifications/<int:pk>/open/', views.notification_open, name='notification_open'),
    path('notifications/mark-all-read/', views.notifications_mark_all_read, name='notifications_mark_all_read'),
]





