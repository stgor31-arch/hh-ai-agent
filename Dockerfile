# syntax=docker/dockerfile:1.7
FROM mcr.microsoft.com/playwright/python:v1.60.0-noble AS wheels

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY requirements.txt .
RUN python -m pip wheel --wheel-dir /wheels -r requirements.txt

FROM mcr.microsoft.com/playwright/python:v1.60.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update \
    && apt-get install -y --no-install-recommends age ca-certificates curl dumb-init postgresql-client util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && python -m venv /opt/venv

COPY --from=wheels /wheels /wheels
COPY requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install --no-index --find-links=/wheels -r /tmp/requirements.txt \
    && rm -rf /wheels /tmp/requirements.txt

WORKDIR /app
COPY --chown=pwuser:pwuser . /app
RUN chmod 0555 /app/ops/run-with-heartbeat.sh /app/ops/backup.sh /app/ops/restore-check.sh

USER pwuser
ENTRYPOINT ["dumb-init", "--"]
CMD ["uvicorn", "app.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=172.20.0.0/24"]
