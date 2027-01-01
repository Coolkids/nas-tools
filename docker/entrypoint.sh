#!/bin/sh
set -eu

cd "${WORKDIR:-/app/nas-tools}"

umask "${UMASK:-000}"

if [ "${1:-}" = "storage-only" ]; then
    /app/.venv/bin/python3 -m app.storage.bootstrap --storage-only
else
    /app/.venv/bin/python3 -m app.storage.bootstrap
fi
exec supervisord -c /tmp/nastool-supervisord.conf
