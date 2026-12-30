"""
Django settings for ERP Project.
"""

from pathlib import Path
from decouple import config, Csv
import os

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY', default='django-insecure-change-this-in-production-key-123456789')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config('DEBUG', default=True, cast=bool)

# Main menu modules to hide temporarily (permission module codes).
# Override in .env, e.g. NAV_HIDDEN_MODULES=property or leave empty to show all.
_nav_hidden_raw = config('NAV_HIDDEN_MODULES', default='property')
NAV_HIDDEN_MODULES = frozenset(
    code.strip() for code in _nav_hidden_raw.split(',') if code.strip()
)

ALLOWED_HOSTS = config(
    'ALLOWED_HOSTS',
    default='localhost,127.0.0.1,37.27.16.210',
    cast=Csv(),
)

# CSRF — include both http and https if the site is reachable on either (e.g. before TLS).
CSRF_TRUSTED_ORIGINS = config(
    'CSRF_TRUSTED_ORIGINS',
    default='http://127.0.0.1:3000,http://localhost:3000',
    cast=Csv(),
)
CSRF_FAILURE_VIEW = 'apps.core.csrf.csrf_failure'
CSRF_COOKIE_SAMESITE = 'Lax'

# Estimates with scope-of-work can POST 100+ line rows (Django default limit is 1000 fields).
DATA_UPLOAD_MAX_NUMBER_FIELDS = config('DATA_UPLOAD_MAX_NUMBER_FIELDS', default=20000, cast=int)

# Item quantities accept decimals (1.5 m, 0.75 kg, 2.25 l). Units listed here are
# piece counts and must be whole numbers (a fraction is rejected, never rounded).
# Override with env INVENTORY_WHOLE_QUANTITY_UNITS (comma-separated; empty = decimals
# everywhere). Serial-tracked items are always whole. See apps/inventory/quantity.py.
INVENTORY_WHOLE_QUANTITY_UNITS = config(
    'INVENTORY_WHOLE_QUANTITY_UNITS',
    default='pcs,pc,piece,pieces,nos,no,each,ea,unit',
    cast=Csv(),
)

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    
    # Third party apps
    'crispy_forms',
    'crispy_bootstrap5',
    'django_filters',
    'widget_tweaks',
    
    # Local apps
    'apps.core',
    'apps.settings_app',
    'apps.service_request',
    'apps.crm',
    'apps.sales',
    'apps.purchase',
    'apps.inventory',
    'apps.stock_take',
    'apps.scan_api',
    'apps.finance',
    'apps.projects',
    'apps.hr',
    'apps.documents',
    'apps.assets',
    'apps.property',
    'apps.contracts',
    'apps.fleet',
    'apps.advances',
    'apps.reports',
    'apps.ai_estimator',
]

AUTHENTICATION_BACKENDS = [
    'apps.core.auth_backends.EmailOrUsernameModelBackend',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'apps.core.middleware.AuditMiddleware',
]

ROOT_URLCONF = 'erp_project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.core.context_processors.global_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'erp_project.wsgi.application'

# Database
# PostgreSQL (recommended for production). Set DB_ENGINE=sqlite for local dev.
DATABASE_ENGINE = config('DB_ENGINE', default='postgresql')

if DATABASE_ENGINE == 'postgresql':
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': config('DB_NAME', default='erp_db'),
            'USER': config('DB_USER', default='postgres'),
            'PASSWORD': config('DB_PASSWORD', default='postgres'),
            'HOST': config('DB_HOST', default='localhost'),
            'PORT': config('DB_PORT', default='5432'),
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Dubai'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files
MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Crispy Forms
CRISPY_ALLOWED_TEMPLATE_PACKS = 'bootstrap5'
CRISPY_TEMPLATE_PACK = 'bootstrap5'

# Login URLs
LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'dashboard'
LOGOUT_REDIRECT_URL = 'login'

# Session settings
SESSION_COOKIE_AGE = 28800  # 8 hours
SESSION_SAVE_EVERY_REQUEST = True

# Messages
from django.contrib.messages import constants as messages
MESSAGE_TAGS = {
    messages.DEBUG: 'secondary',
    messages.INFO: 'info',
    messages.SUCCESS: 'success',
    messages.WARNING: 'warning',
    messages.ERROR: 'danger',
}

# Number Series Configuration
# JOURNAL uses entry date year for fiscal integrity (DOC-2024-0001 for 2024 entries)
NUMBER_SERIES = {
    'CUSTOMER': {'prefix': 'CUST', 'padding': 4},
    'VENDOR': {'prefix': 'VEND', 'padding': 4},
    # Quotations use QUOT-1900 in apps.sales.estimate_numbering (not generate_number).
    'ESTIMATE': {'prefix': 'QUOT', 'padding': 0},
    # Sales tax invoices use SI/{MM}/{YY}/{nnn} in apps.sales.invoice_numbering (not generate_number).
    'INVOICE': {'prefix': 'INV', 'padding': 4},
    'PURCHASE_REQUEST': {'prefix': 'PR', 'padding': 4},
    'SERVICE_REQUEST': {'prefix': 'SR', 'padding': 4},
    'SERVICE_ORDER': {'prefix': 'SO', 'padding': 4},
    'PURCHASE_ORDER': {'prefix': 'PO', 'padding': 4},
    'BILL': {'prefix': 'BILL', 'padding': 4},
    'DEBIT_NOTE': {'prefix': 'DN', 'padding': 4},
    'CREDIT_NOTE': {'prefix': 'CN', 'padding': 4},
    'EMPLOYEE': {'prefix': 'EMP', 'padding': 4},
    'PROJECT': {'prefix': 'PROJ', 'padding': 4},
    'CONTRACT': {'prefix': 'CNT', 'padding': 4},
    'JOURNAL': {'prefix': 'DOC', 'padding': 4},
    'ITEM': {'prefix': 'ITEM', 'padding': 4},
    'CUSTOMER_ADVANCE': {'prefix': 'CADV', 'padding': 4},
    'VENDOR_ADVANCE': {'prefix': 'VADV', 'padding': 4},
    'PAYMENT_PR': {'prefix': 'RCT', 'padding': 4},
    'PAYMENT_PM': {'prefix': 'PV', 'padding': 4},
    'SCN': {'prefix': 'SCN', 'padding': 4},
}

# ERP login auto-created from HR → Employees (also see sync on Settings → Users).
# Override in .env for production: HR_EMPLOYEE_DEFAULT_PASSWORD=YourStrongSecret
HR_EMPLOYEE_DEFAULT_PASSWORD = config(
    'HR_EMPLOYEE_DEFAULT_PASSWORD',
    default='SafetyPointEmployee123!',
)

# Outbound email (quotations, POs, HR). Company Settings SMTP overrides when filled in.
# In DEBUG, default backend prints messages to the runserver console if EMAIL_HOST is unset.
_default_email_backend = (
    'django.core.mail.backends.console.EmailBackend'
    if DEBUG
    else 'django.core.mail.backends.smtp.EmailBackend'
)
EMAIL_BACKEND = config('EMAIL_BACKEND', default=_default_email_backend)
EMAIL_HOST = config('EMAIL_HOST', default='')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='')



# --- AI Drawing Estimator (apps.ai_estimator) --------------------------------
# All secrets + pricing come from the environment (.env), never the DB or UI.
AI_ESTIMATOR = {
    'ENABLED': config('AI_ESTIMATOR_ENABLED', default=True, cast=bool),
    'ANTHROPIC_API_KEY': config('ANTHROPIC_API_KEY', default=''),
    'MODEL': config('AI_ESTIMATOR_MODEL', default='claude-opus-4-8'),
    'MAX_TOKENS_PER_CALL': config('AI_ESTIMATOR_MAX_TOKENS', default=8000, cast=int),
    'MAX_PAGES': config('AI_ESTIMATOR_MAX_PAGES', default=8, cast=int),
    'IMAGE_WIDTH': config('AI_ESTIMATOR_IMAGE_WIDTH', default=1600, cast=int),
    # AED cost per 1,000 tokens (your underlying cost) and the sell markup.
    'BASE_AED_PER_1K_TOKENS': config('AI_ESTIMATOR_BASE_AED_PER_1K', default='0'),
    'MARKUP_MULTIPLIER': config('AI_ESTIMATOR_MARKUP', default='2'),
    # Optional single knob: AED charged per 1,000 tokens (overrides base x markup).
    'SELL_AED_PER_1K': config('AI_ESTIMATOR_SELL_AED_PER_1K', default=''),
    'STRIPE_SECRET_KEY': config('STRIPE_SECRET_KEY', default=''),
    'STRIPE_PUBLISHABLE_KEY': config('STRIPE_PUBLISHABLE_KEY', default=''),
    'STRIPE_WEBHOOK_SECRET': config('STRIPE_WEBHOOK_SECRET', default=''),
    'STRIPE_PRODUCT_ID': config('STRIPE_PRODUCT_ID', default=''),
}
