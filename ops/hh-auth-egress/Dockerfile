ARG PYTHON_BASE_IMAGE
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN useradd --uid 10004 --create-home --shell /usr/sbin/nologin hhegress
WORKDIR /srv
COPY ops ./ops
USER 10004:10004
EXPOSE 8080
ENTRYPOINT ["python", "-m", "ops.hh_auth_runtime.egress_proxy"]
