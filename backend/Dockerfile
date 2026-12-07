FROM ghcr.io/astral-sh/uv:0.11.9 AS uv
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY manage.py ./
COPY config ./config
COPY daily_ops ./daily_ops
RUN DJANGO_SECRET_KEY=build-time-static-files-only .venv/bin/python manage.py collectstatic --noinput \
    && chown -R 10001:10001 /app/staticfiles
USER 10001:10001
ENV DJANGO_PRODUCTION=True
ENV PATH="/app/.venv/bin:$PATH"
CMD ["sh", "-c", "exec gunicorn config.wsgi:application --bind 0.0.0.0:${PORT:-8080} --threads 4 --timeout 120 --no-control-socket --forwarded-allow-ips=''"]
