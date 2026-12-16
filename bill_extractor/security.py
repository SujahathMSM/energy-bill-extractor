"""Security headers for every response.

The bundled UI keeps all of its script in /static/app.js, so the page's Content Security
Policy can forbid inline script: injected markup cannot run code. Inline styles stay allowed
because the result view sets widths and colours with style attributes; a style injection can
restyle the page but cannot read or send anything.
"""

_UI_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com",
        # blob: is the local preview of the file being uploaded; it never leaves the browser.
        "img-src 'self' data: blob:",
        "object-src blob:",
        "frame-src blob:",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

# FastAPI's /docs (Swagger UI) and /redoc load their bundles from jsDelivr and start them with
# an inline script.
_DOCS_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com",
        "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly",
        "worker-src 'self' blob:",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

# JSON and everything else: nothing may load, and nothing may frame it.
_API_CSP = "default-src 'none'; frame-ancestors 'none'"

_DOCS_PATHS = ("/docs", "/redoc")

_COMMON = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}

HSTS = "max-age=31536000; includeSubDomains"


def security_headers(path: str, https: bool) -> dict[str, str]:
    headers = dict(_COMMON)
    if path == "/" or path.startswith("/static/"):
        headers["Content-Security-Policy"] = _UI_CSP
    elif path.startswith(_DOCS_PATHS):
        headers["Content-Security-Policy"] = _DOCS_CSP
    else:
        headers["Content-Security-Policy"] = _API_CSP
    # Only over HTTPS: a browser ignores HSTS on plain HTTP, and sending it from a local
    # http://127.0.0.1 server would only confuse. Behind a proxy, uvicorn's
    # --proxy-headers turns X-Forwarded-Proto into the request scheme.
    if https:
        headers["Strict-Transport-Security"] = HSTS
    return headers
