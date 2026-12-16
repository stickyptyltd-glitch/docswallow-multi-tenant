# DocSwallow Multi-Tenant Dockerfile (Railway / Docker)
# libmagic1 is required by python-magic (docswallow/storage.py).
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    sqlite3 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-railway.txt ./
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements-railway.txt

COPY multi_tenant_app.py ./
COPY docswallow/ ./docswallow/

RUN mkdir -p /data/tenants

EXPOSE 8765

CMD gunicorn --bind 0.0.0.0:${PORT:-8765} --workers 2 --timeout 120 'multi_tenant_app:create_multi_tenant_app()'
