# Featherforge (Minecraft · Project OneBlock)

[← back to overview](../../README.md)

Dedicated Minecraft **1.21.1** (NeoForge `21.1.268`) server running **Project OneBlock 0.1.6** (by AZSMK, 350 mods) with Featherforge's Rust + Java adapters (`pumpkin-region` zero-copy CoW async chunk save, native Zlib, zero-player idle hibernation; `pumpkin-worldgen` Rust DensityFunction IR + parallel worldgen stages).

## Connection

* **LAN:** `192.168.1.70:25565` (TCP game) · `192.168.1.70:24454` (UDP Simple Voice Chat)
* **NetBird:** `homelees.netbird.cloud:25565` (`10.200.82.85:25565`, forwarded via `netbird-forward@25565.service`) · `homelees.netbird.cloud:24454/udp` (Simple Voice Chat, forwarded via `netbird-forward-udp@24454.service` + `/usr/local/sbin/udp-forward.py`)
* **Management GUI:** `https://mc.homelees.party` / `http://192.168.1.70:8085` (see [Featherforge Panel](mc-panel.md))
* **Client pack:** Project OneBlock `0.1.6-BETA` (CurseForge Project ID `1850752`, NeoForge `21.1.268`, Minecraft `1.21.1`)
* **Added mods:**
  * Simple Voice Chat `1.21.1-2.6.22` (`voicechat-neoforge-1.21.1-2.6.22.jar`, Compatibility Version 20 — optional to join, install `2.6.x` NeoForge 1.21.1 client mod for proximity voice chat; `mtu_size=1024` for NetBird's 1280-byte WireGuard MTU)
  * PackagedAuto addons (required on clients): `PackagedExCrafting-1.21.1-4.0.0.12.jar`, `PackagedDraconic-1.21.1-4.0.0.1.jar`, `PackagedMekemicals-1.21.1-2.0.0.8.jar`, `Packaged FAA-1.0.3+build.22.jar`, `PackagedMultiBlock-1.21.1-19.0.2.jar`
  * Server-side KubeJS fix: `kubejs/server_scripts/packagedmekemicals_fix.js` (restores `packagedmekemicals:chemical_package_filler` recipe using 1.21.1 schema and `#c:` tags)

## Storage & Telemetry

All persistent state lives on the NVMe SSD under `/home/featherforge`:

* `/home/featherforge/server/` — live world, configs, mods, `server.properties` (`level-type=skyblockbuilder\:skyblock`), logs
* `/home/featherforge/telemetry/` — live `gc-*.log`, `resources-*.csv` (5 s RSS/CPU samples), and `ticks-*.csv` (`TickAgent`, flushed on clean stop)
* `/home/featherforge/bench/` — prepared NeoForge install and compiled native adapter JARs/libs
* `/home/featherforge/downloads/` — cached `Project-OneBlock-ServerPack-0.1.6.zip`
* `/home/featherforge/src/` — Featherforge Git checkout used as Docker build context

## Stack & Resource Limits

* **Stack:** `/opt/stacks/featherforge/compose.yaml` (`local/featherforge:0.1.6-pob`, built from pinned `rust:1.86.0-bookworm`, `ghcr.io/astral-sh/uv:0.6.14`, `eclipse-temurin:21.0.7_6-jdk-noble`)
* **Heap / Container limit:** `-Xms1G -Xmx3584M` (G1GC with periodic heap shrink, `mem_limit: 5g`)
* **Idle hibernation:** enters 4 Hz low-power mode after 60 s with 0 players; wakes immediately on player join or console command.

## Everyday Commands

```bash
cd /opt/stacks/featherforge
sudo docker compose logs -f --tail 100
sudo docker compose restart
sudo docker attach featherforge   # detach with Ctrl+P, Ctrl+Q

# Pull latest Featherforge changes and rebuild
git -C /home/featherforge/src pull --ff-only
sudo docker compose build && sudo docker compose up -d
```
