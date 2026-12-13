#!/bin/bash
# Setup Cloudflare R2 for DocSwallow downloads
# Run this once to create bucket and upload files

set -euo pipefail

# Configuration - SET THESE
R2_ACCOUNT_ID="your-account-id"          # From Cloudflare dashboard
R2_ACCESS_KEY_ID="your-access-key"       # From R2 API tokens
R2_SECRET_ACCESS_KEY="your-secret-key"   # From R2 API tokens
R2_BUCKET="docswallow-downloads"
R2_PUBLIC_DOMAIN="downloads.docswallow.com"  # Custom domain for R2 (optional)

# Files to upload
FILES=(
    "/home/docswallow/website/DocSwallow-Linux-Pilot-RC3.zip"
    "/home/docswallow/website/DocSwallow-Linux-Pilot-RC3.zip.sig"
    "/home/docswallow/website/docswallow-pilot-signing-key.asc"
)

echo "=== Cloudflare R2 Setup for DocSwallow Downloads ==="
echo "Bucket: $R2_BUCKET"
echo "Account: $R2_ACCOUNT_ID"
echo ""

# Check credentials
if [[ "$R2_ACCOUNT_ID" == "your-account-id" ]]; then
    echo "ERROR: Please edit this script and set your R2 credentials"
    echo "Get them from: Cloudflare Dashboard > R2 > Manage R2 API tokens"
    exit 1
fi

# Install rclone if not present
if ! command -v rclone &>/dev/null; then
    echo "Installing rclone..."
    curl https://rclone.org/install.sh | sudo bash
fi

# Configure rclone for R2
echo "Configuring rclone..."
rclone config create r2 s3 \
    provider Cloudflare \
    env_auth false \
    access_key_id "$R2_ACCESS_KEY_ID" \
    secret_access_key "$R2_SECRET_ACCESS_KEY" \
    endpoint "https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com" \
    region auto \
    acl private

# Create bucket
echo "Creating bucket: $R2_BUCKET"
rclone mkdir "r2:$R2_BUCKET" 2>/dev/null || echo "Bucket may already exist"

# Upload files
echo "Uploading files..."
for file in "${FILES[@]}"; do
    filename=$(basename "$file")
    echo "  Uploading $filename..."
    rclone copyto "$file" "r2:$R2_BUCKET/$filename" --progress
done

# Set public read policy (optional - for direct downloads)
echo "Setting public read access..."
cat > /tmp/r2-policy.json << EOF
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "PublicRead",
            "Effect": "Allow",
            "Principal": "*",
            "Action": ["s3:GetObject"],
            "Resource": ["arn:aws:s3:::$R2_BUCKET/*"]
        }
    ]
}
EOF
rclone rcat "r2:$R2_BUCKET/.policy" < /tmp/r2-policy.json 2>/dev/null || true

# Verify uploads
echo ""
echo "Verifying uploads:"
rclone ls "r2:$R2_BUCKET"

echo ""
echo "=== Done! ==="
echo ""
echo "Download URLs:"
for file in "${FILES[@]}"; do
    filename=$(basename "$file")
    echo "  https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com/$R2_BUCKET/$filename"
done
echo ""
echo "If you configured a custom domain (CNAME to <account>.r2.cloudflarestorage.com):"
for file in "${FILES[@]}"; do
    filename=$(basename "$file")
    echo "  https://$R2_PUBLIC_DOMAIN/$filename"
done
echo ""
echo "Update your website download links to use the R2 URLs for CDN delivery."