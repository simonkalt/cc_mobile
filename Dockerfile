# Python base image
FROM python:3.11-slim

# Prevent Python from writing .pyc files
ENV PYTHONDONTWRITEBYTECODE=1

# Ensure logs appear immediately
ENV PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /app

# Install system dependencies required by some Python packages
RUN apt-get update && apt-get install -y \
    build-essential \
    gcc \
    libffi-dev \
    libssl-dev \
    libxml2-dev \
    libxslt1-dev \
    libjpeg-dev \
    zlib1g-dev \
    libpq-dev \
    curl \
    git \
    ffmpeg \
    libsndfile1 \
    libcairo2 \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip
RUN pip install --upgrade pip

# Copy dependency list first so Docker caching works
COPY requirements.txt /tmp/requirements.txt

# CPU torch first so funasr does not install a CUDA wheel from PyPI.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir --upgrade-strategy only-if-needed -r /tmp/requirements.txt

# Copy the rest of the application
COPY . /app

# Optional: baked semver fallback when Atlas fields are absent (see API_APP_UPDATE_AND_VERSION.md)
ENV VERSION_JSON_PATH=/app/version.json

# Local docker-run.sh publishes 8675. Render ignores EXPOSE and scans $PORT.
EXPOSE 8675

# Secrets are NOT copied into the image (.dockerignore excludes .env / .secrets).
# - Local Docker: docker-run.sh mounts .secrets → /etc/secrets/.secrets
# - Render Docker: add Secret File with filename ".secrets" (app/core/env_loader.py)
# - Non-secret config: pass .env via --env-file (local) or Render env vars / .env bulk import

# Render injects PORT (usually 10000) and only routes to that port.
# Local Docker leaves PORT unset, so this stays on 8675.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8675}"]