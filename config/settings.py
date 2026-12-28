from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parent.parent

# .env 파일 자동 로드
try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / '.env')
except ImportError:
    pass

# -----------------------------------------------------------------------------
# Core
# -----------------------------------------------------------------------------
DJANGO_ENV = os.getenv("DJANGO_ENV", "development")  # development | production
DEBUG = os.getenv("DJANGO_DEBUG", "0") == "1" if DJANGO_ENV == "production" else True

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    # 개발 편의용(운영에서는 반드시 환경변수로 넣어야 함)
    SECRET_KEY = "dev-only-secret-key-change-me"

ALLOWED_HOSTS = os.getenv(
    "DJANGO_ALLOWED_HOSTS",
    "localhost,127.0.0.1"
).split(",")

# 프록시(nginx 등) 뒤에 있다면 필요할 수 있음 (확실하지 않음: 현재 구성)
USE_X_FORWARDED_HOST = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# -----------------------------------------------------------------------------
# Apps
# -----------------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    "orders.apps.OrdersConfig",
    "import_export",
    "django.contrib.humanize",
    "qms",
    "material",
    "admin_app.apps.AdminAppConfig",
    "shared_calendar.apps.SharedCalendarConfig",  # GLOW 공유캘린더 (SCM 화면 없음)
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",

    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# -----------------------------------------------------------------------------
# Database (권장: 운영은 sqlite 지양)
# -----------------------------------------------------------------------------
DB_ENGINE = os.getenv("DJANGO_DB_ENGINE", "sqlite3")

if DB_ENGINE == "sqlite3":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            "OPTIONS": {
                "timeout": 30,  # 잠금 대기 최대 30초 (백그라운드 스레드 충돌 방지)
            },
        }
    }
else:
    # 예: mysql / postgres 등 (환경변수로 주입)
    DATABASES = {
        "default": {
            "ENGINE": os.getenv("DJANGO_DB_DJANGO_ENGINE"),  # 예: django.db.backends.mysql
            "NAME": os.getenv("DJANGO_DB_NAME"),
            "USER": os.getenv("DJANGO_DB_USER"),
            "PASSWORD": os.getenv("DJANGO_DB_PASSWORD"),
            "HOST": os.getenv("DJANGO_DB_HOST", "127.0.0.1"),
            "PORT": os.getenv("DJANGO_DB_PORT", ""),
        }
    }

# -----------------------------------------------------------------------------
# Cache (DB 기반 - manage.py와 gunicorn 간 공유)
# -----------------------------------------------------------------------------
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
        'LOCATION': 'django_cache',
    }
}

# -----------------------------------------------------------------------------
# Auth / i18n
# -----------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "ko-kr"
TIME_ZONE = "Asia/Seoul"
USE_I18N = True
USE_TZ = True

# -----------------------------------------------------------------------------
# Static (WhiteNoise)
# -----------------------------------------------------------------------------
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# 개발 중 즉시 반영이 필요하면 STATICFILES_DIRS 사용
STATICFILES_DIRS = [
    BASE_DIR / "orders" / "static",
    # 필요 시 프로젝트 공용 static 추가:
    # BASE_DIR / "static",
]

# 운영에서는 Manifest 기반 캐시 권장
if DJANGO_ENV == "production":
    STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
    WHITENOISE_MAX_AGE = 31536000  # 1년
    WHITENOISE_IMMUTABLE_FILE_TEST = lambda path, url: "manifest" in url or ".hash" in url

# -----------------------------------------------------------------------------
# Media
# -----------------------------------------------------------------------------
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
# GLOW 자동 업데이트로 나눠 줄 새 판을 두는 서버 폴더 (shared_calendar/updates.py, git에 올리지 않음)
GLOW_RELEASE_DIR = Path(os.environ.get("GLOW_RELEASE_DIR") or BASE_DIR / "glow_releases")
# 권한을 확인한 뒤에만 내보내는 파일(회의 첨부 등). media와 달리 웹 서버가 직접 내주지 않는다
PRIVATE_FILE_ROOT = Path(os.getenv("PRIVATE_FILE_ROOT", BASE_DIR / "private_files"))

# 운영 스토리지 분기(명시적 플래그 권장)
USE_GDRIVE = os.getenv("USE_GDRIVE_STORAGE", "0") == "1"

if USE_GDRIVE:
    # 확실하지 않음: gdstorage 패키지/설정이 어떤 방식인지
    DEFAULT_FILE_STORAGE = "gdstorage.storage.GoogleDriveStorage"
    # GOOGLE_DRIVE_STORAGE_JSON_KEY_FILE = os.getenv("GOOGLE_DRIVE_STORAGE_JSON_KEY_FILE")
else:
    DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"

# -----------------------------------------------------------------------------
# Security (운영 강화)
# -----------------------------------------------------------------------------
CSRF_TRUSTED_ORIGINS = os.getenv(
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    "https://jem-scm.com,https://www.jem-scm.com"
).split(",")

if DJANGO_ENV == "production":
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    X_FRAME_OPTIONS = "DENY"
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"

# -----------------------------------------------------------------------------
# Project custom
# -----------------------------------------------------------------------------
LOGIN_REDIRECT_URL = "/login-success/"
LOGOUT_REDIRECT_URL = "/accounts/login/"
EMAIL_BACKEND = os.getenv("DJANGO_EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")

DATA_UPLOAD_MAX_MEMORY_SIZE = int(os.getenv("DJANGO_DATA_UPLOAD_MAX", "52428800"))
FILE_UPLOAD_MAX_MEMORY_SIZE = int(os.getenv("DJANGO_FILE_UPLOAD_MAX", "52428800"))
DATA_UPLOAD_MAX_NUMBER_FIELDS = 50000  # BOM 대량 데이터 처리용

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# -----------------------------------------------------------------------------
# 더존 아마란스10 ERP API 연동
# -----------------------------------------------------------------------------
ERP_ENABLED = os.getenv("ERP_ENABLED", "true").lower() == "true"
ERP_API_BASE_URL = os.getenv("ERP_API_BASE_URL", "https://gwa.jem-techno.co.kr")
ERP_API_CALLER_NAME = os.getenv("ERP_API_CALLER_NAME", "")
ERP_API_ACCESS_TOKEN = os.getenv("ERP_API_ACCESS_TOKEN", "")
ERP_API_HASH_KEY = os.getenv("ERP_API_HASH_KEY", "")
ERP_API_GROUP_SEQ = os.getenv("ERP_API_GROUP_SEQ", "")
ERP_COMPANY_CODE = os.getenv("ERP_COMPANY_CODE", "1000")
ERP_DIVISION_CODE = os.getenv("ERP_DIVISION_CODE", "1000")
ERP_DEFAULT_DEPT_CODE = os.getenv("ERP_DEFAULT_DEPT_CODE", "0630")
ERP_DEFAULT_EMP_CODE = os.getenv("ERP_DEFAULT_EMP_CODE", "20240601")

# ERP 입고 자동 동기화
ERP_AUTO_SYNC_ENABLED = True          # 자동 동기화 on/off
ERP_AUTO_SYNC_INTERVAL_MINUTES = 10   # 동기화 주기 (분)

# 한국은행 경제통계(ECOS) API: 시세·환율 조회 화면의 환율 수집용. 키는 서버 .env에만 둔다
ECOS_API_KEY = os.getenv("ECOS_API_KEY", "")
# 로그인 없이 보는 시세 화면(/market/<열쇠>/)의 주소 열쇠. 비어 있으면 그 화면은 열리지 않는다
MARKET_PUBLIC_KEY = os.getenv("MARKET_PUBLIC_KEY", "")

# Anthropic Claude API
ANTHROPIC_API_KEY = os.environ.get('ANTHROPIC_API_KEY', '')

# 이메일 설정 (SMTP)
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = 'mail.jem-techno.co.kr'
EMAIL_PORT = 25
EMAIL_USE_TLS = False
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = 'JEM SCM <jemscm@jem-techno.co.kr>'

