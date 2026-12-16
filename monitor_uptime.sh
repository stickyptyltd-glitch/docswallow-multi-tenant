#!/usr/bin/env bash
# DocSwallow multi-tenant uptime check.
# Verifies the SaaS health endpoint on the apex domain, the Railway URL, and
# the wildcard tenant host. Logs failures (timestamped) to stdout; the cron
# job appends stdout to uptime.log. Exits non-zero if any check fails.
# Override endpoints for testing: UPTIME_CHECK_URLS (space-separated).
set -u

URLS="${UPTIME_CHECK_URLS:-https://docswallow.com/api/health https://docswallow-multi-tenant-production.up.railway.app/api/health https://probe999.docswallow.com/api/health}"
fail=0

for url in $URLS; do
    body=$(curl -sS -m 15 "$url" 2>/dev/null) || body=""
    case "$body" in
        *'"status":"ok"'*) ;;
        *)
            echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) FAIL $url body=${body:0:120}"
            fail=1
            ;;
    esac
done

exit $fail
