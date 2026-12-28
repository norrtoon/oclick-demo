FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

FROM base AS test
COPY requirements-dev.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
RUN ruff check app tests && pytest -q -p no:cacheprovider

FROM base AS runtime
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app && mkdir -p /app/data && chown app /app/data
USER app
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/health', timeout=3)"
CMD ["python", "-m", "app.demo", "--container"]
