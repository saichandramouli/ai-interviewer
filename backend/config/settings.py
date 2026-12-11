import os
from pathlib import Path
from dotenv import load_dotenv
import dj_database_url

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from backend/.env if present, else fallback to project root .env
load_dotenv(BASE_DIR / '.env')
load_dotenv(BASE_DIR.parent / '.env')

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv(
    'DJANGO_SECRET_KEY',
    'django-insecure-default-local-dev-key-change-in-env'
)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv('DEBUG', 'True').lower() in ('true', '1', 'yes')

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
]
# Allow ngrok tunnel domains during local test dispatch
if '.ngrok-free.app' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.extend(['.ngrok-free.app', '.ngrok-free.dev', '.ngrok.io', '*'])


# Application definition

INSTALLED_APPS = [
    'daphne',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Third-party apps
    'channels',
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    # Local apps
    'accounts',
    'candidates',
    'jobs',
    'interviews',
    'evaluations',
    'operations',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'
ASGI_APPLICATION = 'config.asgi.application'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Custom User Model
AUTH_USER_MODEL = 'accounts.User'


# Database configuration
# Uses DATABASE_URL from .env (e.g. postgresql://ai_interviewer_user:password@localhost:5432/ai_interviewer_db)
DEFAULT_DB_URL = 'postgresql://ai_interviewer_user:localpassword@localhost:5432/ai_interviewer_db'
DATABASE_URL = os.getenv('DATABASE_URL', DEFAULT_DB_URL)

DATABASES = {
    'default': dj_database_url.parse(
        DATABASE_URL,
        conn_max_age=600,
        conn_health_checks=True,
    )
}


# REST Framework configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '1000/minute',
        'user': '2000/minute',
        'invitations': '60/minute',
    },
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
}


# SimpleJWT configuration
from datetime import timedelta
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=30),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'UPDATE_LAST_LOGIN': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',
}


# CORS configuration for local Vite frontend
CORS_ALLOWED_ORIGINS = [
    'http://localhost:5173',
    'http://127.0.0.1:5173',
]

CORS_ALLOW_CREDENTIALS = True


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

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static and Media files
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'


# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# Speech-to-Text (STT) Provider Configuration
STT_PROVIDER = os.getenv('STT_PROVIDER', 'mock')
DEEPGRAM_BASE_URL = os.getenv('DEEPGRAM_BASE_URL', 'https://api.deepgram.com/v1/listen')
DEEPGRAM_MODEL = os.getenv('DEEPGRAM_MODEL', 'nova-3')

# Text-to-Speech (TTS) Provider Configuration
TTS_PROVIDER = os.getenv('TTS_PROVIDER', 'mock')
NVIDIA_TTS_SERVER = os.getenv('NVIDIA_TTS_SERVER', 'grpc.nvcf.nvidia.com:443')
NVIDIA_TTS_FUNCTION_ID = os.getenv('NVIDIA_TTS_FUNCTION_ID', 'ddacc747-1269-4fab-bfd9-8f593dead106')
NVIDIA_TTS_VOICE = os.getenv('NVIDIA_TTS_VOICE', 'Chatterbox-Multilingual.en-US.Male')
NVIDIA_TTS_LANGUAGE = os.getenv('NVIDIA_TTS_LANGUAGE', 'en-US')
NVIDIA_TTS_TIMEOUT = float(os.getenv('NVIDIA_TTS_TIMEOUT', '25.0'))

# MeetStream API Configuration
MEETSTREAM_API_KEY = os.getenv('MEETSTREAM_API_KEY', '')
MEETSTREAM_BASE_URL = os.getenv('MEETSTREAM_BASE_URL', 'https://api.meetstream.ai')
MEETSTREAM_LIVE_TRANSCRIPT_WEBHOOK_SECRET = os.getenv('MEETSTREAM_LIVE_TRANSCRIPT_WEBHOOK_SECRET', '')
MEETSTREAM_WS_PRESENCE_TTL_SECONDS = int(os.getenv('MEETSTREAM_WS_PRESENCE_TTL_SECONDS', '20'))
MEETSTREAM_WS_HEARTBEAT_INTERVAL_SECONDS = float(os.getenv('MEETSTREAM_WS_HEARTBEAT_INTERVAL_SECONDS', '5.0'))
# 0 disables forced idle-disconnect on quiet healthy sockets (relies on Daphne autoPingTimeout + terminal cleanup)
MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS = float(os.getenv('MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS', '0'))
MEETSTREAM_MIN_INTERRUPT_WORDS = int(os.getenv('MEETSTREAM_MIN_INTERRUPT_WORDS', '3'))
MEETSTREAM_MIN_INTERRUPT_CHARS = int(os.getenv('MEETSTREAM_MIN_INTERRUPT_CHARS', '12'))
MEETSTREAM_INTERRUPT_DEBOUNCE_SECONDS = float(os.getenv('MEETSTREAM_INTERRUPT_DEBOUNCE_SECONDS', '1.5'))
MEETSTREAM_TURN_LOCK_TTL_SECONDS = int(os.getenv('MEETSTREAM_TURN_LOCK_TTL_SECONDS', '75'))
MEETSTREAM_TURN_LOCK_REQUIRE_REDIS = os.getenv('MEETSTREAM_TURN_LOCK_REQUIRE_REDIS', 'True').lower() in ('true', '1')
MEETSTREAM_AUDIO_PACING_FACTOR = float(os.getenv('MEETSTREAM_AUDIO_PACING_FACTOR', '0.80'))
MEETSTREAM_CANDIDATE_DEBOUNCE_SECONDS = float(os.getenv('MEETSTREAM_CANDIDATE_DEBOUNCE_SECONDS', '0.8'))
MEETSTREAM_WS_ALLOW_MISSING_ORIGIN = os.getenv('MEETSTREAM_WS_ALLOW_MISSING_ORIGIN', 'True').lower() in ('true', '1')
WS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        'WS_ALLOWED_ORIGINS',
        'http://127.0.0.1:8001,http://localhost:8001,http://127.0.0.1:5173,http://localhost:5173',
    ).split(',')
    if origin.strip() and origin.strip() != '*'
]

# Nemotron Dialogue Latency Configuration
NEMOTRON_TIMEOUT_SECONDS = float(os.getenv('NEMOTRON_TIMEOUT_SECONDS', '20.0'))
NEMOTRON_HISTORY_TURNS = int(os.getenv('NEMOTRON_HISTORY_TURNS', '4'))
NEMOTRON_MAX_TOKENS = int(os.getenv('NEMOTRON_MAX_TOKENS', '512'))
NEMOTRON_PLAN_MAX_TOKENS = int(os.getenv('NEMOTRON_PLAN_MAX_TOKENS', '4096'))

# Channel Layer Configuration
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
CHANNELS_CHANNEL_LAYER_BACKEND = os.getenv(
    'CHANNELS_CHANNEL_LAYER_BACKEND',
    'channels_redis.core.RedisChannelLayer'
)

if CHANNELS_CHANNEL_LAYER_BACKEND == 'channels.layers.InMemoryChannelLayer':
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels.layers.InMemoryChannelLayer',
        },
    }
else:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {
                'hosts': [{
                    'address': REDIS_URL,
                    'socket_timeout': 30,
                    'socket_connect_timeout': 10,
                    'health_check_interval': 15,
                }],
                'capacity': 1500,
                'channel_capacity': {
                    'meetstream_bridge_*': 1500,
                },
            },
        },
    }

# Celery Configuration
CELERY_TASK_ALWAYS_EAGER = os.getenv('CELERY_TASK_ALWAYS_EAGER', 'True').lower() in ('true', '1')
CELERY_TASK_EAGER_PROPAGATES = True
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', REDIS_URL)
CELERY_RESULT_BACKEND = os.getenv('CELERY_RESULT_BACKEND', REDIS_URL)

CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_ACCEPT_CONTENT = ['json']

# Task tracking and limits
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 120        # Hard limit 2 minutes
CELERY_TASK_SOFT_TIME_LIMIT = 90   # Soft limit 90 seconds
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_WORKER_CONCURRENCY = int(os.getenv('CELERY_WORKER_CONCURRENCY', '4'))
CELERY_TASK_DEFAULT_QUEUE = 'default'
CELERY_TASK_ROUTES = {
    'interviews.tasks.process_live_transcript_turn': {'queue': 'live_turns'},
    'interviews.tasks.trigger_initial_ai_greeting': {'queue': 'live_turns'},
    'interviews.generate_plan_task': {'queue': 'ai_planning'},
    'evaluations.tasks.*': {'queue': 'ai_planning'},
    'interviews.send_candidate_invitation_email_task': {'queue': 'default'},
    'interviews.tasks.reconcile_active_meetstream_bots': {'queue': 'default'},
}


# Email Configuration
EMAIL_BACKEND = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.console.EmailBackend' if DEBUG else 'django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = os.getenv('EMAIL_HOST', 'localhost')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', 587))
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True').lower() in ('true', '1', 't')
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', 'AI Interviewer <noreply@ai-interviewer.local>')

# Persistent, timestamped logging for Daphne, Celery, and interview lifecycle
LOG_DIR = BASE_DIR / 'logs'
LOG_DIR.mkdir(parents=True, exist_ok=True)
CELERY_WORKER_HIJACK_ROOT_LOGGER = False

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'timestamped': {
            'format': '[%(asctime)s] %(levelname)s [%(name)s:%(lineno)d] %(message)s',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'timestamped',
        },
        'daphne_file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOG_DIR / 'daphne.log'),
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 5,
            'encoding': 'utf-8',
            'delay': True,
            'formatter': 'timestamped',
        },
        'celery_file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOG_DIR / 'celery.log'),
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 5,
            'encoding': 'utf-8',
            'delay': True,
            'formatter': 'timestamped',
        },
        'app_file': {
            'class': 'logging.FileHandler',
            'filename': str(LOG_DIR / 'app.log'),
            'encoding': 'utf-8',
            'delay': True,
            'formatter': 'timestamped',
        },
    },
    'loggers': {
        'daphne': {
            'handlers': ['console', 'daphne_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'celery': {
            'handlers': ['console', 'celery_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'interviews': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
