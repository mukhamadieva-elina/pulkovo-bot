FROM python:3.14-slim-bookworm
ARG PIP_NO_INDEX=0

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 APP_DATA_DIR=/app/data
WORKDIR /app
RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --no-create-home app \
    && mkdir -p /app/data && chown app:app /app/data
COPY requirements.lock ./
RUN --mount=type=bind,source=deploy/wheels,target=/wheels \
    PIP_NO_INDEX=${PIP_NO_INDEX} pip install --no-cache-dir --find-links=/wheels -r requirements.lock
COPY deploy/ca/*.crt /usr/local/share/ca-certificates/
# The board omits its intermediate certificate. Verify it against system roots
# before making the missing chain available to Linux TLS clients.
RUN openssl verify -CAfile /etc/ssl/certs/ca-certificates.crt /usr/local/share/ca-certificates/*.crt \
    && update-ca-certificates
COPY --chown=app:app pulkovo ./pulkovo
COPY --chown=app:app bot.py admin.py ./
COPY --chown=app:app scripts/repair-reviewed-knowledge.py ./scripts/
COPY --chown=app:app deploy/knowledge-repairs-20261208.json ./deploy/
USER app
EXPOSE 8080
CMD ["uvicorn", "admin:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-proxy-headers"]
