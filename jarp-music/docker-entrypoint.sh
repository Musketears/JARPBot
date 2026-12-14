#!/bin/sh
# A bind-mounted ./data is created by Docker as root (or owned by whatever uid the host user
# has), so the unprivileged bot user may not be able to write to it. Fix that, then drop root.
set -e
if [ "$(id -u)" = "0" ]; then
    chown -R bot:bot "${DATA_DIR:-/data}"
    exec setpriv --reuid=bot --regid=bot --init-groups "$@"
fi
exec "$@"
