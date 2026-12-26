# Featherforge Panel (`mc-panel`)

[← back to overview](../../README.md)

Lightweight web GUI for managing the **Featherforge** Minecraft server (`Project OneBlock 0.1.6`, NeoForge `21.1.268`). Built with FastAPI + vanilla HTML/CSS/JS (no external CDN dependencies, ~35 MB RAM).

## URLs & Access

* **LAN:** `http://192.168.1.70:8085`
* **HTTPS (LAN + NetBird):** `https://mc.homelees.party` (behind Caddy + Authelia `two_factor` SSO)

## Features

* **Overview & Telemetry:** live container status/uptime, Minecraft Server List Ping (latency, online/max players, active player names), container RSS vs `5g` limit, CPU %, live SVG charts from `/home/featherforge/telemetry/resources-latest.csv`, and G1 GC pause metrics (avg/p95/max, heap live/committed, metaspace) parsed from `gc-latest.log`.
* **Live Console:** real-time Server-Sent Events tail of `logs/latest.log` with level filters (`ALL`, `CHAT`, `INFO`, `WARN`, `ERROR`), search, archived `.log.gz` viewer, command history (`↑`/`↓`), and direct command execution via container stdin.
* **Players:** online & seen players (`usercache.json`), whitelist toggle, OP/De-OP, whitelist add/remove, kick, ban, pardon.
* **Backups:** lists `simplebackups/world/*.zip` with schedule summary, one-click live (`simplebackups backup start`) or offline ZIP backup, pause/resume auto-backups, download, and delete.
* **Settings:** typed `server.properties` editor with automatic backup before saving (keeps last 3 in `/home/featherforge/server/.panel-backups`) and restart prompt. Protected keys (`server-port`, `level-name`, `level-type`, RCON) are read-only.
* **Mods:** searchable list of all installed `.jar` mods with sizes.

## Security Model

* **Strictly scoped Docker socket proxy** (`mc-panel-socket-proxy`, `tecnativa/docker-socket-proxy:0.3.0`) on an `internal: true` network with a custom read-only HAProxy ACL (`haproxy.cfg.template`): only allows `GET /_ping`, `GET /containers/featherforge/{json,stats,logs}`, and `POST /containers/featherforge/{start,stop,restart,attach}`. Every other endpoint returns `403`.
* Runs as `1000:1000`, `read_only: true`, `tmpfs: [/tmp]`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `mem_limit: 192m`.
* Enforces same-origin checks on state-changing API calls, strict filename validation on backup/log downloads, and CSP/security headers.

## Stack & Everyday Commands

* **Stack:** `/opt/stacks/mc-panel/compose.yaml` (`homelees/mc-panel:1.0.0`, base `python:3.13.17-slim-bookworm` already tracked in `host/image-watch.yml`)
* **Mounts:** `/home/featherforge/server:/data/server`, `/home/featherforge/telemetry:/data/telemetry:ro`

```bash
cd /opt/stacks/mc-panel
sudo docker compose ps
sudo docker compose logs -f --tail 100
sudo docker compose up -d --build
```
