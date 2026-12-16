# Runs on amd64 and arm64 (e.g. a Raspberry Pi 5): all dependencies ship wheels for both.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000

# Proxies whose X-Forwarded-For/-Proto uvicorn believes. "*" suits hosts like Render, whose
# proxy addresses are not published; narrow it to your proxy's address when you know it, so
# clients cannot forge their IP to dodge per-IP rate limits (per-key limits are unaffected).
ENV FORWARDED_ALLOW_IPS="*"

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY bill_extractor ./bill_extractor
# [heic] adds iPhone photo support. Bills are processed in memory; nothing is written to disk.
RUN pip install ".[heic]" && useradd --create-home --uid 10001 app

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health')"

# PORT is set by hosts such as Render and Fly.io; 8000 otherwise.
CMD ["sh", "-c", "exec uvicorn bill_extractor.api:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --no-server-header"]
