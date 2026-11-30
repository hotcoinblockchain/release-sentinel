FROM python:3.12-slim-bookworm AS build

WORKDIR /build
COPY pyproject.toml setup.py README.md ./
COPY sentinel/ ./sentinel/
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir .

FROM python:3.12-slim-bookworm

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SENTINEL_DB_PATH=/data/db.sqlite3 \
    SENTINEL_DEBUG=0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 sentinel \
    && useradd --uid 10001 --gid sentinel --create-home sentinel \
    && install -d -o sentinel -g sentinel /data

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY manage.py ./

USER sentinel
EXPOSE 8000

CMD ["sh", "-ec", "python manage.py migrate --noinput && \
    python manage.py init_roles && \
    exec python manage.py runserver 0.0.0.0:8000 --noreload --insecure"]
