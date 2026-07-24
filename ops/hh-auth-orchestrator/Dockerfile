ARG PYTHON_BASE_IMAGE
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends docker.io \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir \
    "fastapi>=0.115,<1" "uvicorn[standard]>=0.30,<1" \
    "redis>=5.2,<6" "cryptography>=44,<46" \
    && useradd --uid 10002 --create-home --shell /usr/sbin/nologin hhorchestrator
WORKDIR /srv
COPY app ./app
COPY ops ./ops
RUN mkdir -p /var/lib/hh && chown 10002:10002 /var/lib/hh
USER 10002:10002
EXPOSE 8099
ENTRYPOINT ["python", "-m", "ops.hh_auth_runtime.orchestrator_api"]
