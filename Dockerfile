FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8790

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir ".[yaml,saas]" \
    && useradd --create-home --shell /bin/sh tradegate \
    && chown -R tradegate:tradegate /app

USER tradegate

EXPOSE 8790

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8790\")}/healthz', timeout=3)"

CMD ["sh", "-c", "tradegate ui --host 0.0.0.0 --port ${PORT:-8790} --no-browser --multi-session --max-sessions ${TRADEGATE_MAX_SESSIONS:-256}"]
