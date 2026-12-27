# Monitoring, alerts & backups

[← back to overview](../README.md)

## Backups

Back up `/opt/stacks` (git remote or archive) and each app's data directory
(e.g. `/DATA/<app>`). The retired Dockge state at `/opt/dockge/data` (admin hash +
JWT secret) can be backed up on encrypted storage or deleted.

## Backups (restic)

Nightly encrypted, deduplicated backups by `/usr/local/sbin/homelees-backup.sh`
(`homelees-backup.timer`, 03:30) with a weekly integrity check
(`homelees-backup-check.timer`, Sun 06:00, reads 5% of the data).

| Repo | Location | Contents |
| :--- | :--- | :--- |
| Local | `/mnt/media/Backups/restic` (18 TB HDD) | `system`, `nextcloud` |
| Offsite | Google Drive (Google One) via rclone remote `gdrive:` → `homelees-restic/` | `system`, `nextcloud` |

The offsite repo is used automatically once `rclone config` has created a
remote named `gdrive` (type `drive`, scope `drive.file`) for **root**:
`sudo rclone config`. Until then the script backs up locally and warns.

**Password**: `/root/.config/restic/password` (0600). Both repos use it.
**Keep a copy in your password manager — without it the backups are unreadable.**

What is backed up (tags):
- `system` — `/opt/stacks` (incl. `.env` secrets, only ever stored encrypted),
  `/home/komodo`, `/home/sso` (Authelia users, passkeys DB, OIDC/session secrets, Caddy certs),
  app state in `/home/{beszel,octo-fiesta}`,
  `/home/nextcloud/config`, `/home/navidrome/data`, `/home/books` (CWA +
  Shelfmark state), Jellyfin config
  (`/DATA/AppData/jellyfin`), `/etc`, `/usr/local/sbin`, `/var/www/html`,
  `/root/.config/homelees`, `/root/.config/rclone`, and
  `/home/backup/dumps`: MariaDB dumps (Nextcloud), online SQLite backups,
  and the retained Komodo MongoDB dump.
- Plaintext recovery guide: `/opt/stacks/AGENTrecovery.md` is also copied to
  `/mnt/media/Backups/AGENTrecovery.md` (unencrypted, next to the restic repo)
  so an agent or operator can read it before unlocking the backup.
- `nextcloud` — `/mnt/media/Nextcloud/data` (previews/caches excluded).
- Not backed up: Movies/TV/Music/Downloads (re-downloadable), transcodes, caches.
  Excludes: `/etc/homelees/backup-excludes.txt`.

Retention: 7 daily, 4 weekly, 6 monthly per tag. Status of the last run:
`/var/lib/homelees-status/backup.json`; logs: `journalctl -u homelees-backup`.

```bash
# Common commands (as root)
export RESTIC_PASSWORD_FILE=/root/.config/restic/password RESTIC_CACHE_DIR=/home/backup/restic-cache
R=/mnt/media/Backups/restic          # or rclone:gdrive:homelees-restic
sudo -E restic -r $R snapshots
sudo systemctl start homelees-backup.service       # run now
# Restore one app into a scratch dir, then compare / copy back:
sudo -E restic -r $R restore latest --tag system --include /home/beszel --target /home/backup/restore-test
# Databases: restore the dump from /home/backup/dumps, e.g.
#   zcat nextcloud-mariadb.sql.gz | docker exec -i nextcloud-db sh -c 'mariadb -uroot -p"$MYSQL_ROOT_PASSWORD"'
```

## Monitoring, alerts & updates (2026-11-22)

All alerts go to one Telegram chat through `/usr/local/sbin/tg-notify "msg"`
(credentials in `/etc/homelees/telegram.env`, 0600: `TG_TOKEN=…`,
`TG_CHAT_ID=…`). Until that file exists, alerts are only logged:
`journalctl -t tg-notify`.

| Source | What | Schedule |
| :--- | :--- | :--- |
| `homelees-healthcheck.timer` → `/usr/local/sbin/homelees-healthcheck` | `/mnt/media` mounted, disk usage (85%, 90% for media//tmp), kernel storage I/O errors, ext4 error counters, failed units, unhealthy/stopped/restart-looping containers, backup age/status, low memory, VPN up. Alerts only on **change** (new problem / resolved). State: `/var/lib/homelees-status/health.json` | every 10 min |
| `smartmontools` (`/etc/smartd.conf`) → `smartd-notify` | NVMe SMART + temperature, self-tests (short Sun 03:00, long 1st 04:00). The Seagate One Touch Hub USB enclosure does **not** pass SMART through, so the HDD is covered by the kernel-error/ext4 checks above instead. | continuous |
| `homelees-backup` | failure, or offsite not configured | nightly |
| `homelees-image-updates.timer` → `/usr/local/sbin/homelees-image-updates` | newer version of every pinned image (watch list `host/image-watch.yml`; only tag lists are fetched, no manifest pulls). **One** Telegram message, only for versions not reported before: `image (stack): current → newest`, `⚠️ MAJOR` on a major-version jump. Result `/var/lib/homelees-status/images.json` → 09:00 digest line and bot `/updates`. Re-send the full list: `sudo homelees-image-updates --notify-all` | daily 08:45 |
| `docker-cleanup.timer` | prunes images unused for >7 days + build cache >2 GB | monthly |

`vm.swappiness=10` (`/etc/sysctl.d/90-homelees.conf`). The 1 GB swap fills
with cold pages of long-running daemons; that is harmless — watch
`/proc/pressure/memory`, not swap usage.

### Updating an image

Every image is pinned to an explicit version (or digest for gluetun).
`homelees-image-updates` reports new versions (Telegram / bot `/updates`). The
Diun container was retired on 2026-11-23: with `watch_repo` it alerted on every
*old* tag of each repo (≈2000 messages/day) and hit Docker Hub rate limits;
its old `images.yml` lives on as `host/image-watch.yml`, the watch list (`name` = the pinned tag, `include_tags`
= regex of the release line). To upgrade:

```bash
cd /opt/stacks/<stack>
# edit the tag in compose.yaml (or the *_VERSION var in .env)
sudo docker compose pull && sudo docker compose up -d && sudo docker compose ps
# also bump the matching entry in /opt/stacks/host/image-watch.yml, then:
cd /opt/stacks && git commit -am "<stack>: bump <image> to <tag>"
```
Rollback = restore the previous tag and `up -d` again (old images are kept 7 days).

## Telegram bot (`/opt/stacks/telegram-bot`)

[@homelees_bot](https://t.me/homelees_bot), answers only authorized admin chats
(`TG_CHAT_ID`; others are ignored and logged).

- **Audit commands (read-only, always open)**: `/status`, `/containers`, `/disk`,
  `/backup`, `/health`, `/smart`, `/vpn`, `/updates`, `/help`.
- **Media & auth commands (Authelia-gated)**: `/download <title>`, `/film`, `/tv`,
  `/anime`, `/book` (alias `/books`), `/unlock`, `/lock`.
  - Write commands require an active in-memory session (default 15 min, revocable via `/lock`).
  - If locked, the bot stores the pending command with a single-use 2-minute nonce and sends an `[🔓 Unlock & Run]` button pointing to `https://bot-auth.homelees.party/unlock?nonce=...` (NetBird + Authelia `two_factor` via Caddy -> loopback `127.0.0.1:8787` + `X-Bot-Auth-Secret` + 1-to-1 `TG_USER_MAP` check), then resumes the command and redirects back to Telegram.
  - Films, TV Series, and Anime auto-grab **only** when an **Italian + 1080p** release is found; otherwise the bot prompts with inline fallback buttons before grabbing.
    - **Existing library items**: displays full `mediaInfo` (audio/subtitle tracks, video codec/resolution/HDR, runtime, size) and supports 2-step confirmed library-only deletion (film, entire series, season, or individual episode + unmonitor; qBittorrent remains add-only).
    - **Granular TV/Anime downloads**: interactive scope picker for entire series, toggleable multi-season, or paginated episode selection (including typed ranges like `1-5, 8`).
    - **Smart ITA (Hybrid AI)**: fallback button querying Prowlarr through read-only `prowlarr-ro-proxy` (isolating slow indexers), paired with a hardened host Unix-socket service (`homelees-agy-ranker.service`, `gemini-helium-low`, `InaccessiblePaths` secret isolation) for Italian/transliterated title discovery, ITA/ENG dub availability checks (early-stopping if no Italian dub exists, with opt-in original-audio view), candidate re-ranking, and on-demand **`🌐 Deep Verify`** web checks. Falls back gracefully to deterministic heuristics if unavailable. Lookups automatically retry once and fall back to the local Radarr/Sonarr library on transient upstream 5xx blips.
  - Books search **Shelfmark** (Anna's Archive / Direct Download, with LibGen switch and pagination), let you pick a specific edition/format, queue the download via VPN → Calibre-Web-Automated ingest, and update the message once the download completes or fails.
- Push alerts come from the host, not the bot: `tg-notify` (health check on
  change, backup failures, SMART, any failed homelees systemd unit via
  `notify-failure@.service` `OnFailure=` drop-ins), `homelees-image-updates`
  (new Docker image versions, 08:45), and
  `homelees-digest.timer` (daily report at 09:00).
- Built locally (`Dockerfile`, `app/bot.py`, `app/auth.py`, `app/media.py`, `app/books.py`, `app/smart_search.py`, `app/library_flow.py`; base `python:3.13.17-slim-bookworm`,
  `python-telegram-bot==22.8`), image `homelees/telegram-bot:1.0.0`.
- Docker access only through `tecnativa/docker-socket-proxy:0.3.0`
  (`CONTAINERS=1`, everything else denied) on an `internal` network; Radarr, Sonarr, `shelfmark-proxy`, `qbit-add-proxy` (POST login/add only), and `prowlarr-ro-proxy` (GET search/download only) are reached over an isolated `arr-bot` bridge network (no qBittorrent delete/prefs, no Prowlarr admin, no LAN access). `homelees-agy-ranker.service` is mounted read-write only as a Unix socket (`/run/homelees-agy-ranker:/run/agy-ranker`). Host data
  comes from `/var/lib/homelees-status/*.json` (read-only mount), written by
  `homelees-healthcheck` and `homelees-backup`. Container is read-only, non-root,
  all capabilities dropped, 128 MB limit. Loopback-only callback port (`127.0.0.1:8787`).
- Secrets: `.env` here (`TG_TOKEN`, `TG_CHAT_ID`, `TG_USER_MAP`, `BOT_AUTH_SECRET`, `RADARR_API_KEY`, `SONARR_API_KEY`, `PROWLARR_API_KEY`, `SHELFMARK_API_KEY`, `QBITTORRENT_USER`, `QBITTORRENT_PASSWORD`, `ENABLE_SMART_SEARCH`, `ENABLE_AGY_RANKER`, `AGY_RANKER_MODE`), `downloads/.env` (`SHELFMARK_API_KEY`), `sso/.env` (`BOT_AUTH_SECRET`), and `/etc/homelees/telegram.env` (all 0600). **Rotate the token**: `/revoke` in
  @BotFather, then update both files and `sudo docker compose up -d` here.

```bash
cd /opt/stacks/telegram-bot
sudo docker compose build --pull && sudo docker compose up -d   # after editing app/bot.py
sudo docker compose logs -f bot
```
