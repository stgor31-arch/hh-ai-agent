ARG PYTHON_BASE_IMAGE
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends novnc \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir \
       "fastapi>=0.115,<1" "uvicorn[standard]>=0.30,<1" \
       "redis>=5.2,<6" "aiohttp>=3.11,<4" "cryptography>=44,<46" \
    && useradd --uid 10003 --create-home --shell /usr/sbin/nologin hhgateway
WORKDIR /srv
COPY app ./app
COPY ops ./ops
USER 10003:10003
EXPOSE 8443
ENTRYPOINT ["python", "-m", "ops.hh_auth_runtime.gateway"]
