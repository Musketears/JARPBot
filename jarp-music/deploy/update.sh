#!/usr/bin/env bash
# Keep a server up to date. Run from cron, e.g. every 15 minutes:
#   */15 * * * * cd /opt/jarp-music && ./deploy/update.sh >> data/update.log 2>&1
#
# Each run:
#   1. Fetches the latest compose.yaml and this script from GitHub. (Server-specific changes
#      belong in compose.override.yaml, which is never touched.)
#   2. Pulls the latest image.
#   3. If anything changed, restarts the bot, unless a song is playing. Then it waits for a
#      later run, up to MAX_DEFER_HOURS, after which it restarts anyway.
#
# Roll back by pinning BOT_IMAGE=ghcr.io/musketears/jarp-music:<commit sha> in .env.
set -euo pipefail
cd "$(dirname "$0")/.."

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/Musketears/JARPBot/main/jarp-music}"
MAX_DEFER_HOURS="${MAX_DEFER_HOURS:-6}"
PENDING=data/.update-pending   # holds the time the first deferred update was found
BUSY=data/playing              # touched every 30s by the bot while a song is playing

log() { echo "$(date '+%F %T') $*"; }
mkdir -p data deploy

# Replace $1 with the GitHub copy if it differs. Returns 0 if the file changed.
refresh() {
    local file=$1 new="$1.new"
    if ! curl -fsSL --max-time 30 "$REPO_RAW/$file" -o "$new" || [ ! -s "$new" ]; then
        log "could not fetch $file; keeping the current one"
        rm -f "$new"; return 1
    fi
    if cmp -s "$new" "$file"; then rm -f "$new"; return 1; fi
    if [ "$file" = compose.yaml ]; then
        overrides=(); [ -f compose.override.yaml ] && overrides=(-f compose.override.yaml)
        if ! docker compose -f "$new" "${overrides[@]}" config --quiet; then
            log "fetched compose.yaml is invalid; keeping the current one"
            rm -f "$new"; return 1
        fi
    fi
    [ -x "$file" ] && chmod +x "$new"
    mv "$new" "$file"   # a new file, so a running copy of this script is unaffected
    log "updated $file"
}

changed=false
refresh compose.yaml && changed=true
refresh deploy/update.sh || true   # takes effect on the next run

docker compose pull --quiet --ignore-pull-failures

# Is the running bot on an older image than the one just pulled?
cid=$(docker compose ps -q bot 2>/dev/null || true)
if [ -z "$cid" ]; then
    changed=true
else
    running=$(docker inspect -f '{{.Image}}' "$cid")
    ref=$(docker inspect -f '{{.Config.Image}}' "$cid")
    latest=$(docker image inspect -f '{{.Id}}' "$ref" 2>/dev/null || echo "$running")
    [ "$running" != "$latest" ] && changed=true
fi

if [ "$changed" = false ] && [ ! -f "$PENDING" ]; then
    exit 0
fi
[ -f "$PENDING" ] || date +%s > "$PENDING"

# Hold the restart while music is playing (the bot touches $BUSY every 30s while it is).
if [ -n "$cid" ] && [ -f "$BUSY" ] && [ $(( $(date +%s) - $(stat -c %Y "$BUSY") )) -lt 90 ]; then
    waited=$(( $(date +%s) - $(cat "$PENDING") ))
    if [ "$waited" -lt $(( MAX_DEFER_HOURS * 3600 )) ]; then
        log "update ready but music is playing; will retry (waiting $(( waited / 60 )) min so far)"
        exit 0
    fi
    log "music has been playing for over ${MAX_DEFER_HOURS}h; restarting anyway"
fi

docker compose up -d --remove-orphans
rm -f "$PENDING"
docker image prune -f > /dev/null
log "bot restarted on $(docker inspect -f '{{index .Config.Labels "org.jarp.yt-dlp"}}' \
    "$(docker compose ps -q bot)" 2>/dev/null | sed 's/^/yt-dlp /')"
