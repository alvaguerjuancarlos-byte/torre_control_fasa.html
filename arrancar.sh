#!/usr/bin/env sh
# Arranque en Linux (detrás de un proxy HTTPS en el mismo servidor). Ver DESPLIEGUE.md.
cd "$(dirname "$0")"
[ -d .venv ] && . .venv/bin/activate
exec python -m uvicorn backend.main:app --host 127.0.0.1 --port "${PORT:-8000}" \
  --proxy-headers --forwarded-allow-ips=127.0.0.1
