"""Library inspection, 2-step delete confirmation, and granular TV/Anime scope UI helpers."""
import html
import logging
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from media import (
    MediaClient,
    classify_releases,
    fmt_size,
    format_file_mediainfo,
    parse_number_selection,
    release_summary,
    summarize_series_mediainfo,
)

log = logging.getLogger("homelees-bot.library")

EP_PICK_PAGE_SIZE = 16
EP_MAN_PAGE_SIZE = 12


def _chunk(items: list[Any], n: int) -> list[list[Any]]:
    return [items[i : i + n] for i in range(0, len(items), n)]


# ------------------------------------------------------------ Movie Info Card
def render_movie_library_card(fid: str, movie: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    title = movie.get("title", "?")
    year = movie.get("year") or "?"
    mf = movie.get("movieFile") or {}
    mi = format_file_mediainfo(mf)

    lines = [
        f"🎬 <b>{html.escape(title)} ({year})</b> — ✅ In Library\n",
        f"🔊 <b>Audio:</b> {html.escape(mi['audio'])}",
        f"💬 <b>Subs:</b> {html.escape(mi['subs'])}",
        f"🎞 <b>Video:</b> {html.escape(mi['video'])} ({html.escape(mi['quality'])})",
        f"💾 <b>Size:</b> {html.escape(mi['size'])}" + (f" · ⏱ {html.escape(mi['runtime'])}" if mi["runtime"] else ""),
    ]
    if mi["path"]:
        lines.append(f"📁 <code>{html.escape(mi['path'][:140])}</code>")

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔎 Search Better / ITA", callback_data=f"dl:msearch:{fid}")],
        [
            InlineKeyboardButton("🗑️ Delete Film", callback_data=f"dl:delm:{fid}"),
            InlineKeyboardButton("❌ Close", callback_data=f"dl:done:{fid}"),
        ],
    ])
    return "\n".join(lines), kb


def render_movie_delete_confirm(fid: str, movie: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    title = movie.get("title", "?")
    year = movie.get("year") or "?"
    mf = movie.get("movieFile") or {}
    mi = format_file_mediainfo(mf)
    text = (
        f"⚠️ <b>Confirm permanent delete?</b>\n\n"
        f"🎬 <b>{html.escape(title)} ({year})</b>\n"
        f"💾 <b>Size:</b> {html.escape(mi['size'])}\n"
        + (f"📁 <code>{html.escape(mi['path'][:140])}</code>\n" if mi["path"] else "")
        + "\n<i>Removes movie &amp; file from Radarr/library (qBittorrent seeding untouched).</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚠️ Yes, Delete Film", callback_data=f"dl:delm_ok:{fid}")],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"dl:libback:{fid}")],
    ])
    return text, kb


# ----------------------------------------------------------- Series Info Card
def _season_breakdown(
    episodes: list[dict[str, Any]], ep_files_by_id: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    by_s: dict[int, dict[str, Any]] = {}
    for ep in episodes:
        sn = int(ep.get("seasonNumber", 0))
        bucket = by_s.setdefault(sn, {"season": sn, "total": 0, "have": 0, "bytes": 0, "episodes": []})
        bucket["total"] += 1
        bucket["episodes"].append(ep)
        if ep.get("hasFile"):
            bucket["have"] += 1
            ef = ep_files_by_id.get(int(ep.get("episodeFileId") or 0))
            if ef:
                bucket["bytes"] += int(ef.get("size") or 0)
    # Include regular seasons (>=1) and Season 0 only if it has downloaded files
    seasons = [v for sn, v in sorted(by_s.items()) if sn >= 1 or v["have"] > 0]
    for v in seasons:
        v["episodes"].sort(key=lambda e: int(e.get("episodeNumber", 0)))
    return seasons


def render_series_library_card(
    fid: str,
    series: dict[str, Any],
    episodes: list[dict[str, Any]],
    ep_files: list[dict[str, Any]],
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    year = series.get("year") or "?"
    ep_files_by_id = {int(ef["id"]): ef for ef in ep_files if ef.get("id")}
    seasons = _season_breakdown(episodes, ep_files_by_id)
    summary = summarize_series_mediainfo(ep_files)

    reg_total = sum(s["total"] for s in seasons if s["season"] >= 1)
    reg_have = sum(s["have"] for s in seasons if s["season"] >= 1)

    lines = [
        f"📺 <b>{html.escape(title)} ({year})</b> — ✅ In Library ({reg_have}/{reg_total} eps · {summary['size']})\n",
        f"🔊 <b>Audio:</b> {html.escape(summary['audio'])}",
        f"💬 <b>Subs:</b> {html.escape(summary['subs'])}",
        f"🎞 <b>Video:</b> {html.escape(summary['video'])}\n",
        "<b>Seasons:</b>",
    ]
    for s in seasons[:12]:
        s_lbl = f"S{s['season']:02d}" if s["season"] >= 1 else "Specials"
        sz_part = f" · {fmt_size(s['bytes'])}" if s["bytes"] > 0 else ""
        lines.append(f"• <b>{s_lbl}</b>: {s['have']}/{s['total']} eps{sz_part}")
    if len(seasons) > 12:
        lines.append(f"<i>…and {len(seasons) - 12} more seasons</i>")

    rows = [
        [InlineKeyboardButton("⬇️ Download / Grab More", callback_data=f"dl:scope:{fid}")],
        [InlineKeyboardButton("📋 Inspect / Delete Episodes", callback_data=f"dl:epman:{fid}")],
        [
            InlineKeyboardButton("🗑️ Delete Entire Series", callback_data=f"dl:dels:{fid}"),
            InlineKeyboardButton("❌ Close", callback_data=f"dl:done:{fid}"),
        ],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_series_delete_confirm(
    fid: str, series: dict[str, Any], ep_files: list[dict[str, Any]]
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    year = series.get("year") or "?"
    total_sz = fmt_size(sum(int(ef.get("size") or 0) for ef in ep_files))
    text = (
        f"⚠️ <b>Confirm permanent delete of ENTIRE series?</b>\n\n"
        f"📺 <b>{html.escape(title)} ({year})</b>\n"
        f"🎞 <b>Files:</b> {len(ep_files)} episode file(s) ({total_sz})\n\n"
        f"<i>Removes series &amp; all library files from Sonarr (qBittorrent seeding untouched).</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚠️ Yes, Delete Entire Series", callback_data=f"dl:dels_ok:{fid}")],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"dl:libback:{fid}")],
    ])
    return text, kb


# ----------------------------------------------- Episode Inspection & Delete
def render_epman_seasons(
    fid: str, series: dict[str, Any], seasons: list[dict[str, Any]]
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    have_seasons = [s for s in seasons if s["have"] > 0]
    lines = [f"📋 <b>{html.escape(title)}</b> — pick a season to inspect or delete episodes:"]
    btns = []
    for s in have_seasons:
        lbl = f"S{s['season']:02d}" if s["season"] >= 1 else "S00"
        btns.append(
            InlineKeyboardButton(
                f"{lbl} ({s['have']}/{s['total']} · {fmt_size(s['bytes'])})"[:30],
                callback_data=f"dl:epm_s:{fid}:{s['season']}",
            )
        )
    rows = _chunk(btns, 2)
    rows.append([InlineKeyboardButton("⬅️ Back to Series Info", callback_data=f"dl:libback:{fid}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_epman_list(
    fid: str,
    series: dict[str, Any],
    season_info: dict[str, Any],
    ep_files_by_id: dict[int, dict[str, Any]],
    page: int = 0,
    multi_season: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    sn = season_info["season"]
    s_lbl = f"S{sn:02d}" if sn >= 1 else "Specials"
    have_eps = [e for e in season_info["episodes"] if e.get("hasFile")]
    total = len(have_eps)
    max_page = max(0, (total - 1) // EP_MAN_PAGE_SIZE)
    page = max(0, min(page, max_page))
    start = page * EP_MAN_PAGE_SIZE
    chunk = have_eps[start : start + EP_MAN_PAGE_SIZE]

    lines = [
        f"📋 <b>{html.escape(title)} — {s_lbl}</b> ({total} downloaded · {fmt_size(season_info['bytes'])})\n"
        f"Tap an episode to view audio/subtitle tracks or delete it:"
    ]
    btns = []
    for ep in chunk:
        en = int(ep.get("episodeNumber", 0))
        ef = ep_files_by_id.get(int(ep.get("episodeFileId") or 0))
        sz = fmt_size(ef.get("size") or 0) if ef else "?"
        btns.append(InlineKeyboardButton(f"E{en:02d} · {sz}"[:20], callback_data=f"dl:epm_i:{fid}:{ep['id']}"))
    rows = _chunk(btns, 3)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dl:epm_p:{fid}:{page - 1}"))
    if start + EP_MAN_PAGE_SIZE < total:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"dl:epm_p:{fid}:{page + 1}"))
    if nav:
        rows.append(nav)

    if have_eps:
        rows.append([InlineKeyboardButton(f"🗑️ Delete All {s_lbl} ({total} eps)", callback_data=f"dl:delsn:{fid}:{sn}")])
    back_cb = f"dl:epman:{fid}" if multi_season else f"dl:libback:{fid}"
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=back_cb)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_episode_detail(
    fid: str, series: dict[str, Any], ep: dict[str, Any], ef: dict[str, Any]
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    sn = int(ep.get("seasonNumber", 0))
    en = int(ep.get("episodeNumber", 0))
    ep_title = ep.get("title") or "?"
    mi = format_file_mediainfo(ef)

    lines = [
        f"🎞 <b>{html.escape(title)} — S{sn:02d}E{en:02d}</b>\n"
        f"<i>{html.escape(ep_title)}</i>\n",
        f"🔊 <b>Audio:</b> {html.escape(mi['audio'])}",
        f"💬 <b>Subs:</b> {html.escape(mi['subs'])}",
        f"🎞 <b>Video:</b> {html.escape(mi['video'])} ({html.escape(mi['quality'])})",
        f"💾 <b>Size:</b> {html.escape(mi['size'])}" + (f" · ⏱ {html.escape(mi['runtime'])}" if mi["runtime"] else ""),
    ]
    if mi["path"]:
        lines.append(f"📁 <code>{html.escape(mi['path'][:140])}</code>")

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑️ Delete This Episode", callback_data=f"dl:dele:{fid}:{ep['id']}")],
        [InlineKeyboardButton(f"⬅️ Back to S{sn:02d}", callback_data=f"dl:epm_s:{fid}:{sn}")],
    ])
    return "\n".join(lines), kb


def render_episode_delete_confirm(
    fid: str, series: dict[str, Any], ep: dict[str, Any], ef: dict[str, Any]
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    sn = int(ep.get("seasonNumber", 0))
    en = int(ep.get("episodeNumber", 0))
    mi = format_file_mediainfo(ef)
    text = (
        f"⚠️ <b>Confirm permanent delete of episode?</b>\n\n"
        f"🎞 <b>{html.escape(title)} — S{sn:02d}E{en:02d}</b> ({html.escape(ep.get('title') or '?')})\n"
        f"💾 <b>Size:</b> {html.escape(mi['size'])}\n"
        + (f"📁 <code>{html.escape(mi['path'][:140])}</code>\n" if mi["path"] else "")
        + "\n<i>Deletes file from Sonarr/library and unmonitors this episode (qBittorrent untouched).</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚠️ Yes, Delete Episode", callback_data=f"dl:dele_ok:{fid}:{ep['id']}")],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"dl:epm_i:{fid}:{ep['id']}")],
    ])
    return text, kb


def render_season_delete_confirm(
    fid: str, series: dict[str, Any], season_info: dict[str, Any]
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    sn = season_info["season"]
    s_lbl = f"S{sn:02d}" if sn >= 1 else "Specials"
    text = (
        f"⚠️ <b>Confirm permanent delete of {s_lbl}?</b>\n\n"
        f"📺 <b>{html.escape(title)} — {s_lbl}</b>\n"
        f"🎞 <b>Files:</b> {season_info['have']} episode file(s) ({fmt_size(season_info['bytes'])})\n\n"
        f"<i>Deletes all {s_lbl} files from Sonarr/library and unmonitors {s_lbl} (qBittorrent untouched).</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"⚠️ Yes, Delete {s_lbl}", callback_data=f"dl:delsn_ok:{fid}:{sn}")],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"dl:epm_s:{fid}:{sn}")],
    ])
    return text, kb


# -------------------------------------------- Granular Download Scope Pickers
def render_scope_menu(
    fid: str,
    series: dict[str, Any],
    seasons: list[dict[str, Any]],
    has_existing: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    year = series.get("year") or "?"
    reg_seasons = [s for s in seasons if s["season"] >= 1]
    total_eps = sum(s["total"] for s in reg_seasons)
    have_eps = sum(s["have"] for s in reg_seasons)

    lines = [
        f"📺 <b>{html.escape(title)} ({year})</b>",
        f"<i>{len(reg_seasons)} season(s) · {total_eps} episode(s)"
        + (f" ({have_eps} already in library)" if have_eps else "")
        + "</i>\n",
        "What would you like to download?",
    ]
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("📦 Entire Series", callback_data=f"dl:sc_all:{fid}")],
    ]
    if len(reg_seasons) >= 1:
        rows.append([
            InlineKeyboardButton("📂 Pick Season(s)", callback_data=f"dl:sc_seas:{fid}"),
            InlineKeyboardButton("🎞️ Pick Episode(s)", callback_data=f"dl:sc_eps:{fid}"),
        ])
    bottom = []
    if has_existing:
        bottom.append(InlineKeyboardButton("⬅️ Library Info", callback_data=f"dl:libback:{fid}"))
    bottom.append(InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancels:{fid}"))
    rows.append(bottom)
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_season_picker(
    fid: str,
    series: dict[str, Any],
    seasons: list[dict[str, Any]],
    selected: set[int],
    smart_enabled: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    reg_seasons = [s for s in seasons if s["season"] >= 1]
    sel_list = sorted(selected)
    sel_str = ", ".join(f"S{s:02d}" for s in sel_list) if sel_list else "none"
    lines = [
        f"📂 <b>{html.escape(title)}</b> — toggle season(s) to download:\n"
        f"Selected: <b>{sel_str}</b>"
    ]
    btns = []
    for s in reg_seasons:
        sn = s["season"]
        mark = "✅ " if sn in selected else ""
        have_s = f" ({s['have']}/{s['total']})" if s["have"] else f" ({s['total']})"
        btns.append(InlineKeyboardButton(f"{mark}S{sn:02d}{have_s}"[:20], callback_data=f"dl:stog:{fid}:{sn}"))
    rows = _chunk(btns, 3)

    if sel_list:
        action_row = [InlineKeyboardButton(f"⬇️ Search ({len(sel_list)})", callback_data=f"dl:sgo:{fid}")]
        if smart_enabled:
            action_row.append(InlineKeyboardButton("🔎 Smart ITA", callback_data=f"dl:ssmart:{fid}"))
        rows.append(action_row)
    rows.append([
        InlineKeyboardButton("⬅️ Back", callback_data=f"dl:scope:{fid}"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancels:{fid}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_ep_season_chooser(
    fid: str, series: dict[str, Any], seasons: list[dict[str, Any]]
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    reg_seasons = [s for s in seasons if s["season"] >= 1]
    lines = [f"🎞️ <b>{html.escape(title)}</b> — pick which season's episodes to choose from:"]
    btns = [
        InlineKeyboardButton(
            f"S{s['season']:02d} ({s['have']}/{s['total']})" if s["have"] else f"S{s['season']:02d} ({s['total']} eps)",
            callback_data=f"dl:eppick_s:{fid}:{s['season']}",
        )
        for s in reg_seasons
    ]
    rows = _chunk(btns, 3)
    rows.append([
        InlineKeyboardButton("⬅️ Back", callback_data=f"dl:scope:{fid}"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancels:{fid}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_episode_picker(
    fid: str,
    series: dict[str, Any],
    season_info: dict[str, Any],
    selected_eps: set[int],
    page: int = 0,
    smart_enabled: bool = False,
    multi_season: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    title = series.get("title", "?")
    sn = season_info["season"]
    eps = season_info["episodes"]
    total = len(eps)
    max_page = max(0, (total - 1) // EP_PICK_PAGE_SIZE)
    page = max(0, min(page, max_page))
    start = page * EP_PICK_PAGE_SIZE
    chunk = eps[start : start + EP_PICK_PAGE_SIZE]

    sel_sorted = sorted(selected_eps)
    if not sel_sorted:
        sel_str = "none"
    elif len(sel_sorted) <= 8:
        sel_str = ", ".join(f"E{n:02d}" for n in sel_sorted)
    else:
        sel_str = f"{len(sel_sorted)} episodes ({sel_sorted[0]}..{sel_sorted[-1]})"

    lines = [
        f"🎞️ <b>{html.escape(title)} — S{sn:02d}</b> ({total} eps)\n"
        f"Selected: <b>{sel_str}</b>\n"
        f"<i>Tap episodes to toggle (✓ = already in library), or type a range:</i>"
    ]
    btns = []
    for ep in chunk:
        en = int(ep.get("episodeNumber", 0))
        mark = "✅ " if en in selected_eps else ""
        have = "✓" if ep.get("hasFile") else ""
        btns.append(InlineKeyboardButton(f"{mark}E{en:02d}{have}", callback_data=f"dl:etog:{fid}:{en}"))
    rows = _chunk(btns, 4)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dl:epage:{fid}:{page - 1}"))
    if start + EP_PICK_PAGE_SIZE < total:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"dl:epage:{fid}:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append([InlineKeyboardButton("⌨️ Type range (e.g. 1-5, 8)", callback_data=f"dl:erange:{fid}")])
    if sel_sorted:
        act = [InlineKeyboardButton(f"⬇️ Search ({len(sel_sorted)})", callback_data=f"dl:ego:{fid}")]
        if smart_enabled:
            act.append(InlineKeyboardButton("🔎 Smart ITA", callback_data=f"dl:esmart:{fid}"))
        rows.append(act)

    back_cb = f"dl:sc_eps:{fid}" if multi_season else f"dl:scope:{fid}"
    rows.append([
        InlineKeyboardButton("⬅️ Back", callback_data=back_cb),
        InlineKeyboardButton("❌ Cancel", callback_data=f"dl:cancels:{fid}"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def build_scope_label(seasons: list[int] | None = None, season: int | None = None, ep_nums: list[int] | None = None) -> str:
    if season is not None and ep_nums:
        if len(ep_nums) == 1:
            return f"S{season:02d}E{ep_nums[0]:02d}"
        return f"S{season:02d}"
    if seasons:
        if len(seasons) == 1:
            return f"S{seasons[0]:02d}"
        return f"S{seasons[0]:02d}-S{seasons[-1]:02d}"
    return ""
