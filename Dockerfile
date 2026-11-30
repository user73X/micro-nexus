FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    NEXUS_DATA_DIR=/data \
    NEXUS_MODULES_DIR=/app/modules \
    NEXUS_HOST=0.0.0.0 \
    NEXUS_PORT=8080

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir setuptools wheel \
    && pip install --no-cache-dir --no-build-isolation .

COPY modules ./modules
RUN mkdir -p /data

EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["nexus", "serve"]
