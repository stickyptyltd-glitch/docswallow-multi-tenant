# DocSwallow Production Deployment

## Current production topology (2026-12-16)

The public multi-tenant SaaS is deployed on Railway (service
`docswallow-multi-tenant`), **not** via the Cloudflare Tunnel described below:

- `docswallow.com` (apex) — Railway custom domain `e59fff29-673c-42d1-9155-2d8d5024b683`,
  Cloudflare CNAME `@` → `ygbkkwnr.up.railway.app` (DNS-only, TTL 120), certificate valid.
- `*.docswallow.com` — tenant subdomains, Railway wildcard domain, CNAME `*` →
  `icco1xpt.up.railway.app` (DNS-only).
- `www.docswallow.com` — 301 redirect to the apex (Cloudflare dynamic redirect rule),
  because the Railway plan allows 2 custom domains per service (wildcard + apex).
- The tunnel (`a70c89b9-ff38-4f26-8ffd-874051c7297e.cfargotunnel.com`) and the local
  pilot behind it are untouched and remain reachable locally only.

Rollback to the pilot site: set the apex CNAME back to
`a70c89b9-ff38-4f26-8ffd-874051c7297e.cfargotunnel.com` (proxied) and delete the
`www` redirect rule in Cloudflare (zone rulesets, `http_request_dynamic_redirect` phase).

Uptime checks: `monitor_uptime.sh` (cron, every 5 min) verifies the apex, Railway,
and wildcard health endpoints and logs failures to `uptime.log`.

The rest of this document describes the single-user pilot deployment (Docker +
Cloudflare Tunnel), which is no longer the public entry point.

## Quick Start (Docker)

```bash
# 1. Clone/copy to your VPS
git clone <your-repo> /opt/docswallow
cd /opt/docswallow

# 2. Configure environment
cp .env.example .env
# Edit .env with your SECRET_KEY and CLOUDFLARE_TUNNEL_TOKEN

# 3. Get Cloudflare tunnel token
# Option A: Use existing tunnel
cloudflared tunnel token docswallow

# Option B: Create new tunnel
cloudflared tunnel login
cloudflared tunnel create docswallow
cloudflared tunnel route dns docswallow docswallow.com
cloudflared tunnel route dns docswallow www.docswallow.com
cloudflared tunnel token docswallow

# 4. Start
docker compose up -d

# 5. Get SSL cert (first run)
docker compose run --rm certbot certonly --webroot -w /var/www/certbot -d docswallow.com -d www.docswallow.com --email admin@docswallow.com --agree-tos --no-eff-email

# 6. Restart nginx to pick up certs
docker compose restart nginx
```

## Manual VPS Deployment

```bash
# Run as root on fresh Ubuntu 22.04/24.04
curl -fsSL https://raw.githubusercontent.com/your-repo/deploy_production.sh | bash
# Or copy deploy_production.sh and run it
```

## Cloudflare Tunnel Setup

You already have a tunnel configured (CNAME → `a70c89b9-...cfargotunnel.com`). 

**If using existing tunnel credentials:**
1. Copy `cert.json` (credentials) to `/etc/cloudflared/` or `./cloudflared/`
2. Update `cloudflared/config.yml` with correct tunnel ID
3. Start tunnel

**If creating new tunnel:**
```bash
cloudflared tunnel login
cloudflared tunnel create docswallow
cloudflared tunnel route dns docswallow docswallow.com
cloudflared tunnel route dns docswallow www.docswallow.com
```

## Required DNS Records (Cloudflare Dashboard)

| Type | Name | Target | Proxy |
|------|------|--------|-------|
| CNAME | @ | docswallow.cfargotunnel.com | Proxied |
| CNAME | www | docswallow.cfargotunnel.com | Proxied |

## Verification

```bash
# Check app health
curl https://docswallow.com/health

# Check services
docker compose ps
systemctl status docswallow nginx cloudflared

# View logs
docker compose logs -f docswallow
journalctl -u docswallow -f
```

## Data Persistence

- **SQLite DB**: `/var/lib/docswallow/docswallow.db` (docker: `docswallow_data` volume)
- **File storage**: `/var/lib/docswallow/originals/` (content-addressed by SHA-256)
- **Backups**: `/var/lib/docswallow/backups/`
- **Inbox**: `/var/lib/docswallow/inbox/`

## Backup Strategy

```bash
# Automated backup (add to crontab)
0 2 * * * /opt/docswallow/venv/bin/python -m docswallow.service backup --data-dir /var/lib/docswallow --archive /var/lib/docswallow/backups/docswallow-$(date +%F).tar
```

## Security Notes

- Change `SECRET_KEY` in production
- Use strong passwords for any admin accounts
- Keep `cloudflared` credentials secure
- Regularly update base images: `docker compose pull && docker compose up -d`
- Monitor logs for suspicious activity