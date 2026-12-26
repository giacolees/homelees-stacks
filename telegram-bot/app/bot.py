"""homelees Telegram status & media bot.

* Read-only audit commands (/status, /containers, /disk, /backup, /health,
  /smart, /vpn, /updates) are always open to ALLOWED_CHATS.
* Write commands (/download, /film, /tv, /anime, /book) require an active Authelia
  session (1-to-1 Telegram <-> Authelia user binding over NetBird + 2FA).
  If locked, the bot saves the command, prompts with an [Unlock & Run] button,
  and resumes automatically after Authelia verification.
"""
import asyncio
import html
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from auth import AuthManager
from books import (
    SOURCE_LABELS as BOOK_SOURCES,
    BookClient,
    BookError,
    book_author,
    book_button_label,
    book_summary,
    book_year,
)
from media import ArrError, MediaClient, classify_releases, release_summary, validate_magnet
from smart_search import (
    SmartSearchClient,
    SmartSearchError,
    format_smart_summary,
    smart_button_label,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("homelees-bot")

TOKEN = os.environ["TG_TOKEN"]
ALLOWED_CHATS = {int(x) for x in os.environ["TG_CHAT_ID"].split(",") if x.strip()}
DOCKER = os.environ.get("DOCKER_API", "http://socket-proxy:2375")
STATUS = Path(os.environ.get("STATUS_DIR", "/status"))

FLOW_TTL = 600  # 10 min for inline download flows
BOOK_PAGE_SIZE = 6
BOOK_WATCH_TIMEOUT = 360  # 6 min max polling for Shelfmark download completion

auth = AuthManager()
media = MediaClient()
books = BookClient()
smart = SmartSearchClient()


def read_json(name):
    try:
        return json.loads((STATUS / name).read_text())
    except Exception:
        return None


def age(iso):
    try:
        s = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except Exception:
        return "?"
    if s < 90:
        return f"{int(s)}s ago"
    if s < 5400:
        return f"{int(s / 60)} min ago"
    if s < 172800:
        return f"{s / 3600:.1f} h ago"
    return f"{s / 86400:.1f} days ago"


def gb(n):
    return f"{n / 1e9:.0f} GB" if n < 1e12 else f"{n / 1e12:.1f} TB"


def bar(pct, width=10):
    full = round(pct / 100 * width)
    return "█" * full + "░" * (width - full)


def meminfo():
    m = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    return m


async def containers():
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{DOCKER}/containers/json", params={"all": "true"})
        r.raise_for_status()
        return r.json()


def allowed(update: Update) -> bool:
    chat = update.effective_chat
    u = update.effective_user
    if chat and u and chat.id in ALLOWED_CHATS and u.id in ALLOWED_CHATS:
        return True
    log.warning(
        "ignored message from chat=%s user=%s (%s)",
        chat.id if chat else None,
        u.id if u else None,
        u.username if u else None,
    )
    return False


async def reply(update: Update, text: str, reply_markup=None):
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=reply_markup
    )


def _flows(ctx: ContextTypes.DEFAULT_TYPE) -> dict[str, dict[str, Any]]:
    flows = ctx.bot_data.setdefault("flows", {})
    now = time.monotonic()
    for k in [fid for fid, f in flows.items() if now - f.get("ts", 0) > FLOW_TTL]:
        del flows[k]
    return flows


def _new_flow(ctx: ContextTypes.DEFAULT_TYPE, user_id: int, **data) -> str:
    fid = secrets.token_urlsafe(6)
    _flows(ctx)[fid] = {"user_id": user_id, "ts": time.monotonic(), **data}
    return fid


# --------------------------------------------------------- read-only commands
async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    u = update.effective_user
    rem = auth.remaining_seconds(u.id) if u else 0
    lock_s = f"🔓 unlocked ({rem // 60}m {rem % 60}s)" if rem else "🔒 locked"
    await reply(
        update,
        "<b>homelees bot</b>\n"
        "<i>Audit (always available):</i>\n"
        "/status – overview\n/containers – all containers\n/disk – disk usage\n"
        "/backup – last backup\n/health – active problems\n/smart – disk health\n"
        "/vpn – remote access peers\n/updates – pending updates\n\n"
        f"<i>Media &amp; Auth ({lock_s}):</i>\n"
        "/download &lt;title&gt; – search Film / TV / Anime / Book\n"
        "/film &lt;title&gt; – search Radarr\n"
        "/tv &lt;title&gt; – search Sonarr (TV)\n"
        "/anime &lt;title&gt; – search Sonarr (Anime)\n"
        "/book &lt;title&gt; – search Shelfmark (Books)\n"
        "/unlock – authenticate via Authelia\n"
        "/lock – lock session immediately",
    )


async def cmd_status(update: Update, ctx):
    if not allowed(update):
        return
    up = float(Path("/proc/uptime").read_text().split()[0])
    l1, l5, l15 = Path("/proc/loadavg").read_text().split()[:3]
    m = meminfo()
    mem_used = m["MemTotal"] - m["MemAvailable"]
    swap_used = m["SwapTotal"] - m["SwapFree"]
    health = read_json("health.json") or {}
    try:
        cs = await containers()
        running = sum(c["State"] == "running" for c in cs)
        unhealthy = [c["Names"][0][1:] for c in cs if "unhealthy" in c.get("Status", "")]
        ctext = f"{running}/{len(cs)} running" + (f", ⚠️ unhealthy: {', '.join(unhealthy)}" if unhealthy else "")
    except Exception as e:
        ctext = f"unavailable ({e.__class__.__name__})"
    b = read_json("backup.json") or {}
    probs = health.get("problems", [])
    lines = [
        f"<b>🖥 homelees</b> — {'✅ all good' if not probs else f'🔴 {len(probs)} problem(s)'}",
        f"⏱ up {up / 86400:.1f} days · load {l1} {l5} {l15}",
        f"🧠 RAM {mem_used / 2**30:.1f}/{m['MemTotal'] / 2**30:.1f} GiB · swap {swap_used / 2**20:.0f} MiB",
        f"📦 containers: {ctext}",
        f"💾 backup: {b.get('status', '?')} {age(b.get('time', ''))} (offsite: {b.get('offsite', '?')})",
    ]
    met = read_json("metrics.json") or {}
    for d in met.get("disks", []):
        lines.append(f"<code>{d['mount']:<11}{bar(d['pct'])} {d['pct']:>3}%</code>")
    if probs:
        lines.append("\n" + "\n".join(f"• {html.escape(str(p))}" for p in probs))
    await reply(update, "\n".join(lines))


async def cmd_containers(update: Update, ctx):
    if not allowed(update):
        return
    try:
        cs = sorted(await containers(), key=lambda c: c["Names"][0])
    except Exception as e:
        return await reply(update, f"Docker API unavailable: {html.escape(str(e))}")
    out = []
    for c in cs:
        st = c.get("Status", "")
        icon = (
            "🔴"
            if c["State"] != "running"
            else ("🟠" if "unhealthy" in st else "🟡" if "starting" in st else "🟢")
        )
        out.append(f"{icon} <b>{html.escape(c['Names'][0][1:])}</b> — {html.escape(st)}")
    await reply(update, "\n".join(out))


async def cmd_disk(update: Update, ctx):
    if not allowed(update):
        return
    met = read_json("metrics.json")
    if not met:
        return await reply(update, "No metrics yet.")
    out = [f"<b>💾 Disks</b> ({age(met['time'])})"]
    for d in met["disks"]:
        out.append(
            f"<code>{d['mount']:<11}{bar(d['pct'])} {d['pct']:>3}%</code>  {gb(d['avail'])} free of {gb(d['size'])}"
        )
    await reply(update, "\n".join(out))


async def cmd_backup(update: Update, ctx):
    if not allowed(update):
        return
    b = read_json("backup.json")
    if not b:
        return await reply(update, "No backup has run yet.")
    icon = "✅" if b.get("status") == "ok" else "❌"
    txt = f"{icon} <b>Backup {html.escape(str(b.get('status')))}</b> — {age(b.get('time', ''))}\n"
    if b.get("error"):
        txt += f"error: <code>{html.escape(str(b['error']))}</code>\n"
    txt += f"offsite (Google Drive): {html.escape(str(b.get('offsite', '?')))}\n"
    if b.get("local_repo_bytes"):
        txt += f"local repo: {gb(b['local_repo_bytes'])}\n"
    txt += "next run: nightly 03:30"
    await reply(update, txt)


async def cmd_health(update: Update, ctx):
    if not allowed(update):
        return
    h = read_json("health.json")
    if not h:
        return await reply(update, "No health data yet.")
    if h.get("ok"):
        return await reply(update, f"✅ No problems (checked {age(h['time'])})")
    await reply(
        update,
        f"🔴 <b>Problems</b> (checked {age(h['time'])})\n"
        + "\n".join(f"• {html.escape(str(p))}" for p in h.get("problems", [])),
    )


async def cmd_smart(update: Update, ctx):
    if not allowed(update):
        return
    met = read_json("metrics.json")
    if not met:
        return await reply(update, "No metrics yet.")
    s = met["smart"]
    await reply(
        update,
        f"<b>🩺 Disk health</b> ({age(met['time'])})\n"
        f"NVMe (system): {s['nvme']['health']} · wear {s['nvme']['wear']} · {s['nvme']['temp']}\n"
        f"18 TB USB HDD: {s['hdd']['health']}\n<i>{s['hdd']['note']}; I/O errors are watched every 10 min.</i>",
    )


async def cmd_vpn(update: Update, ctx):
    if not allowed(update):
        return
    met = read_json("metrics.json") or {}
    v = met.get("vpn", {})
    out = []
    if v.get("netbird"):
        out.append("<b>NetBird</b>:\n<code>" + html.escape(v["netbird"][:1500]) + "</code>")
    await reply(update, "\n".join(out) or "No VPN data.")


async def cmd_updates(update: Update, ctx):
    if not allowed(update):
        return
    met = read_json("metrics.json")
    if not met:
        return await reply(update, "No metrics yet.")
    u = met["updates"]
    txt = (
        f"<b>⬆️ Updates</b>\napt: {u['apt']} pending ({u['security']} security; "
        f"security updates install automatically)\n"
    )
    if u["reboot_needed"]:
        txt += f"🔁 reboot needed: running kernel {u['kernel_running']}, installed {u['kernel_installed']}\n"
    img = read_json("images.json")
    if not img:
        txt += "Docker images: no check yet (homelees-image-updates, daily 08:45)."
    else:
        ups = [i for i in img["images"] if i.get("update")]
        txt += f"\n<b>🐳 Docker images</b> (checked {age(img['time'])})\n"
        if not ups:
            txt += "all pinned images are current ✅\n"
        for i in sorted(ups, key=lambda i: i["stack"]):
            warn = " ⚠️ major" if i.get("major") else ""
            txt += (
                f"• <b>{html.escape(i['repo'].split('/')[-1])}</b> ({html.escape(i['stack'])}): "
                f"<code>{html.escape(i['current'])}</code> → <code>{html.escape(i['newest'])}</code>{warn}\n"
            )
        if img.get("errors"):
            txt += f"⚠️ {len(img['errors'])} image(s) could not be checked\n"
        if ups:
            txt += "Update: bump the tag in the stack + host/image-watch.yml, then compose pull &amp;&amp; up -d."
    await reply(update, txt)


# ------------------------------------------------------- auth commands
async def cmd_unlock(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    u = update.effective_user
    if u and auth.is_unlocked(u.id):
        rem = auth.remaining_seconds(u.id)
        await reply(update, f"🔓 Already unlocked ({rem // 60}m {rem % 60}s remaining). Use /lock to lock.")
        return
    await auth.start_unlock(update)


async def cmd_lock(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    u = update.effective_user
    if u:
        was = auth.lock(u.id)
        _awaiting(ctx).pop(u.id, None)
        log.info("AUTH LOCK tg_user=%s was_unlocked=%s", u.id, was)
    await reply(update, "🔒 Session locked.")


# ------------------------------------------------------- media /download flow
async def _run_lookup(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    kind: str,
    query: str,
    edit_query=None,
):
    if kind == "book":
        await _run_book_lookup(update, ctx, query, source="direct_download", edit_query=edit_query)
        return
    u = update.effective_user
    if not u:
        return
    if edit_query:
        status_msg = await edit_query.edit_message_text(
            f"🔍 Searching {kind.upper()} for <b>{html.escape(query)}</b>...",
            parse_mode=ParseMode.HTML,
        )
    else:
        status_msg = await update.effective_message.reply_text(
            f"🔍 Searching {kind.upper()} for <b>{html.escape(query)}</b>...",
            parse_mode=ParseMode.HTML,
        )
    try:
        items = await (media.lookup_movies(query) if kind == "film" else media.lookup_series(query))
    except ArrError as e:
        await status_msg.edit_text(f"⚠️ Lookup failed: <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)
        return

    if not items:
        cat = "movies" if kind == "film" else "tv"
        fid = _new_flow(
            ctx,
            u.id,
            step="magnet_only",
            category=cat,
            title=query,
            cancel_action="cancel",
            search_meta={"kind": kind, "title": query, "year": None, "user_query": query},
        )
        body = f"❌ No {kind} results found for <b>{html.escape(query)}</b>."
        if smart.enabled:
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("🔎 Smart ITA", callback_data=f"dl:smart:{fid}"),
                    InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"),
                ],
                [InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}")],
            ])
        else:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}"),
            ]])
        _flows(ctx)[fid]["fallback_text"] = body
        _flows(ctx)[fid]["fallback_markup"] = kb
        await status_msg.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    fid = _new_flow(ctx, u.id, step="pick", kind=kind, items=items, user_query=query)
    rows = []
    for idx, it in enumerate(items):
        title = it.get("title", "?")
        year = it.get("year") or "?"
        marker = " ✅" if it.get("id") and (it.get("hasFile") or it.get("statistics", {}).get("episodeFileCount")) else ""
        btn_label = f"{title} ({year}){marker}"[:60]
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"dl:pick:{fid}:{idx}")])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}")])
    await status_msg.edit_text(
        f"Select a <b>{kind}</b> for <i>{html.escape(query)}</i>:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


KIND_PROMPTS = {
    "film": "🎬 Send the name of the <b>film</b> you're searching for:",
    "tv": "📺 Send the name of the <b>TV series</b> you're searching for:",
    "anime": "🎌 Send the name of the <b>anime</b> you're searching for:",
    "book": "📚 Send the name of the <b>book</b> (or author) you're searching for:",
}


def _awaiting(ctx: ContextTypes.DEFAULT_TYPE) -> dict[int, dict[str, Any]]:
    aw = ctx.bot_data.setdefault("awaiting", {})
    now = time.monotonic()
    for uid in [k for k, v in aw.items() if now - v.get("ts", 0) > FLOW_TTL]:
        del aw[uid]
    return aw


async def _prompt_for_title(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    kind: str,
    edit_query=None,
):
    u = update.effective_user
    if not u:
        return
    fid = _new_flow(ctx, u.id, step="await_title", kind=kind)
    _awaiting(ctx)[u.id] = {"kind": kind, "fid": fid, "ts": time.monotonic()}
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}")]])
    text = KIND_PROMPTS.get(kind, "🔎 Send the title you're searching for:")
    if edit_query:
        await edit_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await reply(update, text, reply_markup=kb)


async def _start_download(update: Update, ctx: ContextTypes.DEFAULT_TYPE, kind: str | None, query: str):
    u = update.effective_user
    if not u:
        return
    _awaiting(ctx).pop(u.id, None)
    if kind:
        if query:
            await _run_lookup(update, ctx, kind, query)
        else:
            await _prompt_for_title(update, ctx, kind)
        return
    fid = _new_flow(ctx, u.id, step="type", query=query)
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎬 Film", callback_data=f"dl:type:{fid}:film"),
            InlineKeyboardButton("📺 TV Series", callback_data=f"dl:type:{fid}:tv"),
        ],
        [
            InlineKeyboardButton("🎌 Anime", callback_data=f"dl:type:{fid}:anime"),
            InlineKeyboardButton("📚 Book", callback_data=f"dl:type:{fid}:book"),
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}")],
    ])
    prompt = f"What type is <b>{html.escape(query)}</b>?" if query else "What do you want to download?"
    await reply(update, prompt, reply_markup=kb)


def _make_download_cmd(fixed_kind: str | None):
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not allowed(update):
            return
        query = " ".join(ctx.args or []).strip()
        cmd = f"/{fixed_kind}" if fixed_kind else "/download"
        cmd_label = f"{cmd} {query}".strip()

        async def resume():
            await _start_download(update, ctx, fixed_kind, query)

        if not await auth.ensure_authenticated(update, resume_fn=resume, command_label=cmd_label):
            return
        await resume()

    return handler


async def _handle_pick_film(q, ctx, u, item: dict[str, Any], user_query: str = ""):
    title = item.get("title", "?")
    year = item.get("year") or "?"
    tmdb_id = item.get("tmdbId")
    await q.edit_message_text(
        f"🔎 Checking Radarr releases for <b>{html.escape(title)} ({year})</b>...",
        parse_mode=ParseMode.HTML,
    )
    movie, newly_added = await media.ensure_movie(tmdb_id, profile_id=1)
    if movie.get("hasFile"):
        await q.edit_message_text(
            f"✅ <b>{html.escape(title)} ({year})</b> is already downloaded in Radarr.",
            parse_mode=ParseMode.HTML,
        )
        return

    rels = await media.search_movie_releases(movie["id"])
    buckets = classify_releases(rels, is_series=False)

    # Auto-grab ONLY if Italian + 1080p is found
    if buckets["italian_1080p"]:
        best = buckets["italian_1080p"][0]
        await media.grab_movie_release(best["guid"], best["indexerId"])
        log.info("GRAB FILM (auto ITA 1080p) user=%s title=%r rel=%r", u.id, title, best.get("title"))
        await q.edit_message_text(
            f"✅ <b>Downloading (Italian 1080p)</b>\n"
            f"<b>{html.escape(title)} ({year})</b>\n"
            f"<code>{html.escape(best.get('title', '?'))}</code>\n"
            f"<i>{html.escape(release_summary(best))}</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Fallback: ask user before grabbing any non-1080p or English release
    options: list[tuple[str, str, dict[str, Any]]] = []
    if buckets["italian_other"]:
        r = buckets["italian_other"][0]
        options.append(("it_oth", f"🇮🇹 Italian ({release_summary(r)})", r))
    if buckets["alt_1080p"]:
        r = buckets["alt_1080p"][0]
        options.append(("en_1080", f"🇬🇧 English 1080p ({release_summary(r)})", r))
    if buckets["alt_other"]:
        r = buckets["alt_other"][0]
        options.append(("en_oth", f"🇬🇧 English ({release_summary(r)})", r))

    fid = _new_flow(
        ctx,
        u.id,
        step="fallback_film",
        movie_id=movie["id"],
        newly_added=newly_added,
        category="movies",
        cancel_action="cancelm",
        title=f"{title} ({year})",
        options={k: r for k, _, r in options},
        search_meta={
            "kind": "film",
            "title": title,
            "year": item.get("year"),
            "user_query": user_query,
            "original_title": item.get("originalTitle") or movie.get("originalTitle") or "",
            "original_language": ((item.get("originalLanguage") or movie.get("originalLanguage") or {}).get("name") or ""),
            "imdb_id": item.get("imdbId") or movie.get("imdbId") or "",
            "studio": item.get("studio") or movie.get("studio") or "",
        },
    )
    rows = [[InlineKeyboardButton(label[:60], callback_data=f"dl:grabm:{fid}:{k}")] for k, label, _ in options]
    if smart.enabled:
        rows.append([
            InlineKeyboardButton("🔎 Smart ITA", callback_data=f"dl:smart:{fid}"),
            InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"),
        ])
        rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancelm:{fid}")])
    else:
        rows.append([
            InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancelm:{fid}"),
        ])
    if options:
        details = "\n".join(
            f"• <b>{html.escape(label)}</b>\n  <code>{html.escape(r.get('title', '?')[:90])}</code>"
            for _, label, r in options
        )
        body = (
            f"⚠️ No <b>Italian 1080p</b> release found for <b>{html.escape(title)} ({year})</b>.\n\n"
            f"Available fallbacks:\n{details}\n\nDownload one of these, or send a magnet link?"
        )
    else:
        body = (
            f"❌ No Italian or English releases found for <b>{html.escape(title)} ({year})</b>.\n\n"
            f"You can paste a magnet link to download it via qBittorrent, or cancel:"
        )
    kb = InlineKeyboardMarkup(rows)
    _flows(ctx)[fid]["fallback_text"] = body
    _flows(ctx)[fid]["fallback_markup"] = kb
    await q.edit_message_text(body, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _handle_pick_series(q, ctx, u, kind: str, item: dict[str, Any], user_query: str = ""):
    title = item.get("title", "?")
    year = item.get("year") or "?"
    tvdb_id = item.get("tvdbId")
    series_type = "anime" if kind == "anime" else "standard"
    await q.edit_message_text(
        f"🔎 Checking Sonarr releases for <b>{html.escape(title)} ({year})</b> ({series_type})...",
        parse_mode=ParseMode.HTML,
    )
    series, newly_added = await media.ensure_series(tvdb_id, series_type=series_type, profile_id=1)
    ep, rels = await media.probe_series_releases(series["id"])
    buckets = classify_releases(rels, is_series=True)
    ep_tag = f"S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d}" if ep else "S01E01"

    # Auto-grab ONLY if Italian + 1080p is found
    if buckets["italian_1080p"]:
        best = buckets["italian_1080p"][0]
        await media.grab_series_release(best["guid"], best["indexerId"])
        log.info("GRAB SERIES (auto ITA 1080p) user=%s title=%r rel=%r", u.id, title, best.get("title"))
        fid = _new_flow(
            ctx,
            u.id,
            step="series_more",
            series_id=series["id"],
            newly_added=False,
            title=f"{title} ({year})",
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔍 Search Season 1", callback_data=f"dl:ssearch:{fid}:1"),
                InlineKeyboardButton("🔍 Search All", callback_data=f"dl:ssearch:{fid}:all"),
            ],
            [InlineKeyboardButton("✅ Keep just this", callback_data=f"dl:done:{fid}")],
        ])
        await q.edit_message_text(
            f"✅ <b>Downloading (Italian 1080p)</b> for <b>{html.escape(title)} ({year})</b> ({ep_tag})\n"
            f"<code>{html.escape(best.get('title', '?'))}</code>\n"
            f"<i>{html.escape(release_summary(best))}</i>\n\n"
            f"Also trigger Sonarr search for more episodes?",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    # Fallback: ask user before grabbing any non-1080p or non-Italian release
    options: list[tuple[str, str, dict[str, Any]]] = []
    if buckets["italian_other"]:
        r = buckets["italian_other"][0]
        options.append(("it_oth", f"🇮🇹 Italian ({release_summary(r)})", r))
    if buckets["alt_1080p"]:
        r = buckets["alt_1080p"][0]
        options.append(("alt_1080", f"🌐 1080p ({release_summary(r)})", r))
    if buckets["alt_other"]:
        r = buckets["alt_other"][0]
        options.append(("alt_oth", f"🌐 Other ({release_summary(r)})", r))

    fid = _new_flow(
        ctx,
        u.id,
        step="fallback_series",
        series_id=series["id"],
        newly_added=newly_added,
        category="tv",
        cancel_action="cancels",
        title=f"{title} ({year})",
        options={k: r for k, _, r in options},
        search_meta={
            "kind": kind,
            "title": title,
            "year": item.get("year"),
            "user_query": user_query,
            "original_title": item.get("originalTitle") or "",
            "original_language": ((item.get("originalLanguage") or {}).get("name") or ""),
            "imdb_id": item.get("imdbId") or series.get("imdbId") or "",
            "studio": item.get("network") or series.get("network") or "",
        },
    )
    rows = [[InlineKeyboardButton(label[:60], callback_data=f"dl:grabs:{fid}:{k}")] for k, label, _ in options]
    rows.append([
        InlineKeyboardButton("🔍 Search Season 1", callback_data=f"dl:ssearch:{fid}:1"),
        InlineKeyboardButton("🔍 Search All", callback_data=f"dl:ssearch:{fid}:all"),
    ])
    if smart.enabled:
        rows.append([
            InlineKeyboardButton("🔎 Smart ITA", callback_data=f"dl:smart:{fid}"),
            InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"),
        ])
        rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancels:{fid}")])
    else:
        rows.append([
            InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancels:{fid}"),
        ])
    if options:
        details = "\n".join(
            f"• <b>{html.escape(label)}</b>\n  <code>{html.escape(r.get('title', '?')[:90])}</code>"
            for _, label, r in options
        )
        body = (
            f"⚠️ No <b>Italian 1080p</b> release found for <b>{html.escape(title)} ({year})</b> (checked {ep_tag}).\n\n"
            f"Available fallbacks:\n{details}\n\nWhat would you like to do?"
        )
    else:
        body = (
            f"⚠️ No Italian, English, or Japanese releases found for <b>{html.escape(title)} ({year})</b> ({ep_tag}).\n\n"
            f"You can still trigger a Sonarr season/series search or cancel:"
        )
    kb = InlineKeyboardMarkup(rows)
    _flows(ctx)[fid]["fallback_text"] = body
    _flows(ctx)[fid]["fallback_markup"] = kb
    await q.edit_message_text(body, parse_mode=ParseMode.HTML, reply_markup=kb)


def _render_smart_results(
    fid: str,
    flow: dict[str, Any],
    title: str,
    results: list[Any],
    stats: dict[str, Any],
    verified: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    cancel_act = flow.get("cancel_action", "cancel")
    nav_row = []
    if flow.get("fallback_text") and flow.get("fallback_markup"):
        nav_row.append(InlineKeyboardButton("⬅️ Back", callback_data=f"dl:smartback:{fid}"))
    nav_row.append(InlineKeyboardButton("🧲 Send Magnet", callback_data=f"dl:magnet:{fid}"))

    if not results:
        rows = [nav_row, [InlineKeyboardButton("❌ Cancel", callback_data=f"dl:{cancel_act}:{fid}")]]
        text = (
            f"❌ <b>Smart ITA</b> found no Italian or MULTi candidates for <b>{html.escape(title)}</b> "
            f"<i>(checked {stats.get('unique_count', 0)} unique releases)</i>.\n\n"
            f"You can go back, paste a magnet link, or cancel:"
        )
        return text, InlineKeyboardMarkup(rows)

    if verified:
        mode_tag = "🌐 AI Web-Verified"
    elif stats.get("ai_used"):
        mode_tag = "🤖 AI"
    else:
        mode_tag = "⚡ Heuristic"
    ita_t = (stats.get("italian_title") or "").strip()
    aka = f" / <i>{html.escape(ita_t)}</i>" if ita_t and ita_t.lower() != title.lower() else ""

    lines = [
        f"🔎 <b>Smart ITA ({mode_tag}) — {html.escape(title)}</b>{aka}\n"
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for idx, sr in enumerate(results):
        num = idx + 1
        rel_title = str(sr.release.get("title") or "?")
        lines.append(
            f"{num}. <b>{html.escape(format_smart_summary(sr))}</b>\n"
            f"   <code>{html.escape(rel_title[:110])}</code>"
        )
        rows.append([
            InlineKeyboardButton(
                smart_button_label(num, sr),
                callback_data=f"dl:smartgrab:{fid}:{idx}",
            )
        ])

    has_uncertain = any(sr.tier in ("probable", "trap") for sr in results)
    if smart.deep_verify_enabled and has_uncertain and not verified:
        rows.append([InlineKeyboardButton("🌐 Deep Verify Audio (Web)", callback_data=f"dl:smartverify:{fid}")])
    rows.append(nav_row)
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"dl:{cancel_act}:{fid}")])
    lines.append("\n<i>🇮🇹 Confirmed ITA · 🟡 MULTi · 🌍 Original audio · ⚠️ Trap / SUB-only</i>")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _handle_smart_search(q, ctx: ContextTypes.DEFAULT_TYPE, u, fid: str, flow: dict[str, Any]):
    meta = flow.get("search_meta") or {}
    title = str(meta.get("title") or flow.get("title") or "?")
    kind = str(meta.get("kind") or ("film" if flow.get("category") == "movies" else "tv"))
    year = meta.get("year")
    user_query = str(meta.get("user_query") or "")

    flow["ts"] = time.monotonic()
    await q.edit_message_text(
        f"🔎 Running Smart ITA search for <b>{html.escape(title)}</b>...",
        parse_mode=ParseMode.HTML,
    )

    async def on_status(msg_text: str):
        try:
            await q.edit_message_text(
                f"{html.escape(msg_text)}\n<b>{html.escape(title)}</b>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass

    results, stats = await smart.search(
        kind=kind,
        title=title,
        year=year,
        user_query=user_query,
        limit=5,
        on_status=on_status,
        original_title=str(meta.get("original_title") or ""),
        original_language=str(meta.get("original_language") or ""),
        imdb_id=str(meta.get("imdb_id") or ""),
        studio=str(meta.get("studio") or ""),
    )
    flow["ts"] = time.monotonic()
    flow["smart_results"] = results
    flow["smart_stats"] = stats

    text, kb = _render_smart_results(fid, flow, title, results, stats, verified=False)
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _handle_smart_verify(q, ctx: ContextTypes.DEFAULT_TYPE, u, fid: str, flow: dict[str, Any]):
    results = flow.get("smart_results") or []
    meta = flow.get("search_meta") or {}
    title = str(meta.get("title") or flow.get("title") or "?")
    kind = str(meta.get("kind") or ("film" if flow.get("category") == "movies" else "tv"))
    year = meta.get("year")
    stats = flow.get("smart_stats") or {}

    if not results:
        await q.edit_message_text("⏳ Results expired.")
        return
    flow["ts"] = time.monotonic()
    await q.edit_message_text(
        f"🌐 Verifying MULTi / uncertain audio tracks via web search for <b>{html.escape(title)}</b>...\n"
        f"<i>(This takes ~20–40s)</i>",
        parse_mode=ParseMode.HTML,
    )
    verified_results = await smart.verify_candidates(kind, title, year, results)
    flow["ts"] = time.monotonic()
    if verified_results:
        flow["smart_results"] = verified_results
        text, kb = _render_smart_results(fid, flow, title, verified_results, stats, verified=True)
    else:
        text, kb = _render_smart_results(fid, flow, title, results, stats, verified=False)
        text = "⚠️ <i>Web verification timed out — showing previous results.</i>\n\n" + text
    await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _handle_smart_grab(q, ctx: ContextTypes.DEFAULT_TYPE, u, fid: str, flow: dict[str, Any], idx: int):
    results = flow.get("smart_results") or []
    if idx < 0 or idx >= len(results):
        await q.edit_message_text("⏳ Option expired.")
        return
    sr = results[idx]
    rel = sr.release
    rel_title = str(rel.get("title") or "?")
    category = flow.get("category", "movies")
    title = flow.get("title", rel_title)

    await q.edit_message_text(
        f"⏳ Sending to qBittorrent (<code>{category}</code>)...\n<code>{html.escape(rel_title[:110])}</code>",
        parse_mode=ParseMode.HTML,
    )
    kind_res, payload = await smart.resolve_download(rel)
    if kind_res == "magnet":
        await media.add_magnet(str(payload), category=category)
    else:
        await media.add_torrent_bytes(bytes(payload), category=category)

    _flows(ctx).pop(fid, None)
    log.info(
        "SMART GRAB user=%s category=%s tier=%s via=%s title=%r rel=%r",
        u.id, category, sr.tier, kind_res, title, rel_title,
    )
    note = (
        "Episode-order priority &amp; early Sonarr import will run automatically for TV packs."
        if category == "tv"
        else "Radarr will import it automatically once finished."
    )
    warn = (
        "\n🌍 <i>Original audio (no Italian dub found — Bazarr can look for Italian subtitles).</i>"
        if sr.tier == "original"
        else ("\n⚠️ <i>Note: MULTi audio was not verified before grabbing.</i>" if sr.tier != "confirmed" else "")
    )
    await q.edit_message_text(
        f"✅ <b>Queued in qBittorrent</b> (<code>{category}</code>)\n"
        f"<b>{html.escape(title)}</b>\n"
        f"<code>{html.escape(rel_title[:140])}</code>\n"
        f"<i>{html.escape(format_smart_summary(sr))}</i>\n"
        f"<i>{note}</i>{warn}",
        parse_mode=ParseMode.HTML,
    )


# ------------------------------------------------------- book /book flow (Shelfmark)
def _book_page_content(fid: str, flow: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    items: list[dict[str, Any]] = flow["items"]
    page: int = flow["page"]
    source: str = flow["source"]
    query: str = flow["query"]
    total = len(items)
    start = page * BOOK_PAGE_SIZE
    end = min(start + BOOK_PAGE_SIZE, total)
    page_items = items[start:end]

    src_label = BOOK_SOURCES.get(source, source)
    lines = [
        f"📚 <b>{html.escape(query)}</b> ({html.escape(src_label)} · {start + 1}–{end} of {total}):\n"
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for offset, rel in enumerate(page_items):
        abs_idx = start + offset
        num = abs_idx + 1
        title = str(rel.get("title") or "?").strip()
        author = book_author(rel)
        if len(author) > 55:
            author = author[:54].rstrip() + "…"
        year = book_year(rel)
        meta = f" — {html.escape(author)}" if author else ""
        if year:
            meta += f" ({html.escape(year)})"
        lines.append(
            f"{num}. <b>{html.escape(title[:90])}</b>{meta}\n"
            f"   <code>{html.escape(book_summary(rel))}</code>"
        )
        rows.append([
            InlineKeyboardButton(
                book_button_label(num, rel),
                callback_data=f"dl:bpick:{fid}:{abs_idx}",
            )
        ])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dl:bpage:{fid}:{page - 1}"))
    if end < total:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"dl:bpage:{fid}:{page + 1}"))
    if nav:
        rows.append(nav)

    other_src = "libgen" if source == "direct_download" else "direct_download"
    other_label = BOOK_SOURCES.get(other_src, other_src)
    rows.append([
        InlineKeyboardButton(f"🔎 Try {other_label}", callback_data=f"dl:bsrc:{fid}:{other_src}"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _run_book_lookup(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    query: str,
    source: str = "direct_download",
    edit_query=None,
):
    u = update.effective_user
    if not u:
        return
    src_label = BOOK_SOURCES.get(source, source)
    hint = "\n<i>(First search can take 30–60s while clearing Anna's Archive protection)</i>" if source == "direct_download" else ""
    searching_text = f"🔍 Searching Shelfmark ({html.escape(src_label)}) for <b>{html.escape(query)}</b>...{hint}"
    if edit_query:
        status_msg = await edit_query.edit_message_text(searching_text, parse_mode=ParseMode.HTML)
    else:
        status_msg = await update.effective_message.reply_text(searching_text, parse_mode=ParseMode.HTML)

    if not books.ready:
        await status_msg.edit_text("⚠️ Shelfmark integration is not configured.", parse_mode=ParseMode.HTML)
        return

    try:
        items = await books.search(query, source=source)
    except BookError as e:
        await status_msg.edit_text(
            f"⚠️ Book search failed: <code>{html.escape(str(e))}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if not items:
        other_src = "libgen" if source == "direct_download" else "direct_download"
        other_label = BOOK_SOURCES.get(other_src, other_src)
        fid = _new_flow(ctx, u.id, step="book_empty", query=query, source=source, items=[], page=0)
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🔎 Try {other_label}", callback_data=f"dl:bsrc:{fid}:{other_src}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancel:{fid}"),
        ]])
        await status_msg.edit_text(
            f"❌ No book results on {html.escape(src_label)} for <b>{html.escape(query)}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    fid = _new_flow(ctx, u.id, step="book_pick", query=query, source=source, items=items, page=0)
    text, kb = _book_page_content(fid, _flows(ctx)[fid])
    await status_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _watch_book_download(
    bot,
    chat_id: int,
    msg_id: int,
    task_id: str,
    title: str,
    author: str,
    summary: str,
):
    deadline = time.monotonic() + BOOK_WATCH_TIMEOUT
    header = f"<b>{html.escape(title)}</b>" + (f" — {html.escape(author)}" if author else "")
    while time.monotonic() < deadline:
        await asyncio.sleep(5)
        try:
            status = await books.get_status()
        except BookError:
            continue
        state, info = books.find_task(status, task_id)
        if state == "complete":
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=(
                        f"✅ <b>Downloaded &amp; sent to Calibre-Web-Automated</b>\n"
                        f"{header}\n"
                        f"<i>{html.escape(summary)}</i>\n"
                        f"It will appear in your library / e-reader OPDS shortly."
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            return
        if state in ("error", "cancelled"):
            detail = str((info or {}).get("status_message") or state)
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=(
                        f"❌ <b>Book download {html.escape(state)}</b>\n"
                        f"{header}\n"
                        f"<code>{html.escape(detail[:250])}</code>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            return
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg_id,
            text=(
                f"⏳ <b>Still downloading in Shelfmark</b>\n"
                f"{header}\n"
                f"<i>{html.escape(summary)}</i>\n"
                f"Check Shelfmark or Calibre-Web-Automated in a moment."
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


async def _handle_pick_book(q, ctx: ContextTypes.DEFAULT_TYPE, u, rel: dict[str, Any]):
    title = str(rel.get("title") or "?").strip()
    author = book_author(rel)
    if len(author) > 60:
        author = author[:59].rstrip() + "…"
    summary = book_summary(rel)
    source = str(rel.get("source") or "direct_download")
    task_id = str(rel.get("source_id") or "")
    header = f"<b>{html.escape(title)}</b>" + (f" — {html.escape(author)}" if author else "")

    await q.edit_message_text(
        f"⏳ Queueing {header} in Shelfmark...",
        parse_mode=ParseMode.HTML,
    )
    await books.download(rel)
    log.info("QUEUE BOOK user=%s source=%s id=%s title=%r", u.id, source, task_id, title)
    msg = await q.edit_message_text(
        f"⏳ <b>Downloading via Shelfmark</b>\n"
        f"{header}\n"
        f"<i>{html.escape(summary)} · {html.escape(BOOK_SOURCES.get(source, source))}</i>\n"
        f"Waiting for download to finish and transfer to Calibre-Web-Automated...",
        parse_mode=ParseMode.HTML,
    )
    if task_id and msg:
        bg_tasks: set[asyncio.Task] = ctx.bot_data.setdefault("bg_tasks", set())
        t = asyncio.create_task(
            _watch_book_download(ctx.bot, msg.chat_id, msg.message_id, task_id, title, author, summary)
        )
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)


async def cb_download(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    q = update.callback_query
    u = update.effective_user
    if not q or not u:
        return
    await q.answer()

    parts = (q.data or "").split(":")
    if len(parts) < 3 or parts[0] != "dl":
        return
    action, fid = parts[1], parts[2]
    flow = _flows(ctx).get(fid)
    if not flow or flow.get("user_id") != u.id:
        await q.edit_message_text("⏳ This menu expired. Run /download again.")
        return

    # Re-verify session is still unlocked on every write callback
    if action not in ("cancel", "cancelm", "cancels", "done") and not auth.is_unlocked(u.id):
        await auth.start_unlock(update, command_label="continue download")
        return

    try:
        if action == "cancel":
            _flows(ctx).pop(fid, None)
            aw = _awaiting(ctx).get(u.id)
            if aw and aw.get("fid") == fid:
                _awaiting(ctx).pop(u.id, None)
            await q.edit_message_text("❌ Cancelled.")
            return
        if action == "done":
            _flows(ctx).pop(fid, None)
            await q.edit_message_text(f"✅ Done for <b>{html.escape(flow['title'])}</b>.", parse_mode=ParseMode.HTML)
            return
        if action == "cancelm":
            _flows(ctx).pop(fid, None)
            aw = _awaiting(ctx).get(u.id)
            if aw and aw.get("fid") == fid:
                _awaiting(ctx).pop(u.id, None)
            if flow.get("newly_added"):
                await media.unmonitor_movie(flow["movie_id"])
            await q.edit_message_text(
                f"❌ Cancelled <b>{html.escape(flow['title'])}</b>"
                + (" (left unmonitored)." if flow.get("newly_added") else "."),
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "cancels":
            _flows(ctx).pop(fid, None)
            aw = _awaiting(ctx).get(u.id)
            if aw and aw.get("fid") == fid:
                _awaiting(ctx).pop(u.id, None)
            if flow.get("newly_added"):
                await media.unmonitor_series(flow["series_id"])
            await q.edit_message_text(
                f"❌ Cancelled <b>{html.escape(flow['title'])}</b>"
                + (" (left unmonitored)." if flow.get("newly_added") else "."),
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "magnet":
            category = flow.get("category", "movies")
            title = flow.get("title", "this item")
            cancel_act = flow.get("cancel_action", "cancel")
            flow["ts"] = time.monotonic()
            _awaiting(ctx)[u.id] = {
                "mode": "magnet",
                "category": category,
                "title": title,
                "fid": fid,
                "ts": time.monotonic(),
            }
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"dl:{cancel_act}:{fid}")]])
            await q.edit_message_text(
                f"🧲 Paste the <b>magnet link</b> for <b>{html.escape(title)}</b>\n"
                f"<i>Must start with <code>magnet:?xt=urn:btih:...</code> (category: <code>{category}</code>).</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return
        if action == "type" and len(parts) == 4:
            kind = parts[3]
            query = flow.get("query", "")
            _flows(ctx).pop(fid, None)
            if query:
                await _run_lookup(update, ctx, kind, query, edit_query=q)
            else:
                await _prompt_for_title(update, ctx, kind, edit_query=q)
            return
        if action == "pick" and len(parts) == 4:
            idx = int(parts[3])
            item = flow["items"][idx]
            kind = flow["kind"]
            user_query = flow.get("user_query", "")
            _flows(ctx).pop(fid, None)
            if kind == "film":
                await _handle_pick_film(q, ctx, u, item, user_query=user_query)
            else:
                await _handle_pick_series(q, ctx, u, kind, item, user_query=user_query)
            return
        if action == "smart":
            if not smart.enabled:
                await q.edit_message_text("⚠️ Smart ITA search is disabled.")
                return
            await _handle_smart_search(q, ctx, u, fid, flow)
            return
        if action == "smartverify":
            if not smart.deep_verify_enabled:
                await q.edit_message_text("⚠️ Deep Verify is disabled.")
                return
            await _handle_smart_verify(q, ctx, u, fid, flow)
            return
        if action == "smartback":
            fb_text = flow.get("fallback_text")
            fb_kb = flow.get("fallback_markup")
            if not fb_text or not fb_kb:
                await q.edit_message_text("⏳ Previous menu expired.")
                return
            flow["ts"] = time.monotonic()
            await q.edit_message_text(fb_text, parse_mode=ParseMode.HTML, reply_markup=fb_kb)
            return
        if action == "smartgrab" and len(parts) == 4:
            if not smart.enabled:
                await q.edit_message_text("⚠️ Smart ITA search is disabled.")
                return
            await _handle_smart_grab(q, ctx, u, fid, flow, int(parts[3]))
            return
        if action == "grabm" and len(parts) == 4:
            key = parts[3]
            rel = flow["options"].get(key)
            _flows(ctx).pop(fid, None)
            if not rel:
                await q.edit_message_text("⏳ Option expired.")
                return
            await media.grab_movie_release(rel["guid"], rel["indexerId"])
            log.info("GRAB FILM (fallback %s) user=%s title=%r rel=%r", key, u.id, flow["title"], rel.get("title"))
            await q.edit_message_text(
                f"✅ <b>Downloading</b> <b>{html.escape(flow['title'])}</b>\n"
                f"<code>{html.escape(rel.get('title', '?'))}</code>\n"
                f"<i>{html.escape(release_summary(rel))}</i>",
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "grabs" and len(parts) == 4:
            key = parts[3]
            rel = flow["options"].get(key)
            _flows(ctx).pop(fid, None)
            if not rel:
                await q.edit_message_text("⏳ Option expired.")
                return
            await media.grab_series_release(rel["guid"], rel["indexerId"])
            log.info("GRAB SERIES (fallback %s) user=%s title=%r rel=%r", key, u.id, flow["title"], rel.get("title"))
            await q.edit_message_text(
                f"✅ <b>Downloading</b> <b>{html.escape(flow['title'])}</b>\n"
                f"<code>{html.escape(rel.get('title', '?'))}</code>\n"
                f"<i>{html.escape(release_summary(rel))}</i>",
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "ssearch" and len(parts) == 4:
            scope = parts[3]
            season = 1 if scope == "1" else None
            _flows(ctx).pop(fid, None)
            await media.trigger_series_search(flow["series_id"], season_number=season)
            log.info("SONARR SEARCH (%s) user=%s title=%r", scope, u.id, flow["title"])
            label = "Season 1" if season == 1 else "all monitored episodes"
            await q.edit_message_text(
                f"🔍 Triggered Sonarr search ({label}) for <b>{html.escape(flow['title'])}</b>.",
                parse_mode=ParseMode.HTML,
            )
            return
        if action == "bpage" and len(parts) == 4:
            new_page = int(parts[3])
            items = flow.get("items") or []
            max_page = max(0, (len(items) - 1) // BOOK_PAGE_SIZE)
            flow["page"] = max(0, min(new_page, max_page))
            flow["ts"] = time.monotonic()
            text, kb = _book_page_content(fid, flow)
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        if action == "bsrc" and len(parts) == 4:
            new_src = parts[3]
            query = flow["query"]
            _flows(ctx).pop(fid, None)
            await _run_book_lookup(update, ctx, query, source=new_src, edit_query=q)
            return
        if action == "bpick" and len(parts) == 4:
            idx = int(parts[3])
            items = flow.get("items") or []
            _flows(ctx).pop(fid, None)
            if idx < 0 or idx >= len(items):
                await q.edit_message_text("⏳ Option expired.")
                return
            await _handle_pick_book(q, ctx, u, items[idx])
            return
    except (ArrError, BookError, SmartSearchError) as e:
        await q.edit_message_text(f"⚠️ Error: <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    u = update.effective_user
    msg = update.effective_message
    if not u or not msg or not msg.text:
        return
    aw = _awaiting(ctx).pop(u.id, None)
    if not aw:
        await cmd_help(update, ctx)
        return

    if aw.get("mode") == "magnet":
        magnet = validate_magnet(msg.text)
        if not magnet:
            aw["ts"] = time.monotonic()
            _awaiting(ctx)[u.id] = aw
            await reply(
                update,
                "⚠️ That doesn't look like a valid magnet link (must start with <code>magnet:?xt=urn:btih:...</code>). Try again or tap Cancel.",
            )
            return
        category = aw["category"]
        title = aw.get("title", "magnet")
        _flows(ctx).pop(aw.get("fid", ""), None)

        async def resume_magnet():
            try:
                await media.add_magnet(magnet, category=category)
                log.info("MAGNET ADD user=%s category=%s title=%r", u.id, category, title)
                arr = "Radarr" if category == "movies" else "Sonarr"
                await reply(
                    update,
                    f"🧲 <b>Magnet added to qBittorrent</b> (category: <code>{category}</code>)\n"
                    f"<b>{html.escape(title)}</b>\n"
                    f"<i>{arr} will import it automatically once finished.</i>",
                )
            except ArrError as e:
                await reply(update, f"⚠️ Failed to add magnet: <code>{html.escape(str(e))}</code>")

        if not await auth.ensure_authenticated(update, resume_fn=resume_magnet, command_label=f"magnet ({title})"):
            return
        await resume_magnet()
        return

    kind = aw["kind"]
    _flows(ctx).pop(aw.get("fid", ""), None)
    query = msg.text.strip()
    if not query:
        await _prompt_for_title(update, ctx, kind)
        return

    async def resume():
        await _run_lookup(update, ctx, kind, query)

    if not await auth.ensure_authenticated(update, resume_fn=resume, command_label=f"/{kind} {query}"):
        return
    await resume()


async def unknown(update: Update, ctx):
    if not allowed(update):
        return
    await cmd_help(update, ctx)


def main():
    app = Application.builder().token(TOKEN).build()
    for name, fn in {
        "start": cmd_help,
        "help": cmd_help,
        "status": cmd_status,
        "containers": cmd_containers,
        "disk": cmd_disk,
        "backup": cmd_backup,
        "health": cmd_health,
        "smart": cmd_smart,
        "vpn": cmd_vpn,
        "updates": cmd_updates,
        "unlock": cmd_unlock,
        "lock": cmd_lock,
        "download": _make_download_cmd(None),
        "film": _make_download_cmd("film"),
        "tv": _make_download_cmd("tv"),
        "anime": _make_download_cmd("anime"),
        "book": _make_download_cmd("book"),
        "books": _make_download_cmd("book"),
    }.items():
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(cb_download, pattern=r"^dl:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.ALL, unknown))

    async def post_init(a: Application):
        await auth.start_server(a)
        await a.bot.set_my_commands([
            ("download", "Download Film / TV / Anime / Book"),
            ("film", "Search & download a Film"),
            ("tv", "Search & download a TV Series"),
            ("anime", "Search & download an Anime"),
            ("book", "Search & download a Book"),
            ("unlock", "Authenticate session via Authelia"),
            ("lock", "Lock authenticated session"),
            ("status", "Overview"),
            ("containers", "All containers"),
            ("disk", "Disk usage"),
            ("backup", "Last backup"),
            ("health", "Active problems"),
            ("smart", "Disk health"),
            ("vpn", "Remote access peers"),
            ("updates", "Pending updates"),
            ("help", "Help"),
        ])

    async def post_shutdown(a: Application):
        await auth.stop_server()

    app.post_init = post_init
    app.post_shutdown = post_shutdown
    log.info("starting; authorised chat ids %s; mapped auth users %s", sorted(ALLOWED_CHATS), auth.user_map)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
