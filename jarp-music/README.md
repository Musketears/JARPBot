# jarp-music

The JARPBot music bot, on its own, in a Docker container. It replaces `musicBot2/` for music.
The games (gacha, slots, griddy…) aren't included.

## Run it

```bash
cp .env.example .env      # put DISCORD_TOKEN in it
docker compose up -d
docker compose logs -f bot
```

Data (database, audio cache) lives in `./data`. Delete the container whenever you like; `./data` stays.

To bring over the old stats and playlists, stop musicBot2 and copy its database. No conversion needed:

```bash
mkdir -p data && cp ../musicBot2/bot_data.db data/bot_data.db
```

### VPN (optional)

Without VPN settings, downloads go out directly. To route **only YouTube downloads** through Mullvad
(Discord traffic never uses the VPN):

1. Get a WireGuard config from mullvad.net (Account → WireGuard configuration) and copy `PrivateKey` and `Address`.
2. Uncomment the VPN block in `.env` and fill those in.
3. `docker compose up -d`. The `vpn` container (gluetun) starts and the bot downloads through it.

Check it in Discord with `!ip`: it shows the IP downloads come from and whether it's a Mullvad exit.

**More regions:** copy `compose.override.example.yaml` to `compose.override.yaml` and add a container per region.
Each needs its own WireGuard key; Mullvad allows 5 per account. List them all in `VPN_PROXIES`, then
switch with `!region se`. That takes effect on the next download, with no restart.

If a VPN is configured but down, downloads fail. They never fall back to going out directly.

## Updating

Nothing is updated by hand on the server:

- Every push to `main` that changes `jarp-music/` (other than docs) runs the tests and publishes
  `ghcr.io/musketears/jarp-music:latest` and `:<commit sha>`.
- A nightly job checks PyPI for a new yt-dlp, which is what usually fixes "YouTube stopped working".
  It publishes only if there is one, so the bot isn't restarted every night. The image records its
  yt-dlp version in the `org.jarp.yt-dlp` label, and `!status` shows it.
- The nightly job also re-enables itself, because GitHub turns off scheduled workflows after 60 days without commits.
- Dependabot opens PRs for Python, Docker and Actions updates weekly. Merging one publishes a new image.

On the server, `deploy/update.sh` runs from cron:

```cron
*/15 * * * * cd /opt/jarp-music && ./deploy/update.sh >> data/update.log 2>&1
```

Each run it:
1. Fetches the latest `compose.yaml` and `update.sh` from GitHub. A `compose.yaml` that doesn't validate is ignored.
2. Pulls the latest image.
3. Restarts the bot if anything changed. If a song is playing, it waits and tries again on the next
   run. After 6 hours (`MAX_DEFER_HOURS`) it restarts anyway.

Don't edit `compose.yaml` on the server; it gets replaced. Put server-specific changes (extra VPN
regions, etc.) in `compose.override.yaml`. Docker Compose merges it in automatically and the script
never touches it. See `compose.override.example.yaml`.

**Rollback:** set `BOT_IMAGE=ghcr.io/musketears/jarp-music:<good sha>` in `.env` and run `docker compose up -d`.
Remove the line to go back to `:latest`.

The GHCR package is private by default. Make it public (GitHub → Packages → jarp-music → settings)
so the server can pull without logging in and the storage is free. Or run `docker login ghcr.io`
once on the server with a token that has `read:packages`.

## Server setup (fresh machine)

```bash
curl -fsSL https://get.docker.com | sh
sudo mkdir -p /opt/jarp-music/deploy && sudo chown $USER /opt/jarp-music && cd /opt/jarp-music
RAW=https://raw.githubusercontent.com/Musketears/JARPBot/main/jarp-music
curl -fsSLO $RAW/compose.yaml && curl -fsSL $RAW/deploy/update.sh -o deploy/update.sh && chmod +x deploy/update.sh
curl -fsSL $RAW/.env.example -o .env && nano .env     # add DISCORD_TOKEN (and VPN settings if wanted)
./deploy/update.sh                                    # first start
crontab -e                                            # add the line from "Updating"
```

Once it's running, turn off the old `musicbot2` systemd service and the host-wide Mullvad client.

## Commands

| | |
|---|---|
| Playback | `play <search or link>` (a playlist link queues all of it) · `play_first` · `skip` · `pause` · `resume` · `nowplaying` · `queue [page]` · `remove <n>` · `shuffle` · `clear` · `volume [0-100]` · `join` · `leave` |
| Playlists | `playlist_create` · `playlist_add` · `playlist_play <id> [shuffle]` · `playlist_list` · `playlist_show` · `playlist_public` · `playlist_edit` · `playlist_visibility` · `playlist_remove` · `playlist_delete` · `playlist_help` |
| Stats | `mystats` · `userstats @user` · `usertopsongs @user` · `topcharts` · `recentplays [hours]` · `songstats` · `wrapped [@user]` · `mywrapped` |
| Admin | `status` · `ping` · `ip` · `region [name]` · `cache` · `cache_cleanup` · `cache_clear` |

Admin-only (`region <name>`, `cache_clear`): server administrators, or anyone in `ADMIN_IDS`.

## How it works

- `bot/player.py` keeps one queue per server and one loop that plays it. Only the playing song and the
  next `PREFETCH` (default 2) are downloaded. Removing, clearing or shuffling cancels downloads that
  are no longer needed, as long as they haven't started.
- `bot/source.py` is the only code that talks to YouTube, so it's the only code that uses the VPN. The same
  song requested twice at once downloads once.
- `bot/cache.py`: each song is stored once as `data/cache/audio/<key>.opus`, loudness-normalized
  (two-pass EBU R128, -16 LUFS). A song is cached if its file exists. When the cache is over
  `CACHE_MAX_MB`, the least recently played songs are deleted, never ones in a queue.
- `bot/db.py`: SQLite with the same tables as musicBot2, plus a `tracks` table of song titles and durations.

## Development

```bash
uv sync
uv run pytest
DISCORD_TOKEN=... uv run python -m bot   # needs ffmpeg locally (and deno for YouTube)
```

Or in Docker, reloading on every save (only dependency changes trigger a rebuild):

```bash
docker compose -f compose.yaml -f compose.dev.yaml watch
```
