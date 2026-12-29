from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List, Optional
from pathlib import Path
import tomllib


def _get_version() -> str:
    """Read version dynamically from pyproject.toml."""
    pyproject_path = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
        return data["project"]["version"]
    except (FileNotFoundError, KeyError):
        return "0.0.0"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Application
    APP_NAME: str = "Order Gateway API"
    APP_VERSION: str = _get_version()
    DEBUG: bool = True
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # Database (Split Configuration)
    DB_HOST: str = "localhost"
    DB_PORT: int = 3306
    DB_USERNAME: str = "order_user"
    DB_PASSWORD: str = "order_password"
    DB_NAME: str = "order_gateway"

    # Security & Authentication
    SECRET_KEY: str = "your-secret-key-here-change-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 30  # Password reset link validity
    # Reset link is built from the requesting host: <origin>/admin/reset-password.
    # PASSWORD_RESET_URL is only the fallback origin for contexts with no HTTP
    # request (Celery tasks, test scripts); PASSWORD_RESET_PATH is the admin
    # frontend route that consumes the token (?token=... appended).
    PASSWORD_RESET_URL: str = "http://localhost:8000"
    PASSWORD_RESET_PATH: str = "/admin/reset-password"

    # SendGrid Email Configuration
    SENDGRID_API_KEY: str = ""
    SENDGRID_FROM_EMAIL: str = "no-reply@order-gateway.com"
    SENDGRID_FROM_NAME: str = "Order Gateway"
    # Optional SendGrid Dynamic Transactional Template for the password reset
    # email (https://app.sendgrid.com/dynamic_templates). Empty = render the
    # local template in app/services/email_templates.py instead.
    SENDGRID_RESET_PASSWORD_TEMPLATE_ID: str = ""

    # Admin API key for client management endpoints
    ADMIN_API_KEY: str = "admin-api-key-change-in-production"

    # Per-client API rate limiting (enforced after successful authentication
    # on the OneFlow- and OMS-signed inbound endpoints; see app/core/rate_limit.py)
    CLIENT_RATE_LIMIT_ENABLED: bool = True
    CLIENT_RATE_LIMIT_RPS: int = 20  # Default req/s when clients.rate_limit_rps is NULL (0 = unlimited per client)

    # OneFlow auth legacy compatibility: also accept HMAC-SHA1 signatures
    # (40 hex chars) after the declared-SHA256 HMAC fails — some VFS
    # production clients still sign with SHA-1 while their header says
    # SHA256. Each SHA-1 acceptance is logged (WARNING) so the usage is
    # visible; turn this off once every client signs HMAC-SHA256.
    ONEFLOW_ALLOW_SHA1_SIGNATURES: bool = True

    # Default Admin User (seeded on first startup)
    DEFAULT_ADMIN_USERNAME: str = "admin"
    DEFAULT_ADMIN_EMAIL: str = "admin@order-gateway.com"
    DEFAULT_ADMIN_PASSWORD: str = "admin123"

    # HP PrintOS webhook credentials (for inbound webhooks)
    HP_CLIENT_ID: str = "hp-client-id-here"
    HP_CLIENT_SECRET: str = "hp-client-secret-here"

    # OMS HUB4 transport configuration (Baozun standard)
    OMS_APP_SECRET: str = ""
    OMS_SOURCE_APP: str = ""
    OMS_INTERFACE_TYPE: str = "1"
    OMS_STATUS_METHOD_NAME: str = "fc_qp_status_feedback"
    OMS_ADDRESS_METHOD_NAME: str = "fc_qp_getDeliveryInfo"
    # DEBUG-only OMS mock fallback: with DEBUG=true and OMS_MOCK_API_URL set,
    # OMS calls try the configured OMS_API_URL first and fall back to this
    # mock server (same HUB4 transport, signed with OMS_MOCK_APP_SECRET)
    # whenever the primary call fails or returns no correct data. Never used
    # when DEBUG=false.
    OMS_MOCK_API_URL: str = ""
    OMS_MOCK_APP_SECRET: str = ""
    # CORS
    ALLOWED_ORIGINS: List[str] = ["http://localhost:3000", "http://localhost:8080"]

    # Celery Configuration (RabbitMQ)
    CELERY_BROKER_URL: str = "amqp://guest:guest@localhost:5672//"
    CELERY_RESULT_BACKEND: str = "rpc://"

    # Celery Beat - Product Sync Schedule Configuration
    CELERY_BEAT_SYNC_ENABLED: bool = True
    CELERY_BEAT_SYNC_PRODUCT_INTERVAL_MINUTES: int = 5  # Sync products every N minutes

    # Celery Beat - Daily Sales Stats Schedule Configuration
    CELERY_BEAT_SALES_STATS_ENABLED: bool = True
    # UTC hour to run the daily sales stats aggregation. The Celery app runs in
    # UTC, so 17 = 01:00 Asia/Hong_Kong (UTC+8, no DST) — i.e. 1 AM HK time daily.
    CELERY_BEAT_SALES_STATS_HOUR: int = 17

    # QPMN API Configuration
    QPMN_API_URL: str = "https://stage.qpmarketnetwork.com/cgp-rest/api"
    QPMN_API_KEY: str = ""
    QPMN_OPEN_API_URL: str = "https://test-qpmn.qppdev.com/stage/cgp-rest/open-api/v1/"
    QPMN_PUSH_RETRY_COUNT: int = 5        # Max retry attempts when QPMN returns 503/timeout
    QPMN_PUSH_RETRY_COUNTDOWN: int = 900   # Base delay in seconds for exponential backoff
    QPMN_PUSH_RETRY_MAX_COUNTDOWN: int = 7200  # Max delay cap in seconds (2 hours)
    QPMN_PAYMENT_METHOD: str = "PayPal"      # Default payment method for QPMN orders

    # Tracking URL prefix for parallel-card orders: the shipping number
    # parsed from the order number is appended (URL-encoded) to this prefix
    # to build PlatformFullOrder.parallelCardShipment.trackingUrl.
    TRACKING_URL_PREFIX: str = "https://t.17track.net/en#nums="

    # QPMN release-platform routing (stage testing only): orders whose
    # sourceOrderId contains QPMN_RELEASE_ORDER_MARKER are created under the
    # simulated-production client (QPMN_RELEASE_STORE_ID in the clients
    # table — its store_key holds the release credential) and all QPMN
    # calls for that store use the release URLs below. Leave any value
    # empty to disable the feature entirely (production must not set it).
    QPMN_RELEASE_ORDER_MARKER: str = ""    # e.g. "-REL"
    QPMN_RELEASE_STORE_ID: str = ""        # store_id of the simulated-production client
    QPMN_RELEASE_API_URL: str = ""         # release platform base API URL
    QPMN_RELEASE_OPEN_API_URL: str = ""    # release platform open API URL

    # PDF Processing Configuration
    MODIFY_PDF_RESOLUTION: bool = False
    PDF_TARGET_WIDTH: float = 595.0  # A4 width in points (8.27 inches)
    PDF_TARGET_HEIGHT: float = 842.0  # A4 height in points (11.69 inches)
    # QPMN rejects design PDFs that are not a PDF/X standard
    # (PDF/X-1a:2001, PDF/X-1a:2003, PDF/X-3:2002, PDF/X-3:2003, PDF/X-4:2008).
    # Use PDF/X-4:2008 for RGB image content; X-1a flavors forbid RGB.
    PDF_CONVERT_TO_PDFX: bool = True
    PDF_X_STANDARD: str = "PDF/X-4:2008"
    # Render the split single-page design PDFs to PNG before QPMN upload
    # (parallel-card files are always watermarked to PNG regardless of this)
    CONVERT_TO_PNG: bool = False
    PDF_TO_PNG_DPI: int = 300

    # Brand label generation (order validation step): gated per client by
    # clients.enable_brand_label. When enabled, one PDF label per order line
    # item is generated (productName + SKU + quantity),
    # uploaded to the QPMN file library and recorded in order.files under
    # "label-{item_index}" keys — the push payload only reads
    # "{sku_id}-{item_index}" keys, so labels never enter the design payload.
    BRAND_LABEL_WIDTH_MM: float = 100.0
    BRAND_LABEL_HEIGHT_MM: float = 69.96
    # Packing slip ship-from block (one line per \n); empty leaves the
    # ship-from cell blank until configured per environment.
    BRAND_LABEL_SHIP_FROM: str = ""
    # Staging folder for packing documents. Files are generated under
    # {BRAND_LABEL_LOCAL_DIR}/packing/<source_order_id>/ and removed once
    # uploaded to QPMN; only failed uploads stay behind for inspection.
    BRAND_LABEL_LOCAL_DIR: str = "tmp"

    # OMS API Configuration
    OMS_API_URL: str = ""
    OMS_VALIDATE_RETRY_COUNT: int = 5       # Max retry attempts when OMS returns 503/timeout
    OMS_VALIDATE_RETRY_COUNTDOWN: int = 300  # Base delay in seconds for exponential backoff
    OMS_VALIDATE_RETRY_MAX_COUNTDOWN: int = 3600  # Max delay cap in seconds (1 hour)
    OMS_NOTIFY_RETRY_COUNT: int = 5         # Max retry attempts when OMS webhook returns 503/timeout
    OMS_NOTIFY_RETRY_COUNTDOWN: int = 300    # Base delay in seconds for exponential backoff
    OMS_NOTIFY_RETRY_MAX_COUNTDOWN: int = 3600  # Max delay cap in seconds (1 hour)
    VFS_NOTIFY_RETRY_COUNT: int = 5         # Max retry attempts when VFS postback returns 503/timeout
    VFS_NOTIFY_RETRY_COUNTDOWN: int = 300    # Base delay in seconds for exponential backoff
    VFS_NOTIFY_RETRY_MAX_COUNTDOWN: int = 3600  # Max delay cap in seconds (1 hour)
    # Whether an OMS-initiated cancellation also pushes a "cancelled"
    # postback to VFS. Off by default.
    OMS_CANCEL_NOTIFY_VFS: bool = False
    # Whether an internal cancellation (content-update recreate) notifies
    # BOTH VFS and OMS. On by default.
    CONTENT_CANCEL_NOTIFY: bool = True
    # Order status-change email notifications (SendGrid) — shorter retry
    # window than OMS/VFS postbacks: a delayed email is low-value, a lost
    # WARNING/ERROR one is not.
    EMAIL_NOTIFY_RETRY_COUNT: int = 3        # Max attempts for failed status-change notification emails
    EMAIL_NOTIFY_RETRY_COUNTDOWN: int = 60   # Base delay in seconds for exponential backoff
    EMAIL_NOTIFY_RETRY_MAX_COUNTDOWN: int = 900  # Max delay cap in seconds (15 minutes)
    # Admin panel base URL (no trailing slash). When set, order status
    # notification emails embed a "View Details" button linking to
    # {ADMIN_BASE_URL}/admin/orders/show/{order_id}; empty disables the button.
    ADMIN_BASE_URL: str = ""

    # New VFS parallel-card identification code (2026-12 rule change): VFS
    # now submits parallel cards with a sourceOrderId identical to the base
    # card's ("<OMS no>_S<shipment>", no "{sep}{version}" segment), so the
    # gateway detects them via items[].components[].attributes.packType —
    # any component whose packType equals this code marks the order as a
    # parallel card. The stored source_order_id is then constructed as
    # "{base}-{version}_S{shipping}" (version = sequential count of the
    # base's parallel cards), keeping every downstream rule (parent lookup,
    # cascade cancel, refund alerts, OMS orderNo tails) on the legacy id
    # format. Empty disables packType detection.
    PARALLEL_CARD_PACK_TYPE: str = "P99"

    # Alibaba Cloud OSS Configuration
    OSS_ACCESS_KEY_ID: str = "your-oss-access-key-id"
    OSS_ACCESS_KEY_SECRET: str = "your-oss-access-key-secret"
    OSS_ENDPOINT: str = "oss-cn-hangzhou.aliyuncs.com"  # e.g., oss-cn-hangzhou.aliyuncs.com
    OSS_BUCKET_NAME: str = "your-bucket-name"
    OSS_REGION: str = "cn-hangzhou"  # e.g., cn-hangzhou
    OSS_UPLOAD_EXPIRY_SECONDS: int = 3600  # Pre-signed URL expiry time (1 hour)
    OSS_DOWNLOAD_EXPIRY_SECONDS: int = 86400  # Download URL expiry time (24 hours)

    # Sentry Configuration
    SENTRY_DSN: str = ""
    SENTRY_TRACES_SAMPLE_RATE: float = 1.0
    SENTRY_ENVIRONMENT: str = "development"

    # SkyWalking Configuration
    SKYWALKING_ENABLED: bool = False
    SKYWALKING_SERVICE_NAME: str = "order-gateway"
    SKYWALKING_INSTANCE: str = "localhost"
    SKYWALKING_BACKEND_ADDRESS: str = "localhost:11800"

    @property
    def DATABASE_URL(self) -> str:
        """Construct database URL from individual components."""
        return f"mysql+pymysql://{self.DB_USERNAME}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}?charset=utf8mb4"

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)


settings = Settings()
