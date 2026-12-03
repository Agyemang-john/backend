import os
from pathlib import Path
from decouple import config
import dj_database_url
# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

from corsheaders.defaults import default_headers
from datetime import timedelta
from celery.schedules import crontab
# from urllib.parse import urlparse, parse_qsl

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config("DEBUG", default=False, cast=bool)

ALLOWED_HOSTS = config(
    "ALLOWED_HOSTS",
    default="127.0.0.1,localhost"
).split(",")
DEVELOPMENT_MODE = config("DEVELOPMENT_MODE")
ENV = config("DJANGO_ENV", "development")  # "development" or "production"


# Application definition

INSTALLED_APPS = [
    'jazzmin',
    'channels',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'storages',
    'corsheaders',
    'django_countries',
    'rest_framework',
    'rest_framework_simplejwt.token_blacklist',
    'django_filters',
    "djoser",
    'social_django',
    'core',
    'userauths',
    'product',
    'vendor',
    'order',
    'address',
    'customer',
    'payments',
    'newsletter',
    'chat',
    'django_ckeditor_5',
    'django_celery_beat',
    'notification',
    'recommendation',
    'engagement',
    'qa',
    'attributes',
    'tax',
    'invoices',
    'catalog',
    'protection',
    'ads',
    'risk',
    'verification',
    'push',
    'pickup',
    'analytics',
    'audit',
    'twofactor',
    'tools',
]

MIDDLEWARE = [
    # First, so every log line and error for the request carries its ID (core/observability.py).
    'core.observability.RequestIdMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # Answers in the shopper's language (Accept-Language from the storefront's `language` cookie)
    # wherever a translation exists; English otherwise.
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'audit.services.AuditContextMiddleware',
    # Staff must pass an authenticator code before any admin page (twofactor/).
    'twofactor.admin_views.AdminTwoFactorMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'vendor.middleware.VendorActivityMiddleware',
]

ROOT_URLCONF = 'ecommerce.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, "templates")],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'ecommerce.wsgi.application'
ASGI_APPLICATION = "ecommerce.asgi.application"

# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases
FERNET_KEY = config("FERNET_KEY")

if DEBUG:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': config('DB_NAME'),
            'USER': config('DB_USER'),
            'PASSWORD': config('DB_PASSWORD'),
            'HOST': config('DB_HOST', default='localhost'),
            'PORT': config('DB_PORT'),
        }
    }
else:
    DATABASES = {
        'default': dj_database_url.parse(
            config('DATABASE_POOL_URL'),
            # Threaded web workers reuse a connection for a minute. The
            # websocket server (ASGI) sets DB_CONN_MAX_AGE=0: under ASGI kept
            # connections pile up until the database pool runs dry and every
            # request hangs.
            conn_max_age=config('DB_CONN_MAX_AGE', default=60, cast=int),
            ssl_require=True,
            conn_health_checks=True,
        )
    }

# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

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
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

# Media and Static settings
STATIC_URL = '/static/'

# Tell Django where to look for static files during development
STATICFILES_DIRS = [
    os.path.join(BASE_DIR, "static"),
]

# Directory where static files will be collected for production
STATIC_ROOT = os.path.join(BASE_DIR, "staticfiles")

# Media (user uploads, not static assets)
MEDIA_URL = '/media/'
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')

if ENV == 'production':
    AWS_ACCESS_KEY_ID = config("AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY = config("AWS_SECRET_ACCESS_KEY")
    AWS_STORAGE_BUCKET_NAME = "negromart-spaces"
    AWS_S3_REGION_NAME = "nyc3"
    AWS_S3_ENDPOINT_URL = f"https://{AWS_S3_REGION_NAME}.digitaloceanspaces.com"
    AWS_S3_CUSTOM_DOMAIN = f"{AWS_STORAGE_BUCKET_NAME}.{AWS_S3_REGION_NAME}.cdn.digitaloceanspaces.com"
    AWS_DEFAULT_ACL = "public-read"
    AWS_QUERYSTRING_AUTH = False
    AWS_S3_FILE_OVERWRITE = False
    AWS_S3_OBJECT_PARAMETERS = {
        'CacheControl': 'max-age=86400'
    }
    # Static and media files in Spaces
    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
            "OPTIONS": {
                "location": "media",  # Media files in media/ directory
            },
        },
        "staticfiles": {
            "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
            "OPTIONS": {
                "location": "static",  # Static files in static/ directory
            },
        },
    }
    STATIC_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/static/"
else:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }


# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

CKEDITOR_BASEPATH = 'uploads/'


# Authentication Backends
AUTHENTICATION_BACKENDS = [
    'userauths.backends.EmailOrPhoneBackend',
    'django.contrib.auth.backends.ModelBackend',
]

AUTH_USER_MODEL = 'userauths.User'

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "userauths.authentication.CustomJWTAuthentication",
    ],

    # Nginx is the one proxy in front of Django and writes X-Forwarded-For
    # itself, so throttles key on the address it saw, not on a client-sent
    # header (see core/client_ip.py).
    "NUM_PROXIES": 1,

    # Views are private unless they say otherwise (permission_classes = [AllowAny]).
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],

    # Same limits as DRF's Anon/UserRateThrottle, counted with one increment per
    # request instead of rewriting a list of timestamps (core/throttles.py).
    "DEFAULT_THROTTLE_CLASSES": [
        "core.throttles.AnonCountThrottle",
        "core.throttles.UserCountThrottle",
    ],

    "DEFAULT_THROTTLE_RATES": {
        "anon": "4000/day",
        "user": "100000/day",
        "login": "5/min",
        "anon_login": "10/min",
        "register": "5/hour",
        "auth_refresh": "30/min",
        "auth_verify": "100/min",
        "vendor_heartbeat": "30/hour",
        "email_action": "5/hour",
        "password_check": "5/min",
        "bank_validation": "30/hour",
        "checkout": "20/hour",
        "password_reset": "3/min",
        "seller_api": "120/min",
        "cart_share": "30/hour",        # order/shared_cart_views.py
        "cart_share_add": "60/hour",
    },
}


# Cloudflare Turnstile CAPTCHA
TURNSTILE_SECRET_KEY = config('TURNSTILE_SECRET_KEY', default='')
TURNSTILE_SITE_KEY = config('TURNSTILE_SITE_KEY', default='')

# Seller tools: the listing doctor's AI rewrites (tools/listing_doctor.py). Empty key = feature shows
# "not set up yet" and no allowance is used.
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY', default='')
LISTING_ASSISTANT_MODEL = config('LISTING_ASSISTANT_MODEL', default='claude-opus-5-5')
LISTING_ASSISTANT_EFFORT = config('LISTING_ASSISTANT_EFFORT', default='medium')

#Paystack configuration
PAYSTACK_SECRET_KEY = config('PAYSTACK_SECRET_KEY')
PAYSTACK_PUBLIC_KEY = config('PAYSTACK_PUBLIC_KEY')

# DJOSER CONFIGURATION
SITE_NAME = "Negromart"
DOMAIN = config('DOMAIN')
FRONTEND_LOGIN_URL = config("FRONTEND_LOGIN_URL")

# "Continue with Google" (userauths/google_auth.py): the OAuth *web* client ID
# from Google Cloud Console. ID tokens must be issued for exactly this client.
# Blank = Google sign-in switched off (endpoints answer 503).
GOOGLE_OAUTH_CLIENT_ID = config('GOOGLE_OAUTH_CLIENT_ID', default='')

# Address search behind the address form (address/geo.py). With a Google Maps
# key (Places API (New) + Geocoding API enabled) it uses Google; otherwise
# Photon (OpenStreetMap). PHOTON_URL can point at a self-hosted Photon.
GOOGLE_MAPS_API_KEY = config('GOOGLE_MAPS_API_KEY', default='')
ADDRESS_GEO_PROVIDER = config('ADDRESS_GEO_PROVIDER', default='')
PHOTON_URL = config('PHOTON_URL', default='https://photon.komoot.io')

# Emailing settings
SITE_URL = config('FRONTEND_BASE_URL')   # set correctly in each environment
# Public URL of this API; makes local /media/ paths absolute in emails (blank: S3 URLs already are).
BACKEND_BASE_URL = config('BACKEND_BASE_URL', default='')

EMAIL_TIMEOUT = 30  # seconds
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = "smtp.sendgrid.net"
EMAIL_PORT = 2525   #2525
EMAIL_USE_TLS = True
EMAIL_HOST_USER = "apikey"   # keep this literal
EMAIL_HOST_PASSWORD = config('SENDGRID_API_KEY')
DEFAULT_FROM_EMAIL = "Negromart <no-reply@negromart.com>"


DJOSER = {
    'TOKEN_SERIALIZER': 'userauths.serializers.CustomTokenObtainPairSerializer',
    'PASSWORD_RESET_CONFIRM_URL': 'auth/password-reset/{uid}/{token}',
    'SEND_ACTIVATION_EMAIL': True,
    'ACTIVATION_URL': 'auth/activation/{uid}/{token}',
    'USER_CREATE_PASSWORD_RETYPE': False,
    'PASSWORD_RESET_CONFIRM_RETYPE': True,
    'TOKEN_MODEL': None,
    # 'SERIALIZERS': {
    #     'activation': 'djoser.serializers.ActivationSerializer',
    #     'resend_activation': 'djoser.serializers.SendEmailResetSerializer',
    # },
}

REDIS_URL = config("REDIS_URL")                          # Required in all envs
REDIS_RESULT_URL = config("REDIS_RESULT_URL", default=REDIS_URL.replace("/0", "/1"))

# Cache (Redis)
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "MAX_CONNECTIONS": 30,
            "IGNORE_EXCEPTIONS": True,
            "CONNECTION_POOL_KWARGS": {"retry_on_timeout": True},
        },
    }
}

# SESSION CONFIGURATION
SESSION_COOKIE_AGE = 60 * 60 * 24 * 60 # 60 days in seconds
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
# Lax everywhere: every frontend is a negromart.com subdomain (same site), and
# cross-site forms must not carry our cookies (CSRF).
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_SECURE = False if DEBUG else True
SESSION_COOKIE_NAME = "sessionid"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_DOMAIN = ".negromart.com" if not DEBUG else None

# Sessions in Redis (fast + shared between workers)
SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"

# Celery
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_RESULT_URL

REDIS_CHANNELS_URL = config("REDIS_CHANNELS_URL", default=REDIS_URL.replace("/0", "/2"))
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [REDIS_CHANNELS_URL],
            "capacity": 1500,        # handles 1000+ concurrent users easily
            "expiry": 10,
        },
        "OPTIONS": {
            "require_valid_group_name": True,
            "require_valid_channel_name": True,
        },
    },
}

# settings.py
RECENTLY_VIEWED_MAX = 10        # how many IDs to keep per user/session
VIEW_DEDUP_TTL      = 86400     # seconds before same user can re-count a view (24h)
RECENT_LIST_TTL     = 2592000   # seconds before the recent list expires (30 days)
RETURN_WINDOW_TTL   = 2592000   # seconds for returning visitor detection window (30 days)

# Vendor inactivity settings
# Auto-close a shop after this many days without any API activity or login.
VENDOR_INACTIVITY_DAYS = int(config("VENDOR_INACTIVITY_DAYS", default=30))
# Send warnings this many days BEFORE the auto-close threshold.
# [7, 3] means: warn at day 23 (7 days left) and day 27 (3 days left).
VENDOR_INACTIVITY_WARN_DAYS = [7, 3]

# ── Seller money (payments/ledger.py, payments/entitlements.py) ──────────────
# Real transfers only run when explicitly enabled for the environment.
SELLER_PAYOUTS_ENABLED = config("SELLER_PAYOUTS_ENABLED", default=False, cast=bool)
SELLER_MIN_PAYOUT_AMOUNT = config("SELLER_MIN_PAYOUT_AMOUNT", default="10.00")
# Used only when no subscription plan row exists; normally the plan decides.
DEFAULT_COMMISSION_RATE = config("DEFAULT_COMMISSION_RATE", default="20.00")
DEFAULT_PAYOUT_DELAY_DAYS = config("DEFAULT_PAYOUT_DELAY_DAYS", default=7, cast=int)

# ── Returns (order/returns.py) ───────────────────────────────────────────────
# Damaged / wrong / defective items can always be returned within this many
# days of delivery, even when the product's own return period is 0.
RETURN_MIN_WINDOW_SELLER_FAULT_DAYS = config("RETURN_MIN_WINDOW_SELLER_FAULT_DAYS", default=7, cast=int)

# ── Review moderation (product/review_moderation.py) ─────────────────────────
# Clean reviews publish immediately; anything flagged waits for staff.
# Ratings and sentiment are never used to decide.
REVIEW_MODERATION = {
    # Prohibited words (whole-word match). Keep the real list in the environment
    # or a private settings override rather than in the repository.
    'BLOCKED_TERMS': [t.strip() for t in config('REVIEW_BLOCKED_TERMS', default='').split(',') if t.strip()],
    'MAX_REVIEWS_PER_HOUR': config('REVIEW_MAX_PER_HOUR', default=5, cast=int),
    # Hold every review with photos/videos for a human check.
    'MEDIA_REQUIRES_MODERATION': config('REVIEW_MEDIA_REQUIRES_MODERATION', default=False, cast=bool),
    # Optional external checker: dotted path to a review_moderation.AIModerationAdapter subclass.
    'AI_ADAPTER': config('REVIEW_AI_MODERATION_ADAPTER', default='') or None,
}

# "How was your purchase?" reminders (product/review_reminders.py).
REVIEW_REMINDERS = {
    'ENABLED': config('REVIEW_REMINDERS_ENABLED', default=True, cast=bool),
    # First reminder this many days after delivery, follow-up after this many
    # (0 turns the follow-up off). Nothing older than MAX_AGE_DAYS is ever
    # reminded, so switching the feature on doesn't mail every past customer.
    'FIRST_AFTER_DAYS': config('REVIEW_REMINDER_FIRST_DAYS', default=7, cast=int),
    'FOLLOW_UP_AFTER_DAYS': config('REVIEW_REMINDER_FOLLOW_UP_DAYS', default=21, cast=int),
    'MAX_AGE_DAYS': config('REVIEW_REMINDER_MAX_AGE_DAYS', default=45, cast=int),
    # At most one reminder message per customer in this many days; products
    # waiting their turn are picked up on a later run.
    'MIN_DAYS_BETWEEN': config('REVIEW_REMINDER_MIN_DAYS_BETWEEN', default=4, cast=int),
    'MAX_ITEMS_PER_MESSAGE': 4,
    # SMS costs money: off unless switched on, first reminder only, verified numbers only.
    'SMS_ENABLED': config('REVIEW_REMINDER_SMS_ENABLED', default=False, cast=bool),
}

# ── Delivery providers (order/delivery/) ─────────────────────────────────────
# Negromart delivers everything itself today. Add an external courier by
# writing a provider class and listing it here; switch new shipments to it
# with DEFAULT_DELIVERY_PROVIDER (and INTERNATIONAL_DELIVERY_PROVIDER for
# cross-border parcels). Existing shipments keep the provider they were booked with.
DELIVERY_PROVIDERS = {
    'platform': 'order.delivery.platform.PlatformDeliveryProvider',
    'raven': 'order.delivery.raven.RavenDeliveryProvider',
}
DEFAULT_DELIVERY_PROVIDER = config("DEFAULT_DELIVERY_PROVIDER", default="platform")
INTERNATIONAL_DELIVERY_PROVIDER = config("INTERNATIONAL_DELIVERY_PROVIDER", default="")

# Raven partner API. Base URL ends before /v1, e.g. https://api.raven.example/api
RAVEN_API_URL = config("RAVEN_API_URL", default="")
RAVEN_API_KEY = config("RAVEN_API_KEY", default="")
RAVEN_WEBHOOK_SECRET = config("RAVEN_WEBHOOK_SECRET", default="")
RAVEN_SERVICE_CODE = config("RAVEN_SERVICE_CODE", default="STANDARD")
# Public tracking page, e.g. https://raven.example/track/{tracking_number}
RAVEN_TRACKING_URL = config("RAVEN_TRACKING_URL", default="")
RAVEN_TIMEOUT_SECONDS = config("RAVEN_TIMEOUT_SECONDS", default=15, cast=int)

# Country assumed for storefront requests that carry no X-Country / CDN geo
# header (product/regions.py) — decides which country-targeted occasions show.
STOREFRONT_DEFAULT_COUNTRY = config("STOREFRONT_DEFAULT_COUNTRY", default="GH")

CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"
CELERY_ENABLE_UTC = True
# Shopper ↔ seller chat (chat/): messages are deleted after this many days.
CHAT_RETENTION_DAYS = config("CHAT_RETENTION_DAYS", default=30, cast=int)
# Unanswered for this long → in-app + SMS reminder to the side that hasn't replied.
CHAT_REMINDER_AFTER_HOURS = config("CHAT_REMINDER_AFTER_HOURS", default=24, cast=int)
# Links in chat reminder SMS to sellers.
SELLER_SITE_URL = config("SELLER_SITE_URL", default="https://seller.negromart.com")

# IndexNow (product/indexnow.py): announces storefront page changes to Bing.
# Off when blank. Must equal the key file the storefront serves at
# <FRONTEND_BASE_URL>/<key>.txt (frontend/public/). Public by design, not a secret.
INDEXNOW_KEY = config("INDEXNOW_KEY", default="")

CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"

CELERY_BEAT_SCHEDULE = {
    # Send queued storefront URLs to IndexNow (Bing) every 5 minutes.
    "indexnow-flush": {
        "task": "product.tasks.indexnow_flush",
        "schedule": 300,
    },
    # Purge expired / used OTP records every 30 minutes
    "cleanup-expired-otps": {
        "task": "userauths.tasks.cleanup_expired_otps",
        "schedule": 1800,  # 30 minutes
    },
    # Flush Redis view-count buffers → DB every 3 minutes
    "flush-view-counts": {
        "task": "product.tasks.flush_view_counts",
        "schedule": 180,
    },
    # Recalculate trending scores every 4 hours (multi-signal bulk scoring)
    "update-trending-scores": {
        "task": "product.tasks.update_trending_scores",
        "schedule": 14400,  # 4 hours
        "options": {"expires": 13000},  # drop the task if the next one fires before this runs
    },
    # Recalculate category engagement hourly
    "update-category-engagement": {
        "task": "product.tasks.update_category_engagement_scores",
        "schedule": 3600,
    },
    # Recalculate brand engagement hourly
    "update-brand-engagement": {
        "task": "product.tasks.update_brand_engagement_scores",
        "schedule": 3600,
    },
    # Expire flash sales every 60 seconds
    "expire-flash-sales": {
        "task": "product.tasks.expire_flash_sales",
        "schedule": 60,
    },
    # Aggregate yesterday's view logs into daily stats (runs at midnight UTC)
    "aggregate-daily-view-stats": {
        "task": "product.tasks.aggregate_daily_stats",
        "schedule": crontab(hour=0, minute=5),
    },
    # Flush Redis vendor view-count buffers → DB every 3 minutes
    "flush-vendor-view-counts": {
        "task": "vendor.tasks.flush_vendor_view_counts",
        "schedule": 180,
    },
    # Flush Redis brand view-count buffers → DB every 3 minutes
    "flush-brand-view-counts": {
        "task": "product.tasks.flush_brand_view_counts",
        "schedule": 180,
    },
    # Flush Redis subcategory view-count buffers → DB every 3 minutes
    "flush-subcategory-view-counts": {
        "task": "product.tasks.flush_subcategory_view_counts",
        "schedule": 180,
    },
    # Flush Redis category view-count buffers → DB every 3 minutes
    "flush-category-view-counts": {
        "task": "product.tasks.flush_category_view_counts",
        "schedule": 180,
    },
    # Aggregate yesterday's vendor view logs into daily stats
    "aggregate-vendor-daily-view-stats": {
        "task": "vendor.tasks.aggregate_vendor_daily_stats",
        "schedule": crontab(hour=0, minute=10),
    },

    # Recalculate subcategory engagement hourly (same cadence as category + brand)
    "update-subcategory-engagement": {
        "task": "product.tasks.update_subcategory_engagement_scores",
        "schedule": 3600,  # 1 hour
    },

    # Re-index all published products into Elasticsearch every 4 hours.
    # Keeps search results fresh without hammering ES on every product save.
    # Drop the task if the previous run is still going (expires < schedule).
    # "index-products": {
    #     "task": "product.tasks.index_products_task",
    #     "schedule": 14400,  # 4 hours
    #     "options": {"expires": 13000},
    # },

    # ── Recommender ───────────────────────────────────────────────────────────
    # Full retrain: ALS collaborative factors, TF-IDF/SVD content embeddings,
    # blended item-item neighbours, and the per-shopper "Recommended for you"
    # rails. Nightly at 02:30 UTC — taste shifts over days, and off-peak keeps
    # the CPU spike away from shoppers. Skips itself if a run is still going.
    "train-recommender": {
        "task": "recommendation.tasks.train_recommender",
        "schedule": crontab(hour=2, minute=30),
        "options": {"expires": 7200},
    },
    # Rescore "Today's Deals" hourly: snapshots today's prices (which is what
    # makes the anti-inflation check possible) then reranks every deal.
    "score-deals": {
        "task": "recommendation.tasks.score_deals",
        "schedule": 3600,
        "options": {"expires": 3000},
    },
    # Log click-through and add-to-cart rate per rail, weekly.
    "recommendation-surface-report": {
        "task": "recommendation.tasks.report_surface_performance",
        "schedule": crontab(day_of_week="monday", hour=6, minute=0),
    },
    # Drop recommendation events older than 90 days and price history over a year.
    "prune-recommendation-events": {
        "task": "recommendation.tasks.prune_recommendation_events",
        "schedule": crontab(day_of_week="sunday", hour=3, minute=30),
    },

    # Delete media files that are no longer referenced by any DB record.
    # Runs once a week (Sunday at 02:00 UTC) to keep storage costs down.
    "cleanup-orphaned-files": {
        "task": "core.tasks.cleanup_orphaned_files_task",
        "schedule": crontab(day_of_week="sunday", hour=2, minute=0),
    },

    # ── Seller ledger & payouts (payments/ledger.py) ─────────────────────────
    # Post earnings for delivered shipments the request path missed
    # (e.g. admin bulk actions). Idempotent.
    "ledger-sweep-delivered-shipments": {
        "task": "payments.tasks.sweep_delivered_shipments",
        "schedule": 900,  # every 15 minutes
    },
    # Pay each store its available balance. Does nothing unless
    # SELLER_PAYOUTS_ENABLED=True in the environment.
    "seller-payouts": {
        "task": "payments.tasks.run_seller_payouts",
        "schedule": crontab(hour=3, minute=0, day_of_week="tue,fri"),
    },
    # Curate auto collections and occasion cards (product/curation.py). 04:00 UTC
    # — dawn in Ghana, after the 02:30 recommender retrain and the 04:00 deal
    # rescore have refreshed the signals it ranks by. Each card reshuffles every
    # few days on its own staggered night; other nights only swap out dead products.
    "curate-collections": {
        "task": "product.tasks.curate_collections",
        "schedule": crontab(hour=4, minute=5),
        "options": {"expires": 3 * 3600},
    },
    # Delete shopper ↔ seller chats older than CHAT_RETENTION_DAYS (chat/tasks.py).
    # "Waiting for your reply" reminders, in-app + SMS (chat/tasks.py).
    "chat-reply-reminders": {
        "task": "chat.tasks.send_chat_reminders",
        "schedule": 1800,  # every 30 minutes
        "options": {"expires": 1500},
    },
    "purge-old-chats": {
        "task": "chat.tasks.purge_old_chats",
        "schedule": crontab(hour=3, minute=40),
        "options": {"expires": 3 * 3600},
    },
    # Delete review photos/videos uploaded but never attached to a review.
    # Search-bar trending data only needs a few weeks of history.
    "purge-old-search-terms": {
        "task": "product.tasks.purge_old_search_terms",
        "schedule": crontab(hour=4, minute=25),
    },
    "cleanup-orphan-review-media": {
        "task": "product.tasks.cleanup_orphan_review_media",
        "schedule": crontab(hour=4, minute=15),
    },
    # Ask customers to review products delivered about a week ago (10:00 UTC,
    # Ghana local time — a sensible hour to receive it).
    "send-review-reminders": {
        "task": "product.tasks.send_review_reminders",
        "schedule": crontab(hour=10, minute=0),
        "options": {"expires": 3 * 3600},
    },
    # Remind stores about orders past their ship-by date.
    "remind-late-orders": {
        "task": "vendor.tasks.remind_late_orders",
        "schedule": crontab(hour=7, minute=0),
    },
    # Imported / made-to-order items: seller reminders + late-item notices
    "check-sourced-orders": {
        "task": "order.tasks.check_sourced_orders",
        "schedule": crontab(hour=7, minute=15),
    },
    # Catch up on courier (Raven) tracking whose webhooks never arrived
    "sync-courier-tracking": {
        "task": "order.tasks.sync_courier_tracking",
        "schedule": 1800,  # 30 minutes
    },
    # Seller tools (tools/)
    "tools-run-repricer": {
        "task": "tools.tasks.run_repricer",
        "schedule": 900,   # 15 minutes
    },
    "tools-run-promotions": {
        "task": "tools.tasks.run_promotions",
        "schedule": crontab(hour=9, minute=0),   # coupons land mid-morning, when people shop
    },
    "tools-refresh-demand-terms": {
        "task": "tools.tasks.refresh_demand_terms",
        "schedule": crontab(hour=2, minute=40),   # nightly, after the day's searches are in
    },
    "tools-requeue-stuck-broadcasts": {
        "task": "tools.tasks.requeue_stuck_broadcasts",
        "schedule": 300,   # every 5 minutes
    },
    "tools-purge-webhook-deliveries": {
        "task": "tools.tasks.purge_webhook_deliveries",
        "schedule": crontab(hour=3, minute=50),
    },
    "tools-stock-forecast-alerts": {
        "task": "tools.tasks.stock_forecast_alerts",
        "schedule": crontab(hour=7, minute=30),   # morning, before the store's day starts
    },

    # ── Vendor subscription lifecycle tasks ───────────────────────────────────
    # These three tasks run on a crontab schedule defined in the
    # SubscriptionEmailConfig singleton (admin → Payments → Email & Schedule Config).
    # When an admin saves that config, _update_periodic_tasks() overwrites the
    # django-celery-beat PeriodicTask rows in the DB — so the new times take
    # effect immediately without touching settings.py or restarting workers.
    #
    # The times below are the DEFAULTS (UTC) — they must match the defaults
    # in SubscriptionEmailConfig so the initial DB entry is correct on first run.
    # The key names must be IDENTICAL to the 'name' field used in
    # _update_periodic_tasks() so update_or_create() finds the right row.

    # Queues a charge_vendor_for_renewal task for every active auto-renewing
    # subscription whose end_date falls renewal_advance_days from now (default 1 day).
    # Runs daily at 08:00 UTC (matches SubscriptionEmailConfig.run_renewals_hour default).
    # Hourly: picks up every auto-renewing subscription that is due (or due a
    # retry) — window-based, so a missed run is simply caught up next hour.
    "subscriptions.process_renewals": {
        "task": "subscriptions.process_renewals",
        "schedule": crontab(minute=0),
    },

    # Sends expiry warning emails + SMS to vendors whose subscription is
    # ending in expiry_warning_days (default 7) or second_warning_days (default 3).
    # auto_renew=OFF → urgent "please renew" message.
    # auto_renew=ON  → informational "you'll be charged soon" heads-up.
    # Runs daily at 09:00 UTC (matches SubscriptionEmailConfig.run_expiry_check_hour default).
    "subscriptions.warn_expiring_soon": {
        "task": "subscriptions.warn_expiring_soon",
        "schedule": crontab(hour=9, minute=0),
    },

    # Safety net: finds any active subscription whose end_date has already
    # passed (charge failed and retries exhausted), marks it expired, downgrades
    # the vendor to Free, and fires the expired email + SMS.
    # Runs daily at 00:30 UTC (matches SubscriptionEmailConfig.run_expire_old_hour default).
    # Hourly: moves lapsed plans to past_due (grace) or Free.
    "subscriptions.expire_old_subscriptions": {
        "task": "subscriptions.expire_old_subscriptions",
        "schedule": crontab(minute=30),
    },

    # ── Vendor activity / inactivity tasks ───────────────────────────────────
    # Flush Redis `vendor:last_seen:{id}` keys → Vendor.last_seen_at every 5 min.
    "flush-vendor-last-seen": {
        "task": "vendor.tasks.flush_vendor_last_seen",
        "schedule": 300,
    },
    # Check for inactive vendors daily at 01:00 UTC; warn, then auto-close.
    "check-inactive-vendors": {
        "task": "vendor.tasks.check_inactive_vendors",
        "schedule": crontab(hour=1, minute=0),
    },
    # Price-drop / back-in-stock alerts (engagement/alerts.py).
    "sweep-product-alerts": {
        "task": "engagement.tasks.sweep_product_alerts",
        "schedule": 900,
        "options": {"expires": 840},
    },
    # Abandoned-cart reminders (engagement/cart_reminders.py).
    "sweep-cart-reminders": {
        "task": "engagement.tasks.sweep_cart_reminders",
        "schedule": 900,
        "options": {"expires": 840},
    },
    # Multi-seller featured offers; signals cover most changes (catalog/buybox.py).
    # Sponsored products (ads/services.py).
    "flush-ad-impressions": {
        "task": "ads.tasks.flush_ad_impressions",
        "schedule": 300,
    },
    "nightly-ads": {
        "task": "ads.tasks.nightly_ads",
        "schedule": crontab(hour=0, minute=40),
    },
    # Liveness signal for /api/health/ (core/health.py).
    "celery-heartbeat": {
        "task": "core.health.celery_heartbeat",
        "schedule": 60,
    },
    "prune-audit-log": {
        "task": "audit.tasks.prune_audit_log",
        "schedule": crontab(day_of_week="sunday", hour=4, minute=0),
    },
    "flush-analytics": {
        "task": "analytics.tasks.flush_metrics",
        "schedule": 300,
    },
    "pickup-expiry": {
        "task": "pickup.tasks.expire_parcels",
        "schedule": crontab(hour=7, minute=0),
    },
    "claim-deadlines": {
        "task": "protection.tasks.claim_deadlines",
        "schedule": 3600,
    },
    "recompute-buyboxes": {
        "task": "catalog.tasks.recompute_all_buyboxes",
        "schedule": 600,
        "options": {"expires": 540},
    },
}

#SIMPLE JWT CONFIGURATION
AUTH_COOKIE = 'access'
AUTH_ACCESS_MAX_AGE = timedelta(hours=1).total_seconds()
AUTH_REFRESH_MAX_AGE = timedelta(days=90).total_seconds()
AUTH_COOKIE_SECURE = False if DEBUG else True 
AUTH_COOKIE_HTTP_ONLY = True
AUTH_COOKIE_PATH = '/'
AUTH_COOKIE_SAMESITE = "Lax"   # see SESSION_COOKIE_SAMESITE
AUTH_COOKIE_DOMAIN = None
if not DEBUG:
    AUTH_COOKIE_DOMAIN = ".negromart.com"

# VENDOR SIMPLE JWT CONFIGURATION
VENDOR_ACCESS_AUTH_COOKIE = 'vendor_access'
VENDOR_REFRESH_AUTH_COOKIE = 'vendor_refresh'
VENDOR_AUTH_ACCESS_MAX_AGE = timedelta(hours=1).total_seconds()
VENDOR_AUTH_REFRESH_MAX_AGE = timedelta(days=12).total_seconds()
VENDOR_AUTH_COOKIE_SECURE = False if DEBUG else True 
VENDOR_AUTH_COOKIE_HTTP_ONLY = True
VENDOR_AUTH_COOKIE_PATH = '/'
VENDOR_AUTH_COOKIE_SAMESITE = "Lax"   # see SESSION_COOKIE_SAMESITE
VENDOR_AUTH_COOKIE_DOMAIN = None
if not DEBUG:
    VENDOR_AUTH_COOKIE_DOMAIN = ".negromart.com"


from datetime import timedelta

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=1),
    # Sliding: every refresh rotates to a fresh token, so active users stay
    # signed in indefinitely; only 90 days of inactivity logs them out.
    'REFRESH_TOKEN_LIFETIME': timedelta(days=90),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'JTI_CLAIM': 'jti',
    'ALGORITHM': 'HS256',
}

# GeoIP

# CORS
CORS_ALLOW_METHODS = [
    'GET',
    'POST',
    'PUT',
    'PATCH',
    'DELETE',
    'OPTIONS',
]
CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = [
    "https://negromart.com",
    "https://www.negromart.com",
    "https://seller.negromart.com",
    "https://corporate.negromart.com",
    "https://app.negromart.com",
]

if DEBUG:
    CSRF_TRUSTED_ORIGINS += [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]


CORS_ALLOWED_ORIGINS = [
    "https://negromart.com",
    "https://www.negromart.com",
    "https://seller.negromart.com",
    "https://corporate.negromart.com",
    # Never list the Spaces bucket here: it serves user uploads, and an origin
    # in this list may make signed-in requests to the API.
]

if DEBUG:
    # Development-only origins — never active in production
    CORS_ALLOWED_ORIGINS += [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://172.22.176.1:8000",
        "http://localhost:8082",
        "exp://10.142.141.54:8082",
        "https://frontend-sigma-khaki-70.vercel.app",  # remove once a stable staging URL exists
    ]


CORS_ALLOW_HEADERS = list(default_headers) + [
    "X-Visitor-ID",
    "X-Guest-Cart",
    "X-Currency",
    "X-Country",
    "X-Device",
    "X-Search-History",
    "X-Recently-Viewed",
    "X-Recently-Viewed-Vendors",
    "X-Recent-Views",
    "X-SSR-Refresh",
    "X-User-Type",
    "X-Client-IP",
    "cache-control",
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
]

EXCHANGE_RATE_API_KEY = config('EXCHANGE_RATE_API_KEY')

DHL_API_KEY = config('DHL_API_KEY')
DHL_ACCOUNT_NUMBER = config('DHL_ACCOUNT_NUMBER')
DHL_API_SECRET = config('DHL_API_SECRET')
DHL_API_URL = config('DHL_API_URL')
# HyperVerge Configuration
HYPERVERGE_APP_ID = 'your_app_id_here'  # From HyperVerge dashboard
HYPERVERGE_APP_KEY = 'your_app_key_here'  # From dashboard (keep secret!)
HYPERVERGE_BASE_URL = 'https://global-api.hyperverge.co/v2/'  # Confirm in dashboard; use /ind-docs/ for India-specific if needed
HYPERVERGE_WORKFLOW_ID = 'kyc_full'  # Optional; e.g., for full ID + liveness workflow
# CKEDITOR CONFIGURATION

ELASTICSEARCH_URL = config("ELASTICSEARCH_URL", default="http://elasticsearch:9200")

# ── Error monitoring & logging (core/observability.py) ──────────────────────
# Sentry is off unless SENTRY_DSN is set. No personal data is sent.
SENTRY_DSN = config("SENTRY_DSN", default="")
from core.observability import init_sentry  # noqa: E402
init_sentry(
    SENTRY_DSN,
    environment=config("SENTRY_ENVIRONMENT", default="development" if DEBUG else "production"),
    release=config("GIT_SHA", default=""),
    traces_sample_rate=config("SENTRY_TRACES_SAMPLE_RATE", default=0.05, cast=float),
)

LOG_LEVEL = config("LOG_LEVEL", default="INFO")
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"request_id": {"()": "core.observability.RequestIdFilter"}},
    "formatters": {
        "line": {"format": "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "line", "filters": ["request_id"]},
    },
    "root": {"handlers": ["console"], "level": LOG_LEVEL},
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "django.db.backends": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "celery": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "payouts": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "slow_requests": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}

# Languages the API can answer in. Add a language here and in the storefront
# (frontend/lib/i18n) together; run makemessages/compilemessages for our own strings.
from django.utils.translation import gettext_lazy as _  # noqa: E402
LANGUAGES = [("en", _("English")), ("fr", _("French"))]
LOCALE_PATHS = [BASE_DIR / "locale"]

# Authenticator-app 2FA for the Django admin (twofactor/). On whenever DEBUG is off.
ADMIN_2FA_REQUIRED = config("ADMIN_2FA_REQUIRED", default=not DEBUG, cast=bool)

# Push notifications (push/). Generate keys: python manage.py generate_vapid_keys
WEBPUSH_VAPID_PUBLIC_KEY = config("WEBPUSH_VAPID_PUBLIC_KEY", default="")
WEBPUSH_VAPID_PRIVATE_KEY = config("WEBPUSH_VAPID_PRIVATE_KEY", default="")
WEBPUSH_SUBJECT = config("WEBPUSH_SUBJECT", default="mailto:support@negromart.com")
FCM_PROJECT_ID = config("FCM_PROJECT_ID", default="")
FCM_SERVICE_ACCOUNT_FILE = config("FCM_SERVICE_ACCOUNT_FILE", default="")
# ELASTICSEARCH_USER = config("ELASTICSEARCH_USER", default="")
# ELASTICSEARCH_PASSWORD = config("ELASTICSEARCH_PASSWORD", default="")

LOCATIONIQ_API_KEY = config('LOCATIONIQ_API_KEY')


ARKESEL_API_KEY = config('ARKESEL_API_KEY')
ARKESEL_SENDER = 'Negromart'  # Your sender ID

customColorPalette = [
    {
        'color': 'hsl(4, 90%, 58%)',
        'label': 'Red'
    },
    {
        'color': 'hsl(340, 82%, 52%)',
        'label': 'Pink'
    },
    {
        'color': 'hsl(291, 64%, 42%)',
        'label': 'Purple'
    },
    {
        'color': 'hsl(262, 52%, 47%)',
        'label': 'Deep Purple'
    },
    {
        'color': 'hsl(231, 48%, 48%)',
        'label': 'Indigo'
    },
    {
        'color': 'hsl(207, 90%, 54%)',
        'label': 'Blue'
    },
]

CKEDITOR_5_CONFIGS = {
    'default': {
        'toolbar': {
            'items': [
                'heading', '|',
                'bold', 'italic', 'underline', 'strikethrough', 'highlight', '|',
                'link', 'bulletedList', 'numberedList', 'todoList', '|',
                'outdent', 'indent', '|',
                'blockQuote', '|',
                'insertTable', 'imageUpload', 'mediaEmbed', 'codeBlock', '|',
                'fontFamily', 'fontSize', 'fontColor', 'fontBackgroundColor', '|',
                'removeFormat', 'sourceEditing'
            ],
            'shouldNotGroupWhenFull': True
        },

    },
    'extends': {
        'blockToolbar': [
            'paragraph', 'heading1', 'heading2', 'heading3',
            '|',
            'bulletedList', 'numberedList',
            '|',
            'blockQuote',
        ],
        'toolbar': {
            'items': ['heading', '|', 'outdent', 'indent', '|', 'bold', 'italic', 'link', 'underline', 'strikethrough',
                      'code','subscript', 'superscript', 'highlight', '|', 'codeBlock', 'sourceEditing', 'insertImage',
                    'bulletedList', 'numberedList', 'todoList', '|',  'blockQuote', 'imageUpload', '|',
                    'fontSize', 'fontFamily', 'fontColor', 'fontBackgroundColor', 'mediaEmbed', 'removeFormat',
                    'insertTable',
                    ],
            'shouldNotGroupWhenFull': 'true'
        },
        'image': {
            'toolbar': ['imageTextAlternative', '|', 'imageStyle:alignLeft',
                        'imageStyle:alignRight', 'imageStyle:alignCenter', 'imageStyle:side',  '|'],
            'styles': [
                'full',
                'side',
                'alignLeft',
                'alignRight',
                'alignCenter',
            ]

        },
        'table': {
            'contentToolbar': [ 'tableColumn', 'tableRow', 'mergeTableCells',
            'tableProperties', 'tableCellProperties' ],
            'tableProperties': {
                'borderColors': customColorPalette,
                'backgroundColors': customColorPalette
            },
            'tableCellProperties': {
                'borderColors': customColorPalette,
                'backgroundColors': customColorPalette
            }
        },
        'heading' : {
            'options': [
                { 'model': 'paragraph', 'title': 'Paragraph', 'class': 'ck-heading_paragraph' },
                { 'model': 'heading1', 'view': 'h1', 'title': 'Heading 1', 'class': 'ck-heading_heading1' },
                { 'model': 'heading2', 'view': 'h2', 'title': 'Heading 2', 'class': 'ck-heading_heading2' },
                { 'model': 'heading3', 'view': 'h3', 'title': 'Heading 3', 'class': 'ck-heading_heading3' }
            ]
        }
    },
    'list': {
        'properties': {
            'styles': 'true',
            'startIndex': 'true',
            'reversed': 'true',
        }
    },
    'fontFamily': {
        'options': [
            'default',
            'Arial, Helvetica, sans-serif',
            'Times New Roman, Times, serif',
            'Courier New, Courier, monospace'
        ]
    },
    'fontSize': {
        'options': [9, 11, 13, 15, 17, 19, 21, 24, 28, 32, 36],
        'supportAllValues': True
    },
    'link': {
        'decorators': {
            'addTargetToExternalLinks': {
                'mode': 'automatic',
                'callback': lambda url: url.startswith('http'),
                'attributes': {'target': '_blank', 'rel': 'noopener noreferrer'}
            }
        }
    },
    'mediaEmbed': {'previewsInData': True}
}
Ckeditor5_filetype_whitelist = [
    "image/jpeg", 
    "image/png", 
    "image/jpg", 
    "image/gif", 
    "image/bmp", 
    "image/webp", 
    "video/mp4", 
    "video/webm", 
    "video/ogg", 
    "audio/mpeg", 
    "audio/ogg", 
    "audio/wav", 
    "audio/webm",
    "application/pdf",
    "text/plain",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
]


# django-ipware: header precedence for extracting the client IP.
# CF-Connecting-IP is checked first (Cloudflare), then standard proxy headers.
IPWARE_META_PRECEDENCE_ORDER = (
    'HTTP_CF_CONNECTING_IP',    # Cloudflare (most reliable if using CF)
    'HTTP_X_FORWARDED_FOR',     # Standard proxy header (Nginx, LBs)
    'HTTP_X_REAL_IP',           # Nginx's X-Real-IP
    'REMOTE_ADDR',              # Direct connection (last resort)
)

# Trust Docker-internal IPs as proxies so ipware reads X-Forwarded-For.
# In Docker, Nginx talks to Django via the bridge network (172.x.x.x),
# NOT 127.0.0.1 — so we must trust the entire private range.
IPWARE_TRUSTED_PROXY_LIST = [
    '127.0.0.1',
    '10.0.0.0/8',        # Docker overlay / DigitalOcean internal
    '172.16.0.0/12',     # Docker bridge networks (172.16–31.x.x)
    '192.168.0.0/16',    # Other private ranges
]

# Number of proxies between the client and Django.
# 0 = best-effort (ipware picks the leftmost public IP from X-Forwarded-For).
# Set to 1 ONLY if you have exactly one proxy (Nginx) AND no upstream LB/CDN.
# 0 is safer because it works whether or not there's a CDN in front.
IPWARE_TRUSTED_PROXY_COUNT = 0

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True
USE_X_FORWARDED_PORT = True

# ── Security headers (production only) ────────────────────────────────────────
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000          # 1 year
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_BROWSER_XSS_FILTER = True

X_FRAME_OPTIONS = 'DENY'

# ── Django admin (Jazzmin) ────────────────────────────────────────────────────
# The admin home is a custom dashboard: templates/admin/index.html + core/admin_dashboard.py.
JAZZMIN_SETTINGS = {
    "site_title": "Negromart Admin",
    "site_header": "Negromart",
    "site_brand": "Negromart",
    "welcome_sign": "Sign in to the Negromart admin",
    "copyright": "Negromart Inc.",
    # Top-bar search box (each needs search_fields on its ModelAdmin).
    "search_model": ["order.Order", "product.Product", "vendor.Vendor", "userauths.User"],
    "topmenu_links": [
        {"name": "Dashboard", "url": "admin:index"},
        {"name": "Orders", "url": "admin:order_order_changelist"},
        {"name": "View store", "url": SITE_URL, "new_window": True},
        {"name": "Two-step verification", "url": "/dashboard/negromart/2fa/recovery/"},
    ],
    # Day-to-day apps first, plumbing last.
    "order_with_respect_to": [
        "order", "product", "vendor", "payments", "userauths", "notification", "core",
        "newsletter", "address", "recommendation", "auth", "django_celery_beat",
        "social_django", "token_blacklist",
    ],
    "icons": {
        "order.Order": "fas fa-shopping-bag",
        "order.OrderProduct": "fas fa-list",
        "order.Shipment": "fas fa-truck",
        "order.TrackingEvent": "fas fa-map-marker-alt",
        "order.ReturnRequest": "fas fa-undo",
        "order.Cart": "fas fa-shopping-cart",
        "order.CartItem": "fas fa-cart-plus",
        "product.Product": "fas fa-box-open",
        "product.Variants": "fas fa-cubes",
        "product.ProductReview": "fas fa-star",
        "product.ReviewReport": "fas fa-flag",
        "product.Main_Category": "fas fa-sitemap",
        "product.Category": "fas fa-folder",
        "product.Sub_Category": "fas fa-folder-open",
        "product.Brand": "fas fa-tag",
        "product.FlashSale": "fas fa-bolt",
        "product.Coupon": "fas fa-ticket-alt",
        "product.Collection": "fas fa-layer-group",
        "product.Wishlist": "fas fa-heart",
        "vendor.Vendor": "fas fa-store",
        "vendor.VendorActivityLog": "fas fa-history",
        "payments.Payout": "fas fa-money-bill-wave",
        "payments.LedgerEntry": "fas fa-book",
        "payments.Payment": "fas fa-credit-card",
        "payments.VendorSubscription": "fas fa-id-card",
        "userauths.User": "fas fa-user",
        "auth.Group": "fas fa-users-cog",
        "notification.Notification": "fas fa-bell",
        "notification.SupportTicket": "fas fa-life-ring",
        "notification.ContactInquiry": "fas fa-envelope",
        "newsletter.Campaign": "fas fa-paper-plane",
        "newsletter.Subscriber": "fas fa-user-check",
    },
    "default_icon_parents": "fas fa-folder",
    "default_icon_children": "fas fa-circle",
    "related_modal_active": False,  # X_FRAME_OPTIONS = 'DENY' blocks the modal iframes
    "show_ui_builder": False,
    "custom_css": "admin/jazzmin_fixes.css",
}
