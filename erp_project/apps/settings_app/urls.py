"""
Settings app URL configuration.
"""
from django.urls import path
from django.views.generic import RedirectView

from . import views

app_name = 'settings'

urlpatterns = [
    path('', RedirectView.as_view(pattern_name='settings:user_list', permanent=False)),
    # User Management
    path('users/', views.UserListView.as_view(), name='user_list'),
    path('users/create/', views.UserCreateView.as_view(), name='user_create'),
    path('users/<int:pk>/edit/', views.UserUpdateView.as_view(), name='user_edit'),
    path('users/<int:pk>/toggle/', views.toggle_user_status, name='user_toggle'),
    path('users/export.xlsx', views.export_users_xlsx, name='user_export_xlsx'),
    
    # Role Management
    path('roles/', views.RoleListView.as_view(), name='role_list'),
    path('roles/create/', views.RoleCreateView.as_view(), name='role_create'),
    path('roles/<int:pk>/edit/', views.RoleUpdateView.as_view(), name='role_edit'),
    path('roles/<int:pk>/permissions/', views.RolePermissionView.as_view(), name='role_permissions'),
    
    # Company Settings
    path('company/', views.CompanySettingsView.as_view(), name='company'),
    path('companies/', views.CompanyListView.as_view(), name='company_list'),
    path('companies/create/', views.CompanyCreateView.as_view(), name='company_create'),
    path('companies/<int:pk>/edit/', views.CompanyUpdateView.as_view(), name='company_edit'),
    
    # Audit Log
    path('audit-log/', views.AuditLogListView.as_view(), name='audit_log'),
    
    # Approval Configuration
    path('approval-configuration/', views.ApprovalConfigurationView.as_view(), name='approval_configuration'),
    path('crm-kanban/', views.CrmKanbanSettingsView.as_view(), name='crm_kanban'),
    path(
        'sub-group-expense-types/',
        views.SubGroupExpenseTypeSettingsView.as_view(),
        name='sub_group_expense_types',
    ),
    path('user-guide/', views.UserGuideView.as_view(), name='user_guide'),
]





