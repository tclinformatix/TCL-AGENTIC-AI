#!/usr/bin/env bash
# One-time VPS setup for Nexora AI: the systemd, supervisor and nginx pieces the
# GitHub deploy (.github/workflows/deploy.yml) restarts but never creates.
#
#   sudo bash deploy/setup_server.sh
#
# Safe to re-run: units are rewritten, the nginx site is only created if absent
# (certbot edits it afterwards and that must not be undone).
set -euo pipefail

APP_DIR=/root/app/nexora/backend/nexora.ai
DOMAIN=ai-api.tclinformatix.com
PORT=8100                       # same port as local development
SERVICE=nexora-ai.tclinformatix # name the deploy workflow restarts
LOG_DIR=/var/log/nexora-ai

say()  { printf '\n==> %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "run as root (sudo bash $0)"
cd "$APP_DIR" || fail "$APP_DIR not found"

# --- Preconditions -------------------------------------------------------------
say "Checking the app directory"
[ -x venv/bin/uvicorn ] || fail "venv/bin/uvicorn missing - run: python3 -m venv venv && venv/bin/pip install -r requirements.txt"
[ -x venv/bin/celery ]  || fail "venv/bin/celery missing - run: venv/bin/pip install -r requirements.txt"
[ -f .env ]             || fail ".env missing in $APP_DIR"
grep -qE "^PROJECT_ENVIRONMENT=['\"]?production" .env \
    || fail "PROJECT_ENVIRONMENT in .env is not 'production'"
venv/bin/python manage.py check --deploy --fail-level ERROR >/dev/null \
    || fail "'manage.py check' failed - fix .env first (run it by hand to see why)"

# Port 8100 must be free, unless it is this service that already holds it.
if ! systemctl is-active --quiet "$SERVICE.service" \
   && ss -ltnH "( sport = :$PORT )" | grep -q .; then
    fail "port $PORT is already in use: $(ss -ltnpH "( sport = :$PORT )")"
fi
mkdir -p "$LOG_DIR"

# --- uvicorn under systemd --------------------------------------------------
# ASGI, not gunicorn/WSGI: the chat endpoint streams over SSE and holds a
# connection open for a whole generation.
say "Writing /etc/systemd/system/$SERVICE.service"
cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=Nexora AI API (uvicorn, $DOMAIN)
After=network.target

[Service]
User=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/uvicorn nexora_ai.asgi:application \\
    --host 127.0.0.1 --port $PORT --workers 3 \\
    --proxy-headers --forwarded-allow-ips 127.0.0.1 \\
    --timeout-keep-alive 75 --no-server-header
Restart=always
RestartSec=3
KillSignal=SIGINT
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now "$SERVICE.service"
systemctl restart "$SERVICE.service"

# --- Celery under supervisor --------------------------------------------------
say "Writing /etc/supervisor/conf.d/nexora-ai-celery.conf"
command -v supervisorctl >/dev/null || fail "supervisor is not installed (apt install supervisor)"
cat > /etc/supervisor/conf.d/nexora-ai-celery.conf <<EOF
[program:nexora-ai-celery-worker]
command=$APP_DIR/venv/bin/celery -A nexora_ai worker --loglevel=INFO --concurrency=2
directory=$APP_DIR
user=root
autostart=true
autorestart=true
startsecs=10
stopwaitsecs=60
stopasgroup=true
killasgroup=true
redirect_stderr=true
stdout_logfile=$LOG_DIR/celery-worker.log
stdout_logfile_maxbytes=20MB
stdout_logfile_backups=5

[program:nexora-ai-celery-beat]
command=$APP_DIR/venv/bin/celery -A nexora_ai beat --loglevel=INFO --pidfile=
directory=$APP_DIR
user=root
autostart=true
autorestart=true
startsecs=10
stopasgroup=true
killasgroup=true
redirect_stderr=true
stdout_logfile=$LOG_DIR/celery-beat.log
stdout_logfile_maxbytes=20MB
stdout_logfile_backups=5
EOF
supervisorctl reread
supervisorctl update
supervisorctl restart nexora-ai-celery-worker nexora-ai-celery-beat

# --- nginx ------------------------------------------------------------------
SITE=/etc/nginx/sites-available/$DOMAIN
if [ -e "$SITE" ]; then
    say "nginx site $SITE already exists - left as is"
else
    say "Writing nginx site $SITE"
    cat > "$SITE" <<EOF
server {
    listen 80;
    server_name $DOMAIN;

    # Attachments are capped at MAX_UPLOAD_BYTES (10 MB) by Django; leave headroom.
    client_max_body_size 15m;

    location /static/ {
        alias $APP_DIR/staticfiles/;
        expires 7d;
    }

    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Connection "";

        # Chat replies stream over SSE: buffering would hold the whole reply
        # back until the model finished.
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
EOF
    ln -sf "$SITE" "/etc/nginx/sites-enabled/$DOMAIN"
fi
nginx -t
systemctl reload nginx

# --- Smoke test ---------------------------------------------------------------
say "Smoke test"
sleep 3
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Host: $DOMAIN" "http://127.0.0.1:$PORT/" || true)
echo "uvicorn on 127.0.0.1:$PORT answered HTTP $code (any 2xx-4xx means it is up)"
systemctl --no-pager --lines=0 status "$SERVICE.service" | head -3
supervisorctl status | grep nexora-ai || true

say "Done. Remaining one-off steps:"
cat <<EOF
  1. DNS: add an A record  ai-api -> $(curl -s -4 --max-time 5 ifconfig.me || echo '<this server IP>')
  2. HTTPS, once DNS resolves:  certbot --nginx -d $DOMAIN --redirect
  3. Verify:  curl -I https://$DOMAIN/static/  and  venv/bin/python manage.py check_mesh --endpoint /api/auth/health/
EOF
