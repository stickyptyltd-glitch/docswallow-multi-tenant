#!/bin/bash
# Generate all secrets for DocSwallow Railway deployment
# Run this locally, then copy outputs to Railway Variables

echo "=== DocSwallow Railway Secrets Generator ==="
echo ""

# Flask secret key
SECRET_KEY=$(openssl rand -hex 32)
echo "SECRET_KEY=$SECRET_KEY"

# Admin API token (for /admin/* endpoints)
ADMIN_TOKEN=$(openssl rand -hex 32)
echo "DOCSWALLOW_ADMIN_TOKEN=$ADMIN_TOKEN"

# Admin GUI demo password (optional, defaults to fake-owner-password-123)
ADMIN_GUI_PASSWORD=$(openssl rand -base64 18 | tr -d "=+/" | cut -c1-16)
echo "DOCSWALLOW_ADMIN_GUI_DEMO_PASSWORD=$ADMIN_GUI_PASSWORD"

# Stripe webhook secret (generate locally, then configure in Stripe Dashboard)
WEBHOOK_SECRET=$(openssl rand -hex 32)
echo "STRIPE_WEBHOOK_SECRET=whsec_$WEBHOOK_SECRET"

echo ""
echo "=== Next Steps ==="
echo "1. Add all above to Railway Variables (Settings → Variables)"
echo "2. Create Stripe products/prices and add Price IDs:"
echo "   STRIPE_PRICE_FREE=price_xxx"
echo "   STRIPE_PRICE_PRO=price_xxx"
echo "   STRIPE_PRICE_TEAM=price_xxx"
echo "3. Add SMTP credentials (SendGrid/Mailgun/Postmark):"
echo "   SMTP_HOST=smtp.sendgrid.net"
echo "   SMTP_USER=apikey"
echo "   SMTP_PASS=SG.xxx"
echo "   EMAIL_FROM=noreply@yourdomain.com"
echo "4. Add Stripe API keys:"
echo "   STRIPE_SECRET_KEY=sk_live_xxx"
echo "   STRIPE_PUBLISHABLE_KEY=pk_live_xxx"
echo "5. Configure Stripe webhook endpoint:"
echo "   https://your-app.railway.app/stripe/webhook"
echo "6. Add Railway volume mount: /data"
echo "7. Deploy!"