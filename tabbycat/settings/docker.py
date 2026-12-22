# ==============================================================================
# Docker
# ==============================================================================

import os

import dj_database_url

from .postgres_channels_cache import postgres_channel_layers, postgres_database_cache

# Production values (e.g. on Dokploy) come from the environment; SECRET_KEY and
# the email settings are read in core.py.
ALLOWED_HOSTS = os.environ['ALLOWED_HOSTS'].split(',') if os.environ.get('ALLOWED_HOSTS') else ['*']

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'tabbycat',
        'USER': 'tabbycat',
        'PASSWORD': 'tabbycat',
        'HOST': 'db',
        'PORT': 5432,  # Non-standard to prevent collisions,
    },
}

if os.environ.get('DATABASE_URL'):
    DATABASES['default'] = dj_database_url.parse(os.environ['DATABASE_URL'], conn_max_age=600)

if os.environ.get('TABBYCAT_USE_REDIS_CHANNELS_CACHE', '').lower() in ('1', 'true', 'yes'):
    redis_url = os.environ.get('REDIS_URL', 'redis://redis:6379').rstrip('/')
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': redis_url + '/1',  # db 1; channel layer uses db 0
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                'SOCKET_CONNECT_TIMEOUT': 5,
                'SOCKET_TIMEOUT': 60,
            },
        },
    }
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {
                'hosts': [{'address': redis_url, 'socket_timeout': 10}],
                'group_expiry': 10800,
            },
        },
    }
else:
    CACHES = postgres_database_cache()
    CHANNEL_LAYERS = postgres_channel_layers(DATABASES['default'])

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
if os.environ.get('CSRF_TRUSTED_ORIGINS'):
    CSRF_TRUSTED_ORIGINS = os.environ['CSRF_TRUSTED_ORIGINS'].split(',')

if os.environ.get('TAB_DIRECTOR_EMAIL'):
    TAB_DIRECTOR_EMAIL = os.environ['TAB_DIRECTOR_EMAIL']
