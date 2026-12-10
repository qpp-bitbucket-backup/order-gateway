from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse
from contextlib import asynccontextmanager
import copy
import logging

from app.core.config import settings
from app.core.database import create_db_and_tables
from app.core.monitoring import init_monitoring
from app.core.health import get_full_health_status
from app.core.auth_oneflow import (
    oneflow_algorithm_header,
    oneflow_authorization_header,
    oneflow_date_header,
)
from app.api import orders, products, files, clients, sync, users, webhooks, oms

# Global logging configuration
# Configure root logger so all modules (including app.api.orders) inherit uvicorn-style console output
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
# Suppress SQLAlchemy engine and pool logs
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy.engine.Engine").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    # Suppress SQLAlchemy logs after uvicorn logging setup
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine.Engine").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)

    # Startup: Initialize monitoring (Sentry + SkyWalking)
    init_monitoring()
    
    # Create database tables
    create_db_and_tables()
    # Shutdown: clean up resources here if ever needed
    yield


# Create FastAPI application with security documentation
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="""
QPMN Order Gateway API - Manages print orders, including validation, submission, and status tracking.

## Authentication

All API endpoints require OneFlow signed request headers.

### Required Headers
- `x-oneflow-authorization`: `Token:Signature`
- `x-oneflow-date`: ISO 8601 timestamp used when signing (e.g. `2026-01-01T12:00:00.000Z`)
- `x-oneflow-algorithm`: `SHA256`

### Signature
Sign the following string with HMAC-SHA256 using your Secret:
```
{HTTP_METHOD} {PATH} {TIMESTAMP}
```
Example:
```
GET /api/order 2026-01-01T12:00:00.000Z
```

### Getting Credentials
Contact QPMN support to obtain your Token and Secret.

### Using Swagger UI
1. Click **Authorize** and fill in all three headers.
2. `x-oneflow-date` must match the timestamp used to compute the signature.
3. Recompute `x-oneflow-authorization` for each endpoint because the signature includes HTTP method and path.

## Rate Limiting
- Per-client, enforced after successful authentication on the signed endpoints (OneFlow and OMS)
- Default: 20 requests/second; each client can override it (`rate_limit_rps`, 0 = unlimited)
- Exceeding the limit returns HTTP 429 with a `Retry-After` header

## Support
For API support, contact: itdev2@qpp.com
    """,
    docs_url="/docs",
    redoc_url=None,
    openapi_url="/openapi.json",
    lifespan=lifespan,
    openapi_tags=[
        {
            "name": "Orders",
            "description": "Order management operations including validation, submission, and tracking",
        },
        {
            "name": "Products",
            "description": "Product and SKU catalog operations",
        },
        {
            "name": "File Upload",
            "description": "File upload URL generation for print assets",
        },
        {
            "name": "Clients",
            "description": "API client credential management (requires x-admin-key)",
        },
        {
            "name": "Product Sync",
            "description": "Product synchronization from QPMN API (requires x-admin-key)",
        },
        {
            "name": "Products Admin",
            "description": "Product/SKU management operations (requires x-admin-key)",
        },
        {
            "name": "Health",
            "description": "Health check and status endpoints (no authentication required)",
        },
        {
            "name": "Order",
            "description": (
                "OMS operations on an order by sourceOrderId — cancel, or "
                "return a shipped order (requires OMS signed headers — same "
                "mechanism as OneFlow, per-client oms_token/oms_secret from "
                "the clients table)"
            ),
        },
    ],
)

@app.exception_handler(HTTPException)
async def siteflow_shaped_exception_handler(request: Request, exc: HTTPException):
    """FastAPI wraps ``HTTPException.detail`` under a ``"detail"`` key by
    default. When ``detail`` is already a SiteFlow-shaped error dict (see
    ``_siteflow_error()`` in app/api/orders.py — ``{"success": ..., "error": {...}}``),
    return it as-is instead of double-wrapping it.

    DEBUG: client-auth rejections (the ``X-Error-Code``-tagged
    HTTPExceptions the OneFlow/OMS signed-header auth raises) abort BEFORE
    the endpoint's own request logging runs — record the raw request body
    here so the full request is on record for those too."""
    if settings.DEBUG and (exc.headers or {}).get("X-Error-Code"):
        try:
            body = (await request.body()).decode("utf-8", errors="replace")
        except Exception:
            body = "<unreadable>"
        try:
            # Normalize JSON payloads into minified form; non-JSON bodies
            # (or decode failures) keep their raw form.
            body = json.dumps(json.loads(body), ensure_ascii=False, separators=(",", ":"))
        except Exception:
            pass
        logger.info(
            "[Auth] %s %s rejected (X-Error-Code=%s, HTTP %s) | Request body: %s",
            request.method,
            request.url.path,
            exc.headers.get("X-Error-Code"),
            exc.status_code,
            body,
        )
    if isinstance(exc.detail, dict) and "success" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)


# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(orders.router)
app.include_router(orders.jwt_router)
app.include_router(products.router)
app.include_router(products.jwt_router)
app.include_router(products.admin_router)
app.include_router(files.router)
app.include_router(clients.router)
app.include_router(clients.jwt_router)
app.include_router(sync.router)
app.include_router(sync.jwt_router)
app.include_router(users.router)
app.include_router(webhooks.router)
app.include_router(oms.router)


# ---------------------------------------------------------------------------
# Custom exception handler: convert FastAPI 422 validation errors to the
# SiteFlow-compatible format for POST /api/order only. All other endpoints
# keep FastAPI's default validation error shape.
# ---------------------------------------------------------------------------
@app.exception_handler(RequestValidationError)
async def order_creation_validation_handler(request: Request, exc: RequestValidationError):
    if request.url.path == "/api/order" and request.method == "POST":
        validations = []
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", []) if part != "body")
            validations.append({
                "path": loc or "body",
                "message": err.get("msg", "Invalid value"),
            })
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": {
                    "ofError": True,
                    "statusCode": 422,
                    "message": "Validation Failed",
                    "validations": validations,
                }
            },
        )
    # Default FastAPI behavior for all other endpoints. jsonable_encoder is
    # required because exc.errors() may carry non-serializable ctx objects
    # (e.g. the ValueError raised by a pydantic model_validator), which would
    # otherwise crash JSON serialization and turn the 422 into a 500.
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(exc.errors())},
    )


ONEFLOW_SECURITY = [
    {
        "OneFlowAuthorization": [],
        "OneFlowDate": [],
        "OneFlowAlgorithm": [],
    }
]


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )

    openapi_schema["components"]["securitySchemes"] = {
        "OneFlowAuthorization": {
            "type": "apiKey",
            "in": "header",
            "name": "x-oneflow-authorization",
            "description": oneflow_authorization_header.model.description,
        },
        "OneFlowDate": {
            "type": "apiKey",
            "in": "header",
            "name": "x-oneflow-date",
            "description": oneflow_date_header.model.description,
        },
        "OneFlowAlgorithm": {
            "type": "apiKey",
            "in": "header",
            "name": "x-oneflow-algorithm",
            "description": oneflow_algorithm_header.model.description,
        },
    }

    for path, path_item in openapi_schema.get("paths", {}).items():
        for method, operation in path_item.items():
            if not path.startswith("/api"):
                continue
            if method not in {"get", "post", "put", "patch", "delete", "options", "head", "trace"}:
                continue
            operation["security"] = ONEFLOW_SECURITY

    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi


def _get_filtered_openapi(allowed_tags, title=None, description=None, tag_groups=None):
    """Generate a filtered OpenAPI schema for a ReDoc page.

    Keeps only the operations whose tags intersect ``allowed_tags``; optionally
    overrides the info title/description so each ReDoc page can carry its own
    authentication notes. ``tag_groups`` (ReDoc's ``x-tagGroups`` extension)
    nests the kept tags under parent sections on the page — every kept tag
    must be listed in exactly one group or ReDoc drops it from the sidebar.
    """
    schema = copy.deepcopy(custom_openapi())
    filtered_paths = {}
    for path, path_item in schema.get("paths", {}).items():
        filtered_ops = {}
        for method, operation in path_item.items():
            if method not in {"get", "post", "put", "patch", "delete", "options", "head", "trace"}:
                continue
            op_tags = set(operation.get("tags", []))
            if op_tags & allowed_tags:
                filtered_ops[method] = operation
        if filtered_ops:
            filtered_paths[path] = filtered_ops
    schema["paths"] = filtered_paths
    schema["tags"] = [t for t in schema.get("tags", []) if t["name"] in allowed_tags]
    if title is not None:
        schema["info"]["title"] = title
    if description is not None:
        schema["info"]["description"] = description
    if tag_groups is not None:
        schema["x-tagGroups"] = tag_groups
    return schema


@app.get("/openapi_redoc.json", include_in_schema=False)
def openapi_redoc():
    """Filtered OpenAPI schema for ReDoc."""
    return _get_filtered_openapi({"Orders", "File Upload"})


@app.get("/redoc", include_in_schema=False, response_class=HTMLResponse)
def redoc():
    """ReDoc documentation - shows only Orders and File Upload APIs."""
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{settings.APP_NAME} - ReDoc</title>
        <meta charset="utf-8"/>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link href="https://fonts.googleapis.com/css?family=Montserrat:300,400,700|Roboto:300,400,700" rel="stylesheet">
        <style>body {{ margin: 0; padding: 0; }}</style>
    </head>
    <body>
        <redoc spec-url='/openapi_redoc.json'></redoc>
        <script src="https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"></script>
    </body>
    </html>
    """


OMS_REDOC_DESCRIPTION = """
OMS Cancel / Return API - cancel or return an order by `sourceOrderId` (no
`source_account` needed).

## Authentication

Both endpoints use the same signed-header mechanism as VFS, but with
**per-client OMS credentials** (`oms_token` / `oms_secret` stored on the
`clients` table — generated at client creation; rotate via the platform
API `/api/platform/clients/oms_secret`). VFS client tokens are NOT
accepted here; a client without OMS credentials cannot authenticate.

### Required Headers
- `x-oneflow-authorization`: `Token:Signature`
- `x-oneflow-date`: ISO 8601 timestamp used when signing (e.g. `2026-01-01T12:00:00.000Z`)
- `x-oneflow-algorithm`: `SHA256`

### Signature
Sign the following string with HMAC-SHA256 using the OMS Secret:
```
{HTTP_METHOD} {PATH} {TIMESTAMP}
```
Example:
```
POST /api/oms/order/ORD-123/cancel 2026-01-01T12:00:00.000Z
```

The signature must be recomputed for each endpoint (it includes the HTTP
method and path) and the timestamp must be within ±300 seconds of the server
clock.

## Status Rules
- **Cancel**: rejected once the order has entered production (`shipped`); an already-cancelled order is
  idempotently accepted with 200.
- **Return**: only `shipped` orders can be returned; an already-returning /
  return-completed (`returncompleted`) order is idempotently accepted with
  200. When `isFullReturn` is `false`, `items` (product SKU + quantity, at
  least one line) is required.

## Support
For API support, contact: itdev2@qpp.com
"""


@app.get("/openapi_oms.json", include_in_schema=False)
def openapi_oms():
    """Filtered OpenAPI schema for the OMS ReDoc page (OMS endpoints only)."""
    return _get_filtered_openapi(
        {"Order"},
        title=f"{settings.APP_NAME} - OMS API",
        description=OMS_REDOC_DESCRIPTION,
    )


@app.get("/oms-api-doc", include_in_schema=False, response_class=HTMLResponse)
def oms_redoc():
    """ReDoc documentation - shows only the OMS cancel / return APIs."""
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{settings.APP_NAME} - OMS API</title>
        <meta charset="utf-8"/>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link href="https://fonts.googleapis.com/css?family=Montserrat:300,400,700|Roboto:300,400,700" rel="stylesheet">
        <style>body {{ margin: 0; padding: 0; }}</style>
    </head>
    <body>
        <redoc spec-url='/openapi_oms.json'></redoc>
        <script src="https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"></script>
    </body>
    </html>
    """


@app.get("/health", tags=["Health"])
def health_check():
    """Health check endpoint - Monitors database and RabbitMQ connectivity."""
    health_status = get_full_health_status()
    
    status_code = 200 if health_status["status"] == "healthy" else 503
    
    return JSONResponse(
        status_code=status_code,
        content={
            "status": health_status["status"],
            "timestamp": health_status["timestamp"],
            "components": health_status["components"],
        },
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
    )
