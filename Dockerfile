# The web app only: the pipeline runs where the raw archive and the local LLM are, and writes to the
# same database (deploy/README.md). Small on purpose: the host has little memory to spare.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY config ./config
RUN pip install . && useradd --system --uid 10001 fructus && mkdir -p /app/data && chown fructus /app/data

# config/ is read from FRUCTUS_ROOT; data/ only caches primary documents fetched from SEC for the viewer
ARG CODE_VERSION=unknown
ENV FRUCTUS_ROOT=/app FRUCTUS_ARCHIVE=0 CODE_VERSION=${CODE_VERSION}
USER fructus
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
CMD ["uvicorn", "fructus.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--proxy-headers"]
