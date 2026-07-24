FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        chromium \
        novnc \
        tini \
        websockify \
        x11vnc \
        xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "aiohttp==3.11.18" "playwright==1.52.0" \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin hhbrowser

WORKDIR /opt/hh-browser
COPY --chown=10001:10001 session_agent.py entrypoint.sh ./
RUN chmod 0555 entrypoint.sh session_agent.py \
    && mkdir -p /run/hh /tmp/hh-profile \
    && chown 10001:10001 /run/hh /tmp/hh-profile

USER 10001:10001
EXPOSE 6080 8765
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/hh-browser/entrypoint.sh"]
