# DocSwallow Production Deployment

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