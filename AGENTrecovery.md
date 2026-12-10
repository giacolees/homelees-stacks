# AGENTrecovery.md — Automated Server Restore & Migration Runbook (`homelees`)

This document is a **plaintext, password-free recovery guide** designed for an AI operations agent (or human admin) rebuilding or migrating the **homelees** server onto a new HDD or a brand-new Debian host using the encrypted `restic` backup.

It is stored in two unencrypted places so it can always be read **before** unlocking `restic`:
1. In Git: `/opt/stacks/AGENTrecovery.md` (mirror: `giacolees/homelees-stacks`)
2. Next to the `restic` repository: `<backup-root>/AGENTrecovery.md` (e.g. `/mnt/media/Backups/AGENTrecovery.md`)

---

## 0. Mandatory Pre-Flight Questions (Ask the User First)

Before modifying the target host, **ask the user**:
1. **Restic repo & password:** Where is the `restic` repository (local disk path, Backblaze B2/S3 URL, SFTP, or `rclone:` remote) and what is the encryption password? *(The password is never stored in this file or in Git; the user keeps it in their password manager.)*
2. **Recovery scenario:**
   - **Same machine, new HDD/SSD** (same LAN IP and NetBird IP), or
   - **New machine migration** (confirm the target `LAN_IP`, `NB_IP`, `NB_HOST`, and `DOMAIN`).
3. **Nextcloud user files (`nextcloud` tag, ~35 GB):** Restore `/mnt/media/Nextcloud/data` as well, or only the `system` tag (~2.1 GB)?

### Hard Safety Rules for the Agent
- **Never restore `restic` directly onto `/`** — always restore into `/home/restore-staging` first so you do not overwrite the new host's `/etc/fstab`, `/etc/shadow`, `/etc/hostname`, or network config.
- **Never commit secrets** (`.env`, `site.env`, keys, passwords) to Git. Keep all secret files `chmod 600`.
- **Always use `sudo` for Docker** (`giacolees` is intentionally not in the `docker` group).
- **Protect `/` and `/var`:** Configure `/etc/docker/daemon.json` (`"data-root": "/home/docker"`) **before** starting containers or pulling images.
- **Firewall safety:** If connected over SSH, arm a timed rollback before loading `/etc/nftables.conf` (`sudo systemd-run --on-active=120s nft flush ruleset`) and cancel it only after verifying SSH still works.

---

## 1. What Is Inside the `restic` Backup

| Tag | Approx. Size | Contents |
| :--- | :--- | :--- |
| `system` | ~2.1 GiB | `/opt/stacks` (all compose files, `.env` secrets, `site.env`), `/home/sso` (Authelia users, passkey DB, OIDC/session secrets, Caddy certs), `/home/{komodo,beszel,octo-fiesta,nextcloud/config,navidrome/data,books}`, `/DATA/AppData/jellyfin`, `/etc` (incl. `/etc/homelees/*`), `/usr/local/sbin`, `/var/www/html`, `/root/.config/{homelees,rclone}`, and `/home/backup/dumps` (MariaDB dump, MongoDB archive, online SQLite copies). |
| `nextcloud` | ~35 GiB | `/mnt/media/Nextcloud/data` (Nextcloud user files; previews/caches excluded). |

**Not backed up (re-downloadable):** `/mnt/media/{Movies,TV Shows,Downloads}` and `/home/navidrome/music`.

---

## 2. Phase 1 — Prepare the Fresh Debian Host

Target OS: **Debian 12 (Bookworm) or newer**, `x86_64`.

1. **Admin user & timezone:** Ensure user `giacolees` exists with `UID=1000`, `GID=1000`, and `sudo` access:
   ```bash
   sudo timedatectl set-timezone Europe/Rome
   ```
2. **Install base packages:**
   ```bash
   sudo apt-get update
   sudo apt-get install -y ca-certificates curl gnupg git jq restic sqlite3 \
     apache2 cockpit smartmontools nftables unattended-upgrades rclone rsync
   ```
3. **Install Docker Engine + Compose plugin** (official Docker apt repo) and **NetBird** (`netbird` package from `/etc/apt/sources.list.d/netbird.list` or `curl -fsSL https://pkgs.netbird.io/install.sh | sh`).
4. **Mount bulk storage (if present) at `/mnt/media`:**
   - Find the disk UUID with `lsblk -f` and add to `/etc/fstab`:
     ```text
     UUID=<DISK-UUID> /mnt/media ext4 defaults,nofail,noatime,nosuid,nodev,x-systemd.device-timeout=10 0 2
     ```
   - Mount and create expected media directories (owned by `1000:1000`):
     ```bash
     sudo mkdir -p /mnt/media
     sudo mount -a
     sudo mkdir -p /mnt/media/{Books/ingest,Books/library,Datasets,Downloads,Images,Movies,Music,Nextcloud/data,"TV Shows",Videos,Backups}
     sudo chown 1000:1000 /mnt/media /mnt/media/{Books,Books/ingest,Books/library,Datasets,Downloads,Images,Movies,Music,Nextcloud,"TV Shows",Videos,Backups}
     ```

---

## 3. Phase 2 — Unlock `restic` and Restore to Staging

1. **Store the `restic` password** (supplied by the user):
   ```bash
   sudo install -d -m 700 /root/.config/restic
   # Write the password (no trailing extra lines) to /root/.config/restic/password with mode 0600
   sudo chmod 600 /root/.config/restic/password
   ```
2. **Verify snapshots:**
   ```bash
   export RESTIC_PASSWORD_FILE=/root/.config/restic/password
   export RESTIC_CACHE_DIR=/home/backup/restic-cache
   export REPO=/mnt/media/Backups/restic   # or s3:... / b2:... / sftp:... / rclone:...
   sudo mkdir -p "$RESTIC_CACHE_DIR"
   sudo -E restic -r "$REPO" snapshots
   ```
3. **Restore the latest `system` snapshot to `/home/restore-staging`:**
   ```bash
   sudo mkdir -p /home/restore-staging
   sudo -E restic -r "$REPO" restore latest --tag system --target /home/restore-staging
   ```
4. *(Optional, if the user confirmed)* **Restore Nextcloud user files:**
   ```bash
   sudo -E restic -r "$REPO" restore latest --tag nextcloud --target /
   # Note: the nextcloud tag ONLY contains /mnt/media/Nextcloud/data, so restoring to / is safe.
   ```

---

## 4. Phase 3 — Copy App State, Stacks & Secrets Into Place

Use `rsync -aAX` to preserve exact ownership (`www-data`, `1000:1000`, `root`) and permissions (`0600` on secrets):

```bash
S=/home/restore-staging

# Stacks (compose files + .env secrets + site.env)
sudo rsync -aAX "$S/opt/stacks/" /opt/stacks/

# SSD app state & SSO (Authelia users, passkeys DB, OIDC secrets, Caddy certs)
for d in komodo sso beszel octo-fiesta nextcloud/config navidrome/data books; do
    sudo mkdir -p "/home/$d"
    sudo rsync -aAX "$S/home/$d/" "/home/$d/"
done

# Jellyfin config
sudo mkdir -p /DATA/AppData/jellyfin
sudo rsync -aAX "$S/DATA/AppData/jellyfin/" /DATA/AppData/jellyfin/

# Host secrets, Apache landing page, and database dumps
sudo rsync -aAX "$S/etc/homelees/" /etc/homelees/
sudo rsync -aAX "$S/var/www/html/" /var/www/html/
sudo mkdir -p /root/.config/homelees /root/.config/rclone /home/backup/dumps
[ -d "$S/root/.config/homelees" ] && sudo rsync -aAX "$S/root/.config/homelees/" /root/.config/homelees/
[ -d "$S/root/.config/rclone" ]   && sudo rsync -aAX "$S/root/.config/rclone/"   /root/.config/rclone/
sudo rsync -aAX "$S/home/backup/dumps/" /home/backup/dumps/

# Empty runtime directories not stored in backup
sudo mkdir -p /home/jellyfin/transcodes /home/navidrome/music /home/nextcloud/db /home/nextcloud/redis /var/lib/homelees-status
sudo chown 1000:1000 /home/jellyfin/transcodes /home/navidrome/music
```

### Replace Raw SQLite Files with Clean Online-Backup Copies
`/home/backup/dumps/sqlite/` contains guaranteed-consistent copies made via SQLite's online backup API. Overlay them onto the restored paths before starting containers:
```bash
if [ -d /home/backup/dumps/sqlite ]; then
    sudo rsync -a /home/backup/dumps/sqlite/ /
fi
```
*(Verify ownership of any overlaid files — e.g., `/home/navidrome/data`, `/home/books`, `/home/sso/authelia/data`, `/DATA/AppData/jellyfin` should remain owned by `1000:1000` or their original container UIDs.)*

---

## 5. Phase 4 — Configure Docker Data-Root & Host System Files

1. **Move Docker data-root to `/home/docker` BEFORE starting stacks:**
   ```bash
   sudo mkdir -p /home/docker
   sudo install -D -m 644 /opt/stacks/host/files/etc/docker/daemon.json /etc/docker/daemon.json
   sudo systemctl restart docker
   sudo docker info --format '{{.DockerRootDir}}'   # must print /home/docker
   ```
2. **Install tracked host config files** (systemd units, timers, `/usr/local/sbin/*`, `nftables.conf`, `cockpit.conf`, `sshd` drop-in):
   - Review `/opt/stacks/host/files/etc/nftables.conf` first if the new host has a different LAN subnet than `192.168.1.0/24` or different network interface names.
   - Run the installer:
     ```bash
     /opt/stacks/host/install.sh
     ```
3. **Enroll NetBird** (if on a new host):
   ```bash
   sudo netbird up
   netbird status   # note the new NetBird IP and DNS name
   ```
4. **Enable host services & timers:**
   ```bash
   sudo systemctl enable --now \
     apache2.service cockpit.socket cockpit-firewall.service \
     docker-published-firewall.service netbird-forward.target \
     smartmontools.service unattended-upgrades.service \
     homelees-backup.timer homelees-backup-check.timer \
     homelees-healthcheck.timer homelees-digest.timer \
     homelees-image-updates.timer docker-cleanup.timer \
     jellyfin-transcode-cleanup.timer
   ```
   Enable `nftables.service` with a 2-minute timed rollback if connected over SSH:
   ```bash
   sudo systemd-run --unit=nft-rollback --on-active=120s /usr/sbin/nft flush ruleset
   sudo systemctl enable --now nftables.service
   # Test opening a SECOND SSH session; if it works, cancel the rollback:
   sudo systemctl stop nft-rollback.timer
   ```

---

## 6. Phase 5 — Update Site Values (If Migrating to a New IP / Host)

If `LAN_IP`, `DOMAIN`, `NB_HOST`, or `NB_IP` changed:
1. Edit `/opt/stacks/site.env` (`chmod 600`) with the new values.
2. Propagate them into every `<stack>/.env`:
   ```bash
   /opt/stacks/host/site-env.sh
   ```
3. Update DNS wildcard record `*.<DOMAIN>` to point to the new `NB_IP` (so `https://<service>.<DOMAIN>` resolves over NetBird).
4. If the LAN IP or domain changed, also verify `/etc/cockpit/cockpit.conf` (`Origins`) and Nextcloud's `trusted_domains` in `/home/nextcloud/config/config/config.php`.

---

## 7. Phase 6 — Create External Networks & Start Stacks in Order

### 1. Create required external Docker networks
```bash
sudo docker network create media_net
sudo docker network create arr-bot
```

### 2. Start foundational stacks first
```bash
for s in sso navidrome downloads jellyfin; do
    (cd "/opt/stacks/$s" && sudo docker compose up -d)
done
```

> **Important — Navidrome SSO Gateway Check:**
> Check the gateway IP assigned to `navidrome_default`:
> ```bash
> sudo docker network inspect navidrome_default -f '{{(index .IPAM.Config 0).Gateway}}'
> ```
> Ensure `ND_REVERSEPROXYWHITELIST` in `/opt/stacks/navidrome/compose.yaml` matches `<gateway>/32` (default was `172.25.0.1/32`). If Docker assigned a different subnet on the new host, update `ND_REVERSEPROXYWHITELIST` and re-run `cd /opt/stacks/navidrome && sudo docker compose up -d`.

### 3. Start dependent stacks
```bash
for s in octo-fiesta requests books homepage beszel telegram-bot; do
    (cd "/opt/stacks/$s" && sudo docker compose up -d)
done
```

### 4. Restore Nextcloud (MariaDB) and Komodo (MongoDB)
Database files in `/home/nextcloud/db` and Komodo's Mongo volume are **not** backed up raw — they are restored cleanly from `/home/backup/dumps/`:

- **Nextcloud:**
  ```bash
  cd /opt/stacks/nextcloud
  sudo docker compose up -d db
  # Wait until nextcloud-db is healthy:
  until sudo docker inspect -f '{{.State.Health.Status}}' nextcloud-db 2>/dev/null | grep -q healthy; do sleep 2; done
  zcat /home/backup/dumps/nextcloud-mariadb.sql.gz | sudo docker exec -i nextcloud-db sh -c 'mariadb -uroot -p"$MYSQL_ROOT_PASSWORD"'
  sudo docker compose up -d
  ```
- **Komodo:**
  ```bash
  cd /opt/stacks/komodo
  sudo docker compose up -d mongo
  sleep 5
  sudo docker exec -i komodo-mongo-1 sh -c 'mongorestore --archive --gzip --drop -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin' < /home/backup/dumps/komodo-mongo.archive.gz
  sudo docker compose up -d
  ```

---

## 8. Phase 7 — Finalize & Verify

1. **Apply Docker firewall & NetBird rules:**
   ```bash
   sudo systemctl restart docker-published-firewall.service
   sudo /usr/local/sbin/netbird-remote-access.sh
   ```
2. **Check all containers are running & healthy:**
   ```bash
   sudo docker ps --format 'table {{.Names}}\t{{.Status}}'
   ```
3. **Run the server health check and revalidate Homepage:**
   ```bash
   sudo /usr/local/sbin/homelees-healthcheck
   curl -X POST http://127.0.0.1:3000/api/revalidate
   ```
4. **Verify web endpoints:**
   - Apache portal: `http://<LAN_IP>/`
   - Caddy + Authelia SSO: `https://home.<DOMAIN>` (confirm Authelia passkey/login works, and OIDC logins work on Nextcloud, Komodo, and Beszel).
5. **Clean up staging directory** (only after verifying everything works):
   ```bash
   sudo rm -rf /home/restore-staging
   ```
