#!/bin/bash
set -euo pipefail

cd /opt/alertify/backend

if [[ ! -d venv ]]; then
  python3 -m venv venv
fi

venv/bin/pip install -r requirements.txt
venv/bin/alembic upgrade head

sudo systemctl restart alertify-api
sudo systemctl restart alertify-ingest
sudo systemctl restart alertify-worker
sudo systemctl restart alertify-forwarder

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS http://127.0.0.1:8000/health; then
    echo
    exit 0
  fi
  sleep 1
done
echo "API did not become healthy" >&2
exit 1
