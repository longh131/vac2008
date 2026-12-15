#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -f .env ]]; then
  echo "Missing .env. Copy .env.example and edit it." >&2
  exit 1
fi

if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git pull --ff-only
fi

docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --force-recreate web

for _ in $(seq 1 30); do
  if docker exec vac2008_web curl -fsS http://localhost:8000/health >/dev/null; then
    echo "vac2008_web is up."
    mkdir -p /opt/vac2008/logs
    chmod 775 /opt/vac2008/logs || true
    touch /opt/vac2008/logs/crawl.log /opt/vac2008/logs/digest.log || true
    cron_tmp=$(mktemp)
    (crontab -l 2>/dev/null || true) \
      | grep -v "vac2008_web python -m jobs." \
      | grep -v "^CRON_TZ=America/Chicago" \
      | grep -v "Ubuntu cron ignores" \
      > "$cron_tmp" || true
    cat >> "$cron_tmp" <<'EOF'
# Ubuntu cron ignores CRON_TZ. Use UTC = Chicago CST +6h.
30 11 * * * docker exec vac2008_web python -m jobs.crawl >> /opt/vac2008/logs/crawl.log 2>&1
0 13 * * * docker exec vac2008_web python -m jobs.digest >> /opt/vac2008/logs/digest.log 2>&1
EOF
    crontab "$cron_tmp"
    rm -f "$cron_tmp"
    echo "Daily crawl is scheduled for 11:30 UTC (05:30 America/Chicago during CST)."
    exit 0
  fi
  sleep 2
done

echo "vac2008_web did not become healthy" >&2
exit 1
