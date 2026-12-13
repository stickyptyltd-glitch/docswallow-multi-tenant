#!/bin/bash
# DocSwallow Multi-Tenant Production Deployment for Oracle Cloud Free Tier
# Run on a fresh Ubuntu 22.04/24.04 as root
# Oracle Free Tier: 4 ARM Ampere cores, 24GB RAM, 200GB block volume

set -euo pipefail

APP_USER="docswallow"
APP_DIR="/opt/docswallow"
DATA_DIR="/var/lib/docswallow"
VENV_DIR="${APP_DIR}/venv"
SERVICE_NAME="docswallow-mt"

echo "=== DocSwallow Multi-Tenant Deployment (Oracle Free Tier) ==="
echo "App user: $APP_USER"
echo "App dir: $APP_DIR"
echo "Data dir: $DATA_DIR"

# 1. Create user
if ! id "$APP_USER" &>/dev/null; then
    useradd -r -s /bin/bash -d "$APP_DIR" -m "$APP_USER"
    echo "Created user: $APP_USER"
fi

# 2. Install system dependencies
apt-get update
apt-get install -y python3.13 python3.13-venv python3.13-dev \
    nginx sqlite3 libmagic1 git curl build-essential certbot python3-certbot-nginx

# 3. Create directory structure (multi-tenant)
mkdir -p "$APP_DIR" "$DATA_DIR"/{tenants,backups}
chown -R "$APP_USER:$APP_USER" "$APP_DIR" "$DATA_DIR"

# 4. Copy application code
echo "Copying application files..."
rsync -av --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='.git' --exclude='DocSwallow-Transfer*' --exclude='Desktop' \
    --exclude='website' --exclude='desktop-gui' --exclude='setup_*.py' \
    --exclude='update_*.py' --exclude='*.json' \
    --exclude='deploy_production.sh' --exclude='Dockerfile' --exclude='docker-compose*.yml' \
    --exclude='nginx.conf' --exclude='cloudflared' --exclude='DEPLOY.md' \
    --exclude='.env.example' --exclude='download_server.py' --exclude='setup_r2_downloads.sh' \
    /home/docswallow/ "$APP_DIR/"

chown -R "$APP_USER:$APP_USER" "$APP_DIR"

# 5. Create virtual environment and install dependencies
sudo -u "$APP_USER" bash << EOF
python3.13 -m venv "$VENV_DIR"
source "$VENV_DIR/bin/activate"
pip install --upgrade pip
pip install -r "$APP_DIR/requirements-lock.txt"
pip install gunicorn apscheduler stripe
EOF

# 6. Create production config with multi-tenant settings
cat > "$APP_DIR/.env.production" << 'ENVEOF'
# Multi-tenant base directory
DOCSWALLOW_TENANTS_ROOT=/var/lib/docswallow/tenants

# Master database (tenant registry)
DOCSWALLOW_MASTER_DB=/var/lib/docswallow/master.db

# General settings
DOCSWALLOW_MAX_UPLOAD_BYTES=52428800
DOCSWALLOW_SCAN_UPLOADS=true
DOCSWALLOW_DEFAULT_RETENTION_DAYS=365

# Security
SECRET_KEY=$(openssl rand -hex 32)

# Email verification (configure for production)
EMAIL_VERIFY_REQUIRED=false
SMTP_HOST=
SMTP_PORT=587
SMTP_USER=
SMTP_PASS=
EMAIL_FROM=noreply@docswallow.com

# Stripe (configure for production)
STRIPE_SECRET_KEY=
STRIPE_PUBLISHABLE_KEY=
STRIPE_WEBHOOK_SECRET=
STRIPE_PRICE_FREE=
STRIPE_PRICE_PRO=
STRIPE_PRICE_TEAM=
ENVEOF

chown "$APP_USER:$APP_USER" "$APP_DIR/.env.production"
chmod 600 "$APP_DIR/.env.production"

# 7. Initialize master database
sudo -u "$APP_USER" bash << EOF
source "$VENV_DIR/bin/activate"
cd "$APP_DIR"
export $(cat .env.production | xargs)
python -c "
from multi_tenant_app import init_master_db
init_master_db()
print('Master database initialized at /var/lib/docswallow/master.db')
"
EOF

# 8. Create systemd service for multi-tenant app
cat > "/etc/systemd/system/${SERVICE_NAME}.service" << 'SVC_EOF'
[Unit]
Description=DocSwallow Multi-Tenant Service
After=network.target

[Service]
Type=notify
User=docswallow
Group=docswallow
WorkingDirectory=/opt/docswallow
EnvironmentFile=/opt/docswallow/.env.production
ExecStart=/opt/docswallow/venv/bin/gunicorn \
    --bind 127.0.0.1:8765 \
    --workers 4 \
    --worker-class sync \
    --timeout 120 \
    --access-logfile /var/log/docswallow/access.log \
    --error-logfile /var/log/docswallow/error.log \
    multi_tenant_app:create_multi_tenant_app()
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

# Security hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/docswallow /var/log/docswallow

[Install]
WantedBy=multi-user.target
SVC_EOF

# 9. Create log directory
mkdir -p /var/log/docswallow
chown "$APP_USER:$APP_USER" /var/log/docswallow

# 10. Configure nginx for multi-tenant (wildcard subdomains)
cat > "/etc/nginx/sites-available/docswallow" << 'NGINX_EOF'
# Main domain and www
server {
    listen 80;
    server_name docswallow.com www.docswallow.com;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }

    location /health {
        proxy_pass http://127.0.0.1:8765/api/health;
        access_log off;
    }
}

# Wildcard subdomain routing for tenants (requires DNS wildcard *.docswallow.com)
server {
    listen 80;
    server_name *.docswallow.com;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
NGINX_EOF

ln -sf /etc/nginx/sites-available/docswallow /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

# 11. Install and configure cloudflared (for wildcard subdomain support)
if ! command -v cloudflared &>/dev/null; then
    echo "Installing cloudflared..."
    curl -L --output cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
    dpkg -i cloudflared.deb
    rm cloudflared.deb
fi

# Create cloudflared config
cat > "/etc/cloudflared/config.yml" << 'TUNNEL_EOF'
tunnel: docswallow-mt
credentials-file: /root/.cloudflared/<TUNNEL_ID>.json

ingress:
  - hostname: docswallow.com
    service: http://localhost:80
  - hostname: www.docswallow.com
    service: http://localhost:80
  - hostname: "*.docswallow.com"
    service: http://localhost:80
  - service: http_status:404
TUNNEL_EOF

# 12. Create cloudflared systemd service
cat > "/etc/systemd/system/cloudflared.service" << 'CF_SVC_EOF'
[Unit]
Description=Cloudflare Tunnel for DocSwallow Multi-Tenant
After=network.target

[Service]
Type=simple
User=root
ExecStart=/usr/local/bin/cloudflared tunnel --config /etc/cloudflared/config.yml run
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
CF_SVC_EOF

# 13. Setup certbot for SSL (run after DNS is configured)
cat > "/usr/local/bin/docswallow-ssl-setup" << 'SSL_EOF'
#!/bin/bash
# Run this after DNS is configured for docswallow.com and *.docswallow.com
certbot --nginx -d docswallow.com -d www.docswallow.com -d "*.docswallow.com" \
    --non-interactive --agree-tos --email admin@docswallow.com
SSL_EOF
chmod +x /usr/local/bin/docswallow-ssl-setup

# 14. Enable and start services
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" nginx cloudflared
systemctl start "$SERVICE_NAME" nginx

echo ""
echo "=== Deployment Complete ==="
echo ""
echo "Next steps:"
echo "1. Configure DNS in Cloudflare:"
echo "   - A record: docswallow.com -> <this server IP>"
echo "   - CNAME: www -> docswallow.com"
echo "   - CNAME: * -> docswallow.com (wildcard for tenant subdomains)"
echo "2. Run: cloudflared tunnel login"
echo "3. Run: cloudflared tunnel create docswallow-mt"
echo "4. Copy tunnel ID to /etc/cloudflared/config.yml"
echo "5. Run: cloudflared tunnel route dns docswallow-mt docswallow.com"
echo "6. Run: cloudflared tunnel route dns docswallow-mt www.docswallow.com"
echo "7. Run: cloudflared tunnel route dns docswallow-mt '*.docswallow.com'"
echo "8. Start tunnel: systemctl start cloudflared"
echo "9. Run SSL setup: /usr/local/bin/docswallow-ssl-setup"
echo ""
echo "Configure environment variables in /opt/docswallow/.env.production:"
echo "  - STRIPE_SECRET_KEY, STRIPE_PUBLISHABLE_KEY, STRIPE_WEBHOOK_SECRET"
echo "  - STRIPE_PRICE_FREE, STRIPE_PRICE_PRO, STRIPE_PRICE_TEAM"
echo "  - SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS"
echo "  - EMAIL_VERIFY_REQUIRED=true"
echo ""
echo "Check status:"
echo "  systemctl status $SERVICE_NAME"
echo "  journalctl -u $SERVICE_NAME -f"
echo ""
echo "App will be available at https://docswallow.com"
echo "Tenant subdomains: https://<subdomain>.docswallow.com"