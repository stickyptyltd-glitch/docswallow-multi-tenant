# DocSwallow Multi-Tenant Dockerfile
FROM python:3.13-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    sqlite3 \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd -r -s /bin/bash -d /app -m docswallow

# Copy requirements first for caching
COPY requirements-lock.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements-lock.txt && \
    pip install --no-cache-dir gunicorn apscheduler stripe

# Copy application code
COPY multi_tenant_app.py .
COPY docswallow/ ./docswallow/

# Create data directories
RUN mkdir -p /data/tenants /data/backups && \
    chown -R docswallow:docswallow /app /data

USER docswallow

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8765/api/health || exit 1

CMD ["gunicorn", "--bind", "0.0.0.0:8765", "--workers", "4", "--timeout", "120", "multi_tenant_app:create_multi_tenant_app()"]