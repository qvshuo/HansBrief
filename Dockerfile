FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY hansbrief ./hansbrief
COPY prompts ./prompts
COPY templates ./templates
COPY static ./static
COPY assets ./assets
COPY config.example.json README.md ./
RUN uv sync --frozen --no-dev --no-editable

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["uv", "run", "--no-sync", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["uv", "run", "--no-sync", "python", "-m", "hansbrief", "serve", "--host", "0.0.0.0", "--port", "8000"]
