"""Featherforge Minecraft Server Management Panel — FastAPI Backend."""

from __future__ import annotations

import asyncio
import csv
import gzip
import http.client
import json
import os
import re
import shutil
import socket
import struct
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

TARGET_CONTAINER = "featherforge"
DOCKER_PROXY_HOST = os.environ.get("DOCKER_PROXY_HOST", "socket-proxy")
DOCKER_PROXY_PORT = int(os.environ.get("DOCKER_PROXY_PORT", "2375"))
MC_HOST = os.environ.get("MC_HOST", "featherforge")
MC_PORT = int(os.environ.get("MC_PORT", "25565"))
SERVER_DIR = Path(os.environ.get("SERVER_DIR", "/data/server"))
TELEMETRY_DIR = Path(os.environ.get("TELEMETRY_DIR", "/data/telemetry"))
STATIC_DIR = Path(__file__).parent / "static"


def _build_frame_ancestors() -> str:
    ancestors = ["'self'", "http://localhost:3000", "http://127.0.0.1:3000"]
    domain = os.environ.get("DOMAIN", "").strip()
    lan_ip = os.environ.get("LAN_IP", "").strip()
    nb_host = os.environ.get("NB_HOST", "").strip()
    nb_ip = os.environ.get("NB_IP", "").strip()
    if domain:
        ancestors.append(f"https://home.{domain}")
    if lan_ip:
        ancestors.append(f"http://{lan_ip}:3000")
    if nb_host:
        ancestors.append(f"http://{nb_host}:3000")
    if nb_ip:
        ancestors.append(f"http://{nb_ip}:3000")
    return " ".join(ancestors)


FRAME_ANCESTORS = _build_frame_ancestors()

BACKUPS_DIR = SERVER_DIR / "simplebackups" / "world"
LOGS_DIR = SERVER_DIR / "logs"
LATEST_LOG = LOGS_DIR / "latest.log"
MODS_DIR = SERVER_DIR / "mods"
PROPS_FILE = SERVER_DIR / "server.properties"
WORLD_DIR = SERVER_DIR / "world"
PROPS_BAK_DIR = SERVER_DIR / ".panel-backups"

PLAYER_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
BACKUP_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.zip$")
LOG_ARCHIVE_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.log(?:\.gz)?$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
MC_FMT_RE = re.compile(r"§[0-9a-fk-orA-FK-OR]")

# Log line parser for NeoForge/Log4j2 latest.log format:
# [26Dec2026 19:13:54.731] [Server thread/INFO] [net.minecraft.server.MinecraftServer/]: <Valees_> hello
LOG_LINE_RE = re.compile(
    r"^\[([^\]]+)\]\s+\[([^/\]]+)/([A-Z]+)\]\s+\[([^\]]*)\]:\s?(.*)$"
)
CHAT_MSG_RE = re.compile(r"^<([A-Za-z0-9_]{1,16})>\s*(.*)$")

# G1 GC log parser
GC_PAUSE_RE = re.compile(
    r"^\[([^\]]+)\]\[([0-9.]+)s\]\[info\]\[gc\s*\]\s+GC\((\d+)\)\s+"
    r"(Pause [^\d]+?)\s+(\d+)M->(\d+)M\((\d+)M\)\s+([0-9.]+)ms"
)
GC_METASPACE_RE = re.compile(r"Metaspace:\s+(\d+)K\((\d+)K\)->(\d+)K\((\d+)K\)")
GC_MAX_HEAP_RE = re.compile(r"Heap Max Capacity:\s+([0-9.]+)([MGK])")

# Common editable server.properties metadata
PROPERTY_SCHEMA: list[dict[str, Any]] = [
    {"key": "motd", "label": "Server MOTD", "group": "General", "type": "str", "desc": "Shown in the multiplayer server list"},
    {"key": "gamemode", "label": "Default Gamemode", "group": "Gameplay", "type": "select", "options": ["survival", "creative", "adventure", "spectator"]},
    {"key": "difficulty", "label": "Difficulty", "group": "Gameplay", "type": "select", "options": ["peaceful", "easy", "normal", "hard"]},
    {"key": "hardcore", "label": "Hardcore Mode", "group": "Gameplay", "type": "bool"},
    {"key": "force-gamemode", "label": "Force Gamemode", "group": "Gameplay", "type": "bool"},
    {"key": "pvp", "label": "PvP Enabled", "group": "Gameplay", "type": "bool"},
    {"key": "allow-flight", "label": "Allow Flight", "group": "Gameplay", "type": "bool", "desc": "Recommended true for modded packs"},
    {"key": "allow-nether", "label": "Allow Nether", "group": "World", "type": "bool"},
    {"key": "spawn-monsters", "label": "Spawn Monsters", "group": "World", "type": "bool"},
    {"key": "spawn-animals", "label": "Spawn Animals", "group": "World", "type": "bool"},
    {"key": "spawn-npcs", "label": "Spawn NPCs / Villagers", "group": "World", "type": "bool"},
    {"key": "spawn-protection", "label": "Spawn Protection Radius", "group": "World", "type": "int", "min": 0, "max": 256},
    {"key": "max-players", "label": "Max Players", "group": "Access", "type": "int", "min": 1, "max": 100},
    {"key": "white-list", "label": "Whitelist Enabled", "group": "Access", "type": "bool"},
    {"key": "enforce-whitelist", "label": "Enforce Whitelist", "group": "Access", "type": "bool", "desc": "Kick non-whitelisted players on reload"},
    {"key": "online-mode", "label": "Online Mode (Mojang Auth)", "group": "Access", "type": "bool"},
    {"key": "player-idle-timeout", "label": "Idle Kick Timeout (min)", "group": "Access", "type": "int", "min": 0, "max": 1440, "desc": "0 disables idle kick"},
    {"key": "view-distance", "label": "View Distance (chunks)", "group": "Performance", "type": "int", "min": 2, "max": 32},
    {"key": "simulation-distance", "label": "Simulation Distance (chunks)", "group": "Performance", "type": "int", "min": 2, "max": 32},
    {"key": "entity-broadcast-range-percentage", "label": "Entity Broadcast Range (%)", "group": "Performance", "type": "int", "min": 10, "max": 1000},
    {"key": "max-tick-time", "label": "Max Tick Watchdog (ms)", "group": "Performance", "type": "int", "min": -1, "max": 600000, "desc": "-1 disables watchdog"},
    {"key": "network-compression-threshold", "label": "Compression Threshold (bytes)", "group": "Performance", "type": "int", "min": -1, "max": 65536},
    {"key": "sync-chunk-writes", "label": "Sync Chunk Writes", "group": "Performance", "type": "bool"},
    {"key": "enable-command-block", "label": "Enable Command Blocks", "group": "General", "type": "bool"},
    {"key": "op-permission-level", "label": "Op Permission Level", "group": "Access", "type": "int", "min": 1, "max": 4},
]
SCHEMA_MAP = {item["key"]: item for item in PROPERTY_SCHEMA}

PROTECTED_KEYS = {
    "server-port", "server-ip", "level-name", "level-type",
    "rcon.port", "rcon.password", "enable-rcon", "query.port",
}

# ---------------------------------------------------------------------------
# FastAPI app & security middleware
# ---------------------------------------------------------------------------

app = FastAPI(title="Featherforge Panel", docs_url=None, redoc_url=None, openapi_url=None)

_stats_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_stats_lock = threading.Lock()
_slp_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_slp_lock = threading.Lock()
_backup_job: dict[str, Any] = {"running": False, "last_message": None, "last_time": None}


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # CSRF / same-origin guard on state-changing API requests
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            req_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").lower()
            if req_host and origin_host != req_host:
                return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        f"frame-ancestors {FRAME_ANCESTORS}; "
        "base-uri 'self';"
    )
    return response


# ---------------------------------------------------------------------------
# Docker Socket Proxy helpers (strictly targeting featherforge)
# ---------------------------------------------------------------------------

def _docker_request(method: str, path: str, timeout: float = 10.0) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection(DOCKER_PROXY_HOST, DOCKER_PROXY_PORT, timeout=timeout)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def docker_inspect() -> dict[str, Any]:
    try:
        status, body = _docker_request("GET", f"/containers/{TARGET_CONTAINER}/json", timeout=5.0)
    except Exception as exc:
        return {"reachable": False, "error": str(exc), "state": "unknown", "running": False}
    if status != 200:
        return {"reachable": False, "error": f"Docker API HTTP {status}", "state": "unknown", "running": False}
    raw = json.loads(body)
    st = raw.get("State", {})
    cfg = raw.get("Config", {})
    hc = raw.get("HostConfig", {})
    started_at = st.get("StartedAt", "")
    uptime_s = 0
    if st.get("Running") and started_at and not started_at.startswith("0001-"):
        try:
            # Trim nanoseconds to microseconds for Python fromisoformat
            iso = re.sub(r"(\.\d{6})\d+", r"\1", started_at.replace("Z", "+00:00"))
            dt = datetime.fromisoformat(iso)
            uptime_s = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        except Exception:
            uptime_s = 0

    env_map = {}
    for entry in cfg.get("Env", []):
        if "=" in entry:
            k, v = entry.split("=", 1)
            env_map[k] = v

    return {
        "reachable": True,
        "id": raw.get("Id", "")[:12],
        "name": raw.get("Name", "").lstrip("/"),
        "image": cfg.get("Image", ""),
        "state": st.get("Status", "unknown"),
        "running": bool(st.get("Running", False)),
        "restarting": bool(st.get("Restarting", False)),
        "oom_killed": bool(st.get("OOMKilled", False)),
        "exit_code": st.get("ExitCode", 0),
        "restart_count": raw.get("RestartCount", 0),
        "started_at": started_at,
        "uptime_s": uptime_s,
        "mem_limit_bytes": hc.get("Memory", 0),
        "open_stdin": bool(cfg.get("OpenStdin", False)),
        "tty": bool(cfg.get("Tty", False)),
        "env": {
            "pack": env_map.get("MC_PACK", "project-oneblock"),
            "profile": env_map.get("MC_PROFILE", "balanced"),
            "min_ram": env_map.get("MC_MIN_RAM", "1G"),
            "max_ram": env_map.get("MC_MAX_RAM", "3584M"),
            "zlib_level": env_map.get("MC_ZLIB_LEVEL", "6"),
            "idle_delay": env_map.get("MC_IDLE_DELAY", "60"),
            "zgc": env_map.get("MC_ZGC", "false"),
        },
    }


def docker_stats() -> dict[str, Any] | None:
    now = time.monotonic()
    with _stats_lock:
        if _stats_cache["data"] is not None and (now - _stats_cache["ts"]) < 2.5:
            return _stats_cache["data"]

    try:
        status, body = _docker_request("GET", f"/containers/{TARGET_CONTAINER}/stats?stream=false", timeout=6.0)
        if status != 200:
            return None
        raw = json.loads(body)
    except Exception:
        return None

    cpu_delta = (
        raw.get("cpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0)
        - raw.get("precpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0)
    )
    sys_delta = (
        raw.get("cpu_stats", {}).get("system_cpu_usage", 0)
        - raw.get("precpu_stats", {}).get("system_cpu_usage", 0)
    )
    online_cpus = raw.get("cpu_stats", {}).get("online_cpus") or len(
        raw.get("cpu_stats", {}).get("cpu_usage", {}).get("percpu_usage") or [1]
    )
    cpu_pct = 0.0
    if cpu_delta > 0 and sys_delta > 0:
        cpu_pct = round((cpu_delta / sys_delta) * online_cpus * 100.0, 1)

    mem_stats = raw.get("memory_stats", {})
    mem_usage = mem_stats.get("usage", 0)
    inactive_file = mem_stats.get("stats", {}).get("inactive_file", 0)
    mem_working = max(0, mem_usage - inactive_file)
    mem_limit = mem_stats.get("limit", 0)

    nets = raw.get("networks") or {}
    rx_bytes = sum(n.get("rx_bytes", 0) for n in nets.values())
    tx_bytes = sum(n.get("tx_bytes", 0) for n in nets.values())

    result = {
        "cpu_pct": cpu_pct,
        "online_cpus": online_cpus,
        "mem_used_mib": round(mem_working / 1048576, 1),
        "mem_raw_mib": round(mem_usage / 1048576, 1),
        "mem_limit_mib": round(mem_limit / 1048576, 1) if mem_limit else 0,
        "net_rx_bytes": rx_bytes,
        "net_tx_bytes": tx_bytes,
        "pids": raw.get("pids_stats", {}).get("current", 0),
    }
    with _stats_lock:
        _stats_cache["ts"] = now
        _stats_cache["data"] = result
    return result


def docker_send_stdin(command: str) -> None:
    """Send a single console command to featherforge's stdin via Docker attach."""
    clean = command.replace("\r", "").replace("\n", "").replace("\x00", "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="Command cannot be empty")
    if len(clean) > 512:
        raise HTTPException(status_code=400, detail="Command is too long (max 512 chars)")

    info = docker_inspect()
    if not info.get("running"):
        raise HTTPException(status_code=409, detail="Server container is not running")
    if not info.get("open_stdin"):
        raise HTTPException(status_code=409, detail="Container stdin is not open")

    line_ending = b"\r" if info.get("tty") else b"\n"
    payload = clean.encode("utf-8") + line_ending

    sock = socket.create_connection((DOCKER_PROXY_HOST, DOCKER_PROXY_PORT), timeout=5.0)
    try:
        sock.settimeout(5.0)
        req = (
            f"POST /containers/{TARGET_CONTAINER}/attach?stdin=1&stream=1&stdout=0&stderr=0 HTTP/1.1\r\n"
            f"Host: {DOCKER_PROXY_HOST}\r\n"
            f"Connection: Upgrade\r\n"
            f"Upgrade: tcp\r\n"
            f"Content-Length: 0\r\n"
            f"\r\n"
        )
        sock.sendall(req.encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("Docker proxy closed connection before upgrade response")
            buf.extend(chunk)
            if len(buf) > 16384:
                raise RuntimeError("Unexpectedly large HTTP response header")

        header_text = buf.split(b"\r\n\r\n", 1)[0].decode("latin1", errors="replace")
        status_line = header_text.splitlines()[0] if header_text else ""
        if " 101 " not in status_line and " 200 " not in status_line:
            raise RuntimeError(f"Attach refused: {status_line}")

        sock.sendall(payload)
        # Brief pause so Docker forwards the bytes to the container pty before closing
        time.sleep(0.08)
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Minecraft Server List Ping (SLP) — read-only live status & player list
# ---------------------------------------------------------------------------

def _pack_varint(value: int) -> bytes:
    out = bytearray()
    val = value & 0xFFFFFFFF
    while True:
        byte = val & 0x7F
        val >>= 7
        if val:
            byte |= 0x80
        out.append(byte)
        if not val:
            break
    return bytes(out)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Connection closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_varint(sock: socket.socket) -> int:
    result = 0
    for shift in range(0, 35, 7):
        b = _recv_exact(sock, 1)[0]
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result
    raise ValueError("VarInt too long")


def _flatten_motd(desc: Any) -> str:
    if isinstance(desc, str):
        return MC_FMT_RE.sub("", desc).strip()
    if isinstance(desc, dict):
        parts = [str(desc.get("text", ""))]
        for extra in desc.get("extra", []):
            parts.append(_flatten_motd(extra))
        return MC_FMT_RE.sub("", "".join(parts)).strip()
    return str(desc or "")


def mc_status_ping() -> dict[str, Any]:
    now = time.monotonic()
    with _slp_lock:
        if _slp_cache["data"] is not None and (now - _slp_cache["ts"]) < 2.5:
            return _slp_cache["data"]

    res: dict[str, Any] = {
        "online": False,
        "latency_ms": None,
        "version": None,
        "protocol": None,
        "motd": None,
        "players_online": 0,
        "players_max": 0,
        "players": [],
    }
    try:
        t0 = time.monotonic()
        with socket.create_connection((MC_HOST, MC_PORT), timeout=2.5) as sock:
            sock.settimeout(2.5)
            host_bytes = MC_HOST.encode("utf-8")
            handshake = (
                b"\x00"
                + _pack_varint(767)  # 1.21.1
                + _pack_varint(len(host_bytes))
                + host_bytes
                + struct.pack(">H", MC_PORT)
                + _pack_varint(1)  # status state
            )
            sock.sendall(_pack_varint(len(handshake)) + handshake)
            sock.sendall(b"\x01\x00")  # status request packet

            _pkt_len = _read_varint(sock)
            pkt_id = _read_varint(sock)
            if pkt_id != 0x00:
                raise ValueError(f"Unexpected packet id: {pkt_id}")
            json_len = _read_varint(sock)
            if json_len <= 0 or json_len > 1_048_576:
                raise ValueError("Invalid SLP JSON length")
            data = json.loads(_recv_exact(sock, json_len).decode("utf-8", errors="replace"))
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)

            players_info = data.get("players", {})
            sample = players_info.get("sample") or []
            res = {
                "online": True,
                "latency_ms": latency_ms,
                "version": data.get("version", {}).get("name"),
                "protocol": data.get("version", {}).get("protocol"),
                "motd": _flatten_motd(data.get("description")),
                "players_online": int(players_info.get("online", 0)),
                "players_max": int(players_info.get("max", 0)),
                "players": [
                    {"name": p.get("name", ""), "id": p.get("id", "")}
                    for p in sample
                    if isinstance(p, dict) and p.get("name")
                ],
            }
    except Exception as exc:
        res["error"] = str(exc)

    with _slp_lock:
        _slp_cache["ts"] = now
        _slp_cache["data"] = res
    return res


# ---------------------------------------------------------------------------
# File readers & parsers
# ---------------------------------------------------------------------------

def _read_json_file(path: Path, default: Any) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _parse_log_line(raw: str, idx: int = 0) -> dict[str, Any]:
    clean = ANSI_RE.sub("", raw.rstrip("\r\n"))
    m = LOG_LINE_RE.match(clean)
    if m:
        ts, thread, level, source, msg = m.groups()
        chat = CHAT_MSG_RE.match(msg) if level == "INFO" and "MinecraftServer" in source else None
        return {
            "id": idx,
            "raw": clean,
            "ts": ts,
            "thread": thread,
            "level": "CHAT" if chat else level,
            "source": source.rstrip("/"),
            "message": msg,
            "player": chat.group(1) if chat else None,
            "chat_text": chat.group(2) if chat else None,
        }
    level = "ERROR" if any(k in clean for k in ("Exception", "ERROR", "\tat ")) else "INFO"
    return {
        "id": idx,
        "raw": clean,
        "ts": "",
        "thread": "",
        "level": level,
        "source": "",
        "message": clean,
        "player": None,
        "chat_text": None,
    }


def _tail_lines(path: Path, limit: int) -> list[str]:
    if not path.is_file():
        return []
    # Read backwards in chunks for low memory & fast tails on large logs
    chunk_size = 65536
    data = b""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        while pos > 0 and data.count(b"\n") <= limit + 20:
            read_size = min(chunk_size, pos)
            pos -= read_size
            f.seek(pos)
            data = f.read(read_size) + data
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-limit:]


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _parse_properties() -> tuple[list[dict[str, str]], dict[str, str]]:
    """Return raw lines metadata + key/value map preserving order."""
    if not PROPS_FILE.is_file():
        return [], {}
    entries: list[dict[str, str]] = []
    values: dict[str, str] = {}
    for line in PROPS_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            entries.append({"kind": "comment", "text": line})
        elif "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            entries.append({"kind": "kv", "key": k, "value": v})
            values[k] = v
        else:
            entries.append({"kind": "comment", "text": line})
    return entries, values


def _parse_simplebackups_config() -> dict[str, Any]:
    cfg_path = SERVER_DIR / "config" / "simplebackups-common.toml"
    out: dict[str, Any] = {
        "enabled": True,
        "backupType": "FULL_BACKUPS",
        "timer": 120,
        "backupsToKeep": 10,
        "maxDiskSize": "25 GB",
        "noPlayerBackups": False,
    }
    if not cfg_path.is_file():
        return out
    for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("["):
            continue
        if "=" not in s:
            continue
        k, v = [p.strip() for p in s.split("=", 1)]
        if k in out:
            if v.lower() in ("true", "false"):
                out[k] = v.lower() == "true"
            elif v.startswith('"') and v.endswith('"'):
                out[k] = v[1:-1]
            else:
                try:
                    out[k] = int(v)
                except ValueError:
                    out[k] = v
    return out


def _parse_telemetry() -> dict[str, Any]:
    res_path = TELEMETRY_DIR / "resources-latest.csv"
    samples: list[dict[str, Any]] = []
    if res_path.is_file():
        rows: list[tuple[int, float, float, float, float, float]] = []
        try:
            with res_path.open("r", encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    try:
                        rows.append((
                            int(row["epoch_ns"]),
                            float(row["rss_mib"]),
                            float(row["vms_mib"]),
                            float(row["cpu_s"]),
                            float(row["host_avail_mib"]),
                            float(row["swap_used_mib"]),
                        ))
                    except (KeyError, ValueError):
                        continue
        except Exception:
            rows = []

        # Keep last ~6 hours (~4320 samples at 5s), downsample to max 120 points
        recent = rows[-4320:]
        # Compute CPU % from deltas before downsampling
        enriched = []
        for i, r in enumerate(recent):
            cpu_pct = 0.0
            if i > 0:
                dt = (r[0] - recent[i - 1][0]) / 1e9
                if dt > 0:
                    cpu_pct = round(max(0.0, (r[3] - recent[i - 1][3]) / dt * 100.0), 1)
            enriched.append({
                "ts": int(r[0] // 1_000_000),  # epoch ms
                "rss_mib": r[1],
                "cpu_pct": cpu_pct,
                "host_avail_mib": r[4],
                "swap_used_mib": r[5],
            })

        if len(enriched) > 120:
            step = len(enriched) / 120.0
            samples = [enriched[min(int(i * step), len(enriched) - 1)] for i in range(120)]
            samples[-1] = enriched[-1]
        else:
            samples = enriched

    # Parse GC log tail (last ~768 KB)
    gc_path = TELEMETRY_DIR / "gc-latest.log"
    gc_summary: dict[str, Any] = {
        "total_pauses": 0,
        "recent_count": 0,
        "avg_ms": 0.0,
        "p95_ms": 0.0,
        "max_ms": 0.0,
        "heap_before_mib": None,
        "heap_after_mib": None,
        "heap_committed_mib": None,
        "metaspace_mib": None,
        "last_gc_ts": None,
        "recent_pauses": [],
    }
    if gc_path.is_file():
        try:
            with gc_path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                read_len = min(size, 786432)
                f.seek(size - read_len)
                tail_text = f.read(read_len).decode("utf-8", errors="replace")
            pauses = []
            last_meta = None
            for line in tail_text.splitlines():
                mp = GC_PAUSE_RE.match(line)
                if mp:
                    ts_s, _up, gc_id, kind, before_m, after_m, comm_m, ms = mp.groups()
                    pauses.append({
                        "id": int(gc_id),
                        "ts": ts_s,
                        "kind": kind.strip(),
                        "before_mib": int(before_m),
                        "after_mib": int(after_m),
                        "committed_mib": int(comm_m),
                        "ms": float(ms),
                    })
                    continue
                mm = GC_METASPACE_RE.search(line)
                if mm:
                    last_meta = round(int(mm.group(3)) / 1024.0, 1)

            if pauses:
                durations = sorted(p["ms"] for p in pauses)
                p95_idx = min(len(durations) - 1, int(len(durations) * 0.95))
                last = pauses[-1]
                gc_summary = {
                    "total_pauses": last["id"] + 1,
                    "recent_count": len(pauses),
                    "avg_ms": round(sum(durations) / len(durations), 1),
                    "p95_ms": round(durations[p95_idx], 1),
                    "max_ms": round(durations[-1], 1),
                    "heap_before_mib": last["before_mib"],
                    "heap_after_mib": last["after_mib"],
                    "heap_committed_mib": last["committed_mib"],
                    "metaspace_mib": last_meta,
                    "last_gc_ts": last["ts"],
                    "recent_pauses": pauses[-40:],
                }
        except Exception:
            pass

    return {"samples": samples, "gc": gc_summary}


def _read_pack_label() -> str:
    marker = SERVER_DIR / ".featherforge-pack"
    if marker.is_file():
        try:
            return marker.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            pass
    return "project-oneblock"


def _disk_info() -> dict[str, Any]:
    usage = shutil.disk_usage(SERVER_DIR) if SERVER_DIR.exists() else shutil.disk_usage("/")
    return {
        "ssd_total_gb": round(usage.total / (1024 ** 3), 1),
        "ssd_used_gb": round(usage.used / (1024 ** 3), 1),
        "ssd_free_gb": round(usage.free / (1024 ** 3), 1),
        "world_bytes": _dir_size_bytes(WORLD_DIR),
        "backups_bytes": _dir_size_bytes(BACKUPS_DIR),
        "mods_bytes": _dir_size_bytes(MODS_DIR),
    }


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ConsoleCommand(BaseModel):
    command: str = Field(..., min_length=1, max_length=512)


class PlayerAction(BaseModel):
    action: str
    player: str
    value: str | None = None


class WhitelistToggle(BaseModel):
    enabled: bool


class PropertiesUpdate(BaseModel):
    updates: dict[str, str]


class PowerAction(BaseModel):
    action: str


class BackupModeAction(BaseModel):
    paused: bool


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.get("/api/health")
def api_health():
    return {"ok": True, "service": "mc-panel", "target": TARGET_CONTAINER}


@app.get("/api/overview")
def api_overview():
    container = docker_inspect()
    stats = docker_stats() if container.get("running") else None
    mc = mc_status_ping() if container.get("running") else {
        "online": False, "latency_ms": None, "version": None,
        "motd": None, "players_online": 0, "players_max": 0, "players": [],
    }
    _, props = _parse_properties()
    telemetry = _parse_telemetry()
    backups = sorted(BACKUPS_DIR.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True) if BACKUPS_DIR.is_dir() else []
    mod_count = len(list(MODS_DIR.glob("*.jar"))) if MODS_DIR.is_dir() else 0

    return {
        "container": container,
        "stats": stats,
        "minecraft": mc,
        "pack": _read_pack_label(),
        "mod_count": mod_count,
        "properties_summary": {
            "motd": props.get("motd", ""),
            "gamemode": props.get("gamemode", "survival"),
            "difficulty": props.get("difficulty", "easy"),
            "max_players": props.get("max-players", "8"),
            "view_distance": props.get("view-distance", "10"),
            "simulation_distance": props.get("simulation-distance", "8"),
            "white_list": props.get("white-list", "false") == "true",
            "online_mode": props.get("online-mode", "true") == "true",
            "level_type": props.get("level-type", "").replace("\\:", ":"),
            "port": props.get("server-port", "25565"),
        },
        "gc": telemetry["gc"],
        "latest_resource": telemetry["samples"][-1] if telemetry["samples"] else None,
        "disk": _disk_info(),
        "backup_count": len(backups),
        "latest_backup": (
            {
                "name": backups[0].name,
                "size_bytes": backups[0].stat().st_size,
                "mtime": datetime.fromtimestamp(backups[0].stat().st_mtime, tz=timezone.utc).isoformat(),
            }
            if backups
            else None
        ),
        "backup_job": _backup_job,
        "endpoints": {
            "lan": f"{os.environ.get('LAN_IP', '192.168.1.70')}:25565",
            "netbird": f"{os.environ.get('NB_HOST', 'homelees.netbird.cloud')}:25565",
        },
    }


@app.post("/api/power")
def api_power(body: PowerAction):
    action = body.action.strip().lower()
    if action not in ("start", "stop", "restart"):
        raise HTTPException(status_code=400, detail="Invalid power action")
    try:
        if action == "start":
            status, data = _docker_request("POST", f"/containers/{TARGET_CONTAINER}/start", timeout=30.0)
        elif action == "stop":
            status, data = _docker_request("POST", f"/containers/{TARGET_CONTAINER}/stop?t=90", timeout=110.0)
        else:
            status, data = _docker_request("POST", f"/containers/{TARGET_CONTAINER}/restart?t=90", timeout=110.0)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Docker proxy error: {exc}")
    if status not in (200, 204, 304):
        msg = data.decode("utf-8", errors="replace").strip() or f"HTTP {status}"
        raise HTTPException(status_code=502, detail=f"Docker refused {action}: {msg}")
    # Invalidate caches
    with _stats_lock:
        _stats_cache["ts"] = 0.0
    with _slp_lock:
        _slp_cache["ts"] = 0.0
    return {"ok": True, "action": action, "status": status}


@app.post("/api/console/command")
def api_console_command(body: ConsoleCommand):
    cmd = body.command.strip()
    if cmd.startswith("/"):
        cmd = cmd[1:].strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="Empty command")
    try:
        docker_send_stdin(cmd)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to send command: {exc}")
    return {"ok": True, "command": cmd, "sent_at": datetime.now(timezone.utc).isoformat()}


@app.get("/api/logs")
def api_logs(
    tail: int = Query(default=250, ge=20, le=1500),
    level: str = Query(default="ALL"),
    q: str = Query(default=""),
):
    raw_lines = _tail_lines(LATEST_LOG, tail)
    parsed = [_parse_log_line(line, i) for i, line in enumerate(raw_lines)]
    lvl = level.upper()
    if lvl in ("INFO", "WARN", "ERROR", "CHAT"):
        parsed = [p for p in parsed if p["level"] == lvl]
    query = q.strip().lower()
    if query:
        parsed = [p for p in parsed if query in p["raw"].lower()]

    archives = []
    if LOGS_DIR.is_dir():
        for p in sorted(LOGS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file() and LOG_ARCHIVE_RE.match(p.name):
                archives.append({
                    "name": p.name,
                    "size_bytes": p.stat().st_size,
                    "mtime": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                })
    return {"lines": parsed, "archives": archives[:40]}


@app.get("/api/logs/archive/{filename}")
def api_log_archive(filename: str):
    if not LOG_ARCHIVE_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid log filename")
    path = (LOGS_DIR / filename).resolve()
    if not path.is_relative_to(LOGS_DIR.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Log file not found")
    if filename.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
            text = f.read(2_000_000)
        return Response(content=text, media_type="text/plain; charset=utf-8")
    return FileResponse(path, media_type="text/plain; charset=utf-8")


@app.get("/api/logs/stream")
async def api_logs_stream(request: Request):
    """Server-Sent Events tail of latest.log (handles log rotation cleanly)."""

    async def event_gen():
        inode = None
        offset = 0
        seq = 0
        if LATEST_LOG.is_file():
            st = LATEST_LOG.stat()
            inode = st.st_ino
            offset = st.st_size

        last_beat = time.monotonic()
        yield ": connected\n\n"

        while True:
            if await request.is_disconnected():
                break

            try:
                if LATEST_LOG.is_file():
                    st = LATEST_LOG.stat()
                    if st.st_ino != inode or st.st_size < offset:
                        inode = st.st_ino
                        offset = 0
                    if st.st_size > offset:
                        with LATEST_LOG.open("rb") as f:
                            f.seek(offset)
                            chunk = f.read(min(st.st_size - offset, 262144))
                            offset = f.tell()
                        text = chunk.decode("utf-8", errors="replace")
                        for line in text.splitlines():
                            if not line.strip():
                                continue
                            seq += 1
                            payload = json.dumps(_parse_log_line(line, seq))
                            yield f"event: log\ndata: {payload}\n\n"
                            last_beat = time.monotonic()
            except Exception:
                pass

            if time.monotonic() - last_beat >= 15.0:
                yield ": heartbeat\n\n"
                last_beat = time.monotonic()

            await asyncio.sleep(0.5)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/telemetry")
def api_telemetry():
    return {
        **_parse_telemetry(),
        "disk": _disk_info(),
        "stats": docker_stats(),
        "container": docker_inspect(),
    }


@app.get("/api/players")
def api_players():
    mc = mc_status_ping()
    online_map = {p["name"].lower(): p for p in mc.get("players", [])}
    usercache = _read_json_file(SERVER_DIR / "usercache.json", [])
    ops = _read_json_file(SERVER_DIR / "ops.json", [])
    whitelist = _read_json_file(SERVER_DIR / "whitelist.json", [])
    banned = _read_json_file(SERVER_DIR / "banned-players.json", [])
    banned_ips = _read_json_file(SERVER_DIR / "banned-ips.json", [])
    _, props = _parse_properties()

    op_names = {e.get("name", "").lower(): e for e in ops if isinstance(e, dict)}
    wl_names = {e.get("name", "").lower(): e for e in whitelist if isinstance(e, dict)}
    ban_names = {e.get("name", "").lower(): e for e in banned if isinstance(e, dict)}

    known: dict[str, dict[str, Any]] = {}
    for entry in usercache:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        key = entry["name"].lower()
        known[key] = {
            "name": entry["name"],
            "uuid": entry.get("uuid", ""),
            "last_seen": entry.get("expiresOn", ""),
            "online": key in online_map,
            "is_op": key in op_names,
            "op_level": op_names[key].get("level", 4) if key in op_names else None,
            "whitelisted": key in wl_names,
            "banned": key in ban_names,
            "ban_reason": ban_names[key].get("reason", "") if key in ban_names else None,
        }
    for key, p in online_map.items():
        if key not in known:
            known[key] = {
                "name": p["name"],
                "uuid": p.get("id", ""),
                "last_seen": "Online now",
                "online": True,
                "is_op": key in op_names,
                "op_level": op_names[key].get("level", 4) if key in op_names else None,
                "whitelisted": key in wl_names,
                "banned": key in ban_names,
                "ban_reason": ban_names[key].get("reason", "") if key in ban_names else None,
            }

    players = sorted(known.values(), key=lambda x: (not x["online"], not x["is_op"], x["name"].lower()))
    return {
        "online_count": mc.get("players_online", 0),
        "max_players": mc.get("players_max", int(props.get("max-players", "8") or 8)),
        "whitelist_enabled": props.get("white-list", "false") == "true",
        "players": players,
        "ops": ops,
        "whitelist": whitelist,
        "banned": banned,
        "banned_ips": banned_ips,
    }


@app.post("/api/players/action")
def api_player_action(body: PlayerAction):
    name = body.player.strip()
    if not PLAYER_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Invalid Minecraft username")

    act = body.action.strip().lower()
    val = (body.value or "").replace("\r", "").replace("\n", "").strip()

    if act == "op":
        cmd = f"op {name}"
    elif act == "deop":
        cmd = f"deop {name}"
    elif act == "whitelist_add":
        cmd = f"whitelist add {name}"
    elif act == "whitelist_remove":
        cmd = f"whitelist remove {name}"
    elif act == "kick":
        cmd = f"kick {name}" + (f" {val}" if val else "")
    elif act == "ban":
        cmd = f"ban {name}" + (f" {val}" if val else "")
    elif act == "pardon":
        cmd = f"pardon {name}"
    elif act == "gamemode":
        if val not in ("survival", "creative", "adventure", "spectator"):
            raise HTTPException(status_code=400, detail="Invalid gamemode")
        cmd = f"gamemode {val} {name}"
    elif act == "tell":
        if not val:
            raise HTTPException(status_code=400, detail="Message required")
        cmd = f"tell {name} {val}"
    else:
        raise HTTPException(status_code=400, detail="Unsupported player action")

    docker_send_stdin(cmd)
    return {"ok": True, "command": cmd}


@app.post("/api/players/whitelist")
def api_whitelist_toggle(body: WhitelistToggle):
    cmd = "whitelist on" if body.enabled else "whitelist off"
    docker_send_stdin(cmd)
    return {"ok": True, "command": cmd, "enabled": body.enabled}


@app.get("/api/backups")
def api_backups():
    items = []
    total_size = 0
    if BACKUPS_DIR.is_dir():
        for p in sorted(BACKUPS_DIR.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            total_size += st.st_size
            items.append({
                "name": p.name,
                "size_bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            })
    return {
        "backups": items,
        "total_bytes": total_size,
        "config": _parse_simplebackups_config(),
        "job": _backup_job,
    }


def _create_offline_zip() -> str:
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    dest = BACKUPS_DIR / f"world_{stamp}_manual.zip"
    tmp = dest.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as zf:
        for root, _dirs, files in os.walk(WORLD_DIR):
            for fn in files:
                fp = Path(root) / fn
                arc = fp.relative_to(SERVER_DIR)
                zf.write(fp, arcname=str(arc))
    os.replace(tmp, dest)
    return dest.name


@app.post("/api/backups/create")
def api_backups_create():
    info = docker_inspect()
    if info.get("running"):
        docker_send_stdin("simplebackups backup start")
        _backup_job["last_message"] = "Triggered in-game SimpleBackups snapshot (check console/list in a moment)"
        _backup_job["last_time"] = datetime.now(timezone.utc).isoformat()
        return {"ok": True, "mode": "live", "message": _backup_job["last_message"]}

    if _backup_job["running"]:
        raise HTTPException(status_code=409, detail="An offline backup is already running")

    def _run():
        _backup_job["running"] = True
        try:
            name = _create_offline_zip()
            _backup_job["last_message"] = f"Offline backup created: {name}"
            _backup_job["last_time"] = datetime.now(timezone.utc).isoformat()
        except Exception as exc:
            _backup_job["last_message"] = f"Offline backup failed: {exc}"
            _backup_job["last_time"] = datetime.now(timezone.utc).isoformat()
        finally:
            _backup_job["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "mode": "offline", "message": "Started offline world backup archive"}


@app.post("/api/backups/pause")
def api_backups_pause(body: BackupModeAction):
    cmd = "simplebackups pause" if body.paused else "simplebackups unpause"
    docker_send_stdin(cmd)
    return {"ok": True, "command": cmd, "paused": body.paused}


@app.get("/api/backups/download/{filename}")
def api_backups_download(filename: str):
    if not BACKUP_NAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid backup filename")
    path = (BACKUPS_DIR / filename).resolve()
    if not path.is_relative_to(BACKUPS_DIR.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Backup not found")
    return FileResponse(path, media_type="application/zip", filename=filename)


@app.delete("/api/backups/{filename}")
def api_backups_delete(filename: str):
    if not BACKUP_NAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid backup filename")
    path = (BACKUPS_DIR / filename).resolve()
    if not path.is_relative_to(BACKUPS_DIR.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Backup not found")
    path.unlink()
    return {"ok": True, "deleted": filename}


@app.get("/api/properties")
def api_properties_get():
    _entries, values = _parse_properties()
    fields = []
    for meta in PROPERTY_SCHEMA:
        k = meta["key"]
        fields.append({**meta, "value": values.get(k, "")})
    readonly = {k: values.get(k, "") for k in sorted(PROTECTED_KEYS) if k in values}
    return {
        "fields": fields,
        "readonly": readonly,
        "raw": values,
    }


@app.put("/api/properties")
def api_properties_put(body: PropertiesUpdate):
    if not PROPS_FILE.is_file():
        raise HTTPException(status_code=404, detail="server.properties not found")

    validated: dict[str, str] = {}
    for k, raw_val in body.updates.items():
        if k in PROTECTED_KEYS:
            raise HTTPException(status_code=400, detail=f"Property '{k}' is protected and cannot be changed here")
        if k not in SCHEMA_MAP:
            continue
        meta = SCHEMA_MAP[k]
        val = str(raw_val).replace("\r", "").replace("\n", "")
        if meta["type"] == "bool":
            if val.lower() not in ("true", "false"):
                raise HTTPException(status_code=400, detail=f"'{k}' must be true or false")
            val = val.lower()
        elif meta["type"] == "int":
            try:
                iv = int(val)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"'{k}' must be an integer")
            if iv < meta["min"] or iv > meta["max"]:
                raise HTTPException(status_code=400, detail=f"'{k}' must be between {meta['min']} and {meta['max']}")
            val = str(iv)
        elif meta["type"] == "select":
            if val not in meta["options"]:
                raise HTTPException(status_code=400, detail=f"Invalid value for '{k}'")
        validated[k] = val

    if not validated:
        raise HTTPException(status_code=400, detail="No valid settings provided")

    # Backup current server.properties (keep last 3)
    PROPS_BAK_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(PROPS_FILE, PROPS_BAK_DIR / f"server.properties.{stamp}.bak")
    old_baks = sorted(PROPS_BAK_DIR.glob("server.properties.*.bak"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in old_baks[3:]:
        old.unlink(missing_ok=True)

    # Rewrite preserving comments & order
    lines = PROPS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    written_keys: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.lstrip()
        if stripped and not stripped.startswith("#") and "=" in line:
            k, _v = line.split("=", 1)
            k_clean = k.strip()
            if k_clean in validated:
                new_lines.append(f"{k_clean}={validated[k_clean]}")
                written_keys.add(k_clean)
                continue
        new_lines.append(line)
    for k, v in validated.items():
        if k not in written_keys:
            new_lines.append(f"{k}={v}")

    tmp = PROPS_FILE.with_suffix(".properties.tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.replace(tmp, PROPS_FILE)

    return {"ok": True, "updated": validated, "restart_required": True}


@app.get("/api/mods")
def api_mods(q: str = Query(default="")):
    query = q.strip().lower()
    mods = []
    total_bytes = 0
    if MODS_DIR.is_dir():
        for p in sorted(MODS_DIR.glob("*.jar"), key=lambda x: x.name.lower()):
            st = p.stat()
            total_bytes += st.st_size
            if query and query not in p.name.lower():
                continue
            mods.append({
                "name": p.name,
                "size_bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            })
    return {"mods": mods, "count": len(mods), "total_bytes": total_bytes}


# ---------------------------------------------------------------------------
# Static SPA
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index(theme: str = Query(default=""), embed: str = Query(default="")):
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    attrs = ['lang="en"']
    attrs.append('data-theme="light"' if theme == "light" else 'data-theme="dark"')
    if embed == "1":
        attrs.append('data-embed="1"')
    html = html.replace('<html lang="en" data-theme="dark">', f"<html {' '.join(attrs)}>", 1)
    return Response(content=html, media_type="text/html; charset=utf-8")
