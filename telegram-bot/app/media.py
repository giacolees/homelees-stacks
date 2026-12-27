"""Radarr & Sonarr async client for homelees Telegram bot.

Least-privilege design:
- Communicates only with http://radarr:7878 and http://sonarr:8989 over the
  isolated arr-bot Docker bridge network, and qbit-add-proxy (add-only).
- Delete operations are limited to Radarr/Sonarr library files (after explicit
  2-step Telegram confirmation within an unlocked Authelia session); qBittorrent
  remains strictly add-only.
"""
import asyncio
import os
import re
from collections import Counter
from typing import Any

import httpx

BAD_SOURCES = ("cam", "telesync", "workprint", "telecine", "ts", "hdcam", "hdts")


class ArrError(Exception):
    pass


def fmt_size(num_bytes: int | float) -> str:
    b = float(num_bytes or 0)
    if b <= 0:
        return "?"
    if b >= 1e9:
        return f"{b / 1e9:.1f} GB"
    return f"{b / 1e6:.0f} MB"


def _resolution(release: dict[str, Any]) -> int:
    q = (release.get("quality") or {}).get("quality") or {}
    res = int(q.get("resolution") or 0)
    if res:
        return res
    text = f"{q.get('name', '')} {release.get('title', '')}"
    for r in (2160, 1080, 720, 576, 480):
        if f"{r}p" in text.lower():
            return r
    return 0


def _source_rank(release: dict[str, Any]) -> int:
    q = (release.get("quality") or {}).get("quality") or {}
    name = f"{q.get('source', '')} {q.get('name', '')} {release.get('title', '')}".lower()
    if any(re.search(rf"\b{b}\b", name) for b in BAD_SOURCES):
        return 0
    if "bluray" in name or "remux" in name:
        return 3
    if "web" in name:
        return 2
    return 1


def _res_label(release: dict[str, Any]) -> str:
    res = _resolution(release)
    if res:
        return f"{res}p"
    qname = ((release.get("quality") or {}).get("quality") or {}).get("name")
    return qname or "SD"


def _lang_names(release: dict[str, Any]) -> list[str]:
    return [l.get("name", "") for l in (release.get("languages") or []) if l.get("name")]


def release_summary(release: dict[str, Any]) -> str:
    langs = "/".join(_lang_names(release)) or "?"
    res = _res_label(release)
    seeds = release.get("seeders")
    seed_s = f"{seeds}s" if seeds is not None else "nzb"
    size_s = fmt_size(release.get("size", 0))
    return f"{res} · {langs} · {seed_s} · {size_s}"


def classify_releases(releases: list[dict[str, Any]], is_series: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Bucket non-rejected releases into Italian+1080p vs fallback tiers.

    Buckets:
      - italian_1080p : Italian audio + 1080p (auto-grab target)
      - italian_other : Italian audio + non-1080p
      - alt_1080p     : English (or Japanese for TV/Anime) + 1080p
      - alt_other     : English (or Japanese for TV/Anime) + non-1080p
    """
    buckets: dict[str, list[dict[str, Any]]] = {
        "italian_1080p": [],
        "italian_other": [],
        "alt_1080p": [],
        "alt_other": [],
    }
    for rel in releases:
        if rel.get("rejected"):
            continue
        langs = {l.lower() for l in _lang_names(rel)}
        res = _resolution(rel)
        is_1080 = res == 1080
        is_ita = "italian" in langs
        is_eng = "english" in langs
        is_jpn = "japanese" in langs

        if is_ita:
            buckets["italian_1080p" if is_1080 else "italian_other"].append(rel)
        elif is_eng or (is_series and is_jpn):
            buckets["alt_1080p" if is_1080 else "alt_other"].append(rel)

    def sort_key(r: dict[str, Any]):
        return (
            _source_rank(r),
            int(r.get("seeders") or 0),
            int(r.get("customFormatScore") or 0),
            -_resolution(r),
        )

    for k in buckets:
        buckets[k].sort(key=sort_key, reverse=True)
    return buckets


def validate_magnet(text: str) -> str | None:
    """Extract and validate a magnet:? URI containing a BitTorrent infohash."""
    m = re.search(r"magnet:\?[^\s]+", text.strip(), re.IGNORECASE)
    if not m:
        return None
    uri = m.group(0)
    if not re.search(r"[?&]xt=urn:(btih:[a-fA-F0-9]{32,40}|btih:[a-zA-Z2-7]{32}|btmh:[a-fA-F0-9]+)", uri, re.IGNORECASE):
        return None
    return uri


def _fmt_lang_counts(raw: str) -> str:
    """Format slash-separated MediaInfo language codes like 'ita/ita/ita/jpn' -> 'ita (×3), jpn'."""
    parts = [p.strip().lower() for p in re.split(r"[/,;]+", raw or "") if p.strip()]
    if not parts:
        return ""
    counts = Counter(parts)
    out = []
    for lang, cnt in counts.items():
        out.append(f"{lang} (×{cnt})" if cnt > 1 else lang)
    return ", ".join(out)


def format_file_mediainfo(media_file: dict[str, Any]) -> dict[str, str]:
    """Extract readable audio, subtitle, video, quality, and size metadata from a Radarr/Sonarr file object."""
    mi = media_file.get("mediaInfo") or {}
    qname = ((media_file.get("quality") or {}).get("quality") or {}).get("name") or "?"
    size_s = fmt_size(media_file.get("size") or 0)

    audio_langs = _fmt_lang_counts(mi.get("audioLanguages") or "")
    if not audio_langs:
        arr_langs = [l.get("name", "") for l in (media_file.get("languages") or []) if l.get("name")]
        audio_langs = ", ".join(arr_langs) or "unknown"
    audio_codec = (mi.get("audioCodec") or "").strip()
    audio_ch = mi.get("audioChannels")
    audio_meta = " ".join(x for x in (audio_codec, f"{audio_ch}" if audio_ch else "") if x)
    audio_str = f"{audio_langs} ({audio_meta})" if audio_meta else audio_langs

    sub_langs = _fmt_lang_counts(mi.get("subtitles") or "") or "none"

    res = (mi.get("resolution") or "").strip()
    vcodec = (mi.get("videoCodec") or "").strip()
    bit_depth = mi.get("videoBitDepth")
    hdr = (mi.get("videoDynamicRangeType") or mi.get("videoDynamicRange") or "").strip()
    vparts = [x for x in (res, vcodec, f"{bit_depth}-bit" if bit_depth and int(bit_depth) >= 10 else "", hdr) if x]
    video_str = " · ".join(vparts) if vparts else qname

    return {
        "quality": qname,
        "size": size_s,
        "audio": audio_str,
        "subs": sub_langs,
        "video": video_str,
        "runtime": (mi.get("runTime") or "").strip(),
        "path": (media_file.get("relativePath") or media_file.get("path") or "").strip(),
    }


def summarize_series_mediainfo(episode_files: list[dict[str, Any]]) -> dict[str, str]:
    """Aggregate audio/subtitle languages, video codecs, and total size across a series' downloaded files."""
    if not episode_files:
        return {"audio": "none", "subs": "none", "video": "none", "size": "0 MB"}
    audio_set: list[str] = []
    sub_set: list[str] = []
    vcodecs: Counter[str] = Counter()
    acodecs: Counter[str] = Counter()
    qualities: Counter[str] = Counter()
    total_bytes = 0

    for ef in episode_files:
        total_bytes += int(ef.get("size") or 0)
        qname = ((ef.get("quality") or {}).get("quality") or {}).get("name")
        if qname:
            qualities[qname] += 1
        mi = ef.get("mediaInfo") or {}
        for tok in re.split(r"[/,;]+", mi.get("audioLanguages") or ""):
            t = tok.strip().lower()
            if t and t not in audio_set:
                audio_set.append(t)
        if not mi.get("audioLanguages"):
            for l in (ef.get("languages") or []):
                n = (l.get("name") or "").strip().lower()
                if n and n not in audio_set:
                    audio_set.append(n)
        for tok in re.split(r"[/,;]+", mi.get("subtitles") or ""):
            t = tok.strip().lower()
            if t and t not in sub_set:
                sub_set.append(t)
        vc = (mi.get("videoCodec") or "").strip()
        if vc:
            vcodecs[vc] += 1
        ac = (mi.get("audioCodec") or "").strip()
        if ac:
            acodecs[ac] += 1

    top_q = qualities.most_common(1)[0][0] if qualities else "?"
    top_vc = vcodecs.most_common(1)[0][0] if vcodecs else ""
    top_ac = acodecs.most_common(1)[0][0] if acodecs else ""
    audio_str = ", ".join(audio_set) if audio_set else "unknown"
    if top_ac:
        audio_str += f" ({top_ac})"
    return {
        "audio": audio_str,
        "subs": ", ".join(sub_set) if sub_set else "none",
        "video": f"{top_q} · {top_vc}" if top_vc else top_q,
        "size": fmt_size(total_bytes),
    }


def parse_number_selection(text: str, valid_numbers: set[int]) -> list[int]:
    """Parse user range text like '1-5, 8, 10-12' or 'all' against a set of valid integers."""
    raw = (text or "").strip().lower()
    if not raw:
        return []
    if raw in ("all", "tutte", "tutti", "*"):
        return sorted(valid_numbers)
    selected: set[int] = set()
    for chunk in re.split(r"[,;\s]+", raw):
        if not chunk:
            continue
        # Strip optional leading 'e', 'ep', 's' prefixes
        c = re.sub(r"^(?:ep?|s)", "", chunk, flags=re.IGNORECASE)
        if "-" in c:
            parts = c.split("-", 1)
            p1 = re.sub(r"^(?:ep?|s)", "", parts[0], flags=re.IGNORECASE)
            p2 = re.sub(r"^(?:ep?|s)", "", parts[1], flags=re.IGNORECASE)
            if p1.isdigit() and p2.isdigit():
                lo, hi = int(p1), int(p2)
                if lo > hi:
                    lo, hi = hi, lo
                for n in range(lo, min(hi, lo + 500) + 1):
                    if n in valid_numbers:
                        selected.add(n)
        elif c.isdigit():
            n = int(c)
            if n in valid_numbers:
                selected.add(n)
    return sorted(selected)


def _fuzzy_match_local(term: str, items: list[dict[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    """Match a query against local Radarr/Sonarr library items (title + alternateTitles) when upstream lookup fails."""
    q_norm = re.sub(r"[^a-z0-9]+", " ", (term or "").lower()).strip()
    if not q_norm:
        return []
    q_tokens = [t.rstrip("s") if len(t) > 3 else t for t in q_norm.split()]
    scored: list[tuple[int, dict[str, Any]]] = []
    for it in items:
        names = [it.get("title") or "", it.get("originalTitle") or ""]
        names += [a.get("title") or "" for a in (it.get("alternateTitles") or []) if isinstance(a, dict)]
        best = 0
        for name in names:
            n_norm = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
            if not n_norm:
                continue
            if n_norm == q_norm:
                best = max(best, 100)
            elif q_norm in n_norm or n_norm in q_norm:
                best = max(best, 80)
            else:
                n_tokens = {t.rstrip("s") if len(t) > 3 else t for t in n_norm.split()}
                hits = sum(1 for qt in q_tokens if qt in n_tokens)
                if q_tokens and hits >= max(1, len(q_tokens) - 1) and hits / len(q_tokens) >= 0.6:
                    best = max(best, int(60 * hits / len(q_tokens)))
        if best > 0:
            scored.append((best, it))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [it for _, it in scored[:limit]]


class MediaClient:
    def __init__(self) -> None:
        self.radarr_url = os.environ.get("RADARR_URL", "http://radarr:7878").rstrip("/")
        self.radarr_key = os.environ.get("RADARR_API_KEY", "").strip()
        self.sonarr_url = os.environ.get("SONARR_URL", "http://sonarr:8989").rstrip("/")
        self.sonarr_key = os.environ.get("SONARR_API_KEY", "").strip()
        self.qbit_url = os.environ.get("QBIT_URL", "http://qbit-add-proxy:8080").rstrip("/")
        self.qbit_user = os.environ.get("QBITTORRENT_USER", "").strip()
        self.qbit_pass = os.environ.get("QBITTORRENT_PASSWORD", "").strip()

    @property
    def radarr_ready(self) -> bool:
        return bool(self.radarr_url and self.radarr_key)

    @property
    def sonarr_ready(self) -> bool:
        return bool(self.sonarr_url and self.sonarr_key)

    async def _req(
        self, base: str, key: str, method: str, path: str, params=None, json_body=None, timeout: float = 20.0
    ) -> Any:
        if not key:
            raise ArrError("API key not configured.")
        url = f"{base}/api/v3/{path.lstrip('/')}"
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.request(method, url, headers={"X-Api-Key": key}, params=params, json=json_body)
                if r.status_code >= 400:
                    raise ArrError(f"{method} {path} failed ({r.status_code}): {r.text[:200]}")
                return r.json() if r.content else None
        except httpx.HTTPError as e:
            raise ArrError(f"Connection error: {e}") from e

    # ----------------------------------------------------------------- Radarr
    async def lookup_movies(self, term: str, limit: int = 5) -> list[dict[str, Any]]:
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                res = await self._req(self.radarr_url, self.radarr_key, "GET", "movie/lookup", params={"term": term})
                return (res or [])[:limit]
            except ArrError as e:
                last_err = e
                if attempt == 0:
                    await asyncio.sleep(1.5)
        # Upstream lookup (TMDB) failed after retry: fall back to local Radarr library
        try:
            local = await self._req(self.radarr_url, self.radarr_key, "GET", "movie") or []
            matches = _fuzzy_match_local(term, local, limit=limit)
            if matches:
                return matches
        except ArrError:
            pass
        raise last_err  # type: ignore[misc]

    async def ensure_movie(self, tmdb_id: int, profile_id: int = 1) -> tuple[dict[str, Any], bool]:
        existing = await self._req(self.radarr_url, self.radarr_key, "GET", "movie", params={"tmdbId": tmdb_id})
        if existing:
            return existing[0], False
        lookup = await self._req(
            self.radarr_url, self.radarr_key, "GET", "movie/lookup/tmdb", params={"tmdbId": tmdb_id}
        )
        lookup["qualityProfileId"] = profile_id  # 1 = Any (1080p prioritized, allows all for fallback inspection)
        lookup["rootFolderPath"] = "/data/Movies"
        lookup["monitored"] = True
        lookup["minimumAvailability"] = "released"
        lookup["addOptions"] = {"searchForMovie": False}
        added = await self._req(self.radarr_url, self.radarr_key, "POST", "movie", json_body=lookup)
        return added, True

    async def search_movie_releases(self, movie_id: int) -> list[dict[str, Any]]:
        return await self._req(
            self.radarr_url, self.radarr_key, "GET", "release", params={"movieId": movie_id}, timeout=60.0
        ) or []

    async def grab_movie_release(self, guid: str, indexer_id: int) -> Any:
        return await self._req(
            self.radarr_url,
            self.radarr_key,
            "POST",
            "release",
            json_body={"guid": guid, "indexerId": indexer_id},
            timeout=30.0,
        )

    async def unmonitor_movie(self, movie_id: int) -> None:
        m = await self._req(self.radarr_url, self.radarr_key, "GET", f"movie/{movie_id}")
        m["monitored"] = False
        await self._req(self.radarr_url, self.radarr_key, "PUT", f"movie/{movie_id}", json_body=m)

    async def get_movie(self, movie_id: int) -> dict[str, Any]:
        return await self._req(self.radarr_url, self.radarr_key, "GET", f"movie/{movie_id}")

    async def delete_movie(self, movie_id: int, delete_files: bool = True) -> None:
        await self._req(
            self.radarr_url,
            self.radarr_key,
            "DELETE",
            f"movie/{movie_id}",
            params={
                "deleteFiles": "true" if delete_files else "false",
                "addImportExclusion": "false",
            },
            timeout=30.0,
        )

    # ----------------------------------------------------------------- Sonarr
    async def lookup_series(self, term: str, limit: int = 5) -> list[dict[str, Any]]:
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                res = await self._req(self.sonarr_url, self.sonarr_key, "GET", "series/lookup", params={"term": term})
                return (res or [])[:limit]
            except ArrError as e:
                last_err = e
                if attempt == 0:
                    await asyncio.sleep(1.5)
        # Upstream lookup (SkyHook/TVDB) failed after retry: fall back to local Sonarr library
        try:
            local = await self._req(self.sonarr_url, self.sonarr_key, "GET", "series") or []
            matches = _fuzzy_match_local(term, local, limit=limit)
            if matches:
                return matches
        except ArrError:
            pass
        raise last_err  # type: ignore[misc]

    async def ensure_series(
        self, tvdb_id: int, series_type: str = "standard", profile_id: int = 1
    ) -> tuple[dict[str, Any], bool]:
        existing = await self._req(self.sonarr_url, self.sonarr_key, "GET", "series", params={"tvdbId": tvdb_id})
        if existing:
            return existing[0], False
        lookup_list = await self._req(
            self.sonarr_url, self.sonarr_key, "GET", "series/lookup", params={"term": f"tvdb:{tvdb_id}"}
        )
        if not lookup_list:
            raise ArrError(f"Series tvdb:{tvdb_id} not found.")
        payload = lookup_list[0]
        payload["qualityProfileId"] = profile_id  # 1 = Any (allows all resolutions for fallback inspection)
        payload["rootFolderPath"] = "/data/TV Shows"
        payload["seriesType"] = series_type
        payload["monitored"] = True
        payload["seasonFolder"] = True
        payload["addOptions"] = {"searchForMissingEpisodes": False}
        added = await self._req(self.sonarr_url, self.sonarr_key, "POST", "series", json_body=payload)
        return added, True

    async def probe_series_releases(self, series_id: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        eps = await self._req(self.sonarr_url, self.sonarr_key, "GET", "episode", params={"seriesId": series_id}) or []
        regular = [e for e in eps if e.get("seasonNumber", 0) >= 1]
        regular.sort(key=lambda e: (e.get("seasonNumber", 0), e.get("episodeNumber", 0)))
        if not regular:
            return None, []
        ep = regular[0]
        rels = await self._req(
            self.sonarr_url, self.sonarr_key, "GET", "release", params={"episodeId": ep["id"]}, timeout=60.0
        ) or []
        return ep, rels

    async def grab_series_release(self, guid: str, indexer_id: int) -> Any:
        return await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "POST",
            "release",
            json_body={"guid": guid, "indexerId": indexer_id},
            timeout=30.0,
        )

    async def trigger_series_search(self, series_id: int, season_number: int | None = None) -> Any:
        if season_number is not None:
            body = {"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": season_number}
        else:
            body = {"name": "SeriesSearch", "seriesId": series_id}
        return await self._req(self.sonarr_url, self.sonarr_key, "POST", "command", json_body=body)

    async def unmonitor_series(self, series_id: int) -> None:
        s = await self._req(self.sonarr_url, self.sonarr_key, "GET", f"series/{series_id}")
        s["monitored"] = False
        await self._req(self.sonarr_url, self.sonarr_key, "PUT", f"series/{series_id}", json_body=s)

    async def get_series(self, series_id: int) -> dict[str, Any]:
        return await self._req(self.sonarr_url, self.sonarr_key, "GET", f"series/{series_id}")

    async def get_series_episodes(self, series_id: int) -> list[dict[str, Any]]:
        return await self._req(
            self.sonarr_url, self.sonarr_key, "GET", "episode", params={"seriesId": series_id}
        ) or []

    async def get_series_episode_files(self, series_id: int) -> list[dict[str, Any]]:
        return await self._req(
            self.sonarr_url, self.sonarr_key, "GET", "episodefile", params={"seriesId": series_id}
        ) or []

    async def search_season_releases(self, series_id: int, season_number: int) -> list[dict[str, Any]]:
        return await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "GET",
            "release",
            params={"seriesId": series_id, "seasonNumber": season_number},
            timeout=60.0,
        ) or []

    async def search_episode_releases(self, episode_id: int) -> list[dict[str, Any]]:
        return await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "GET",
            "release",
            params={"episodeId": episode_id},
            timeout=60.0,
        ) or []

    async def set_seasons_monitored(self, series_id: int, monitored_seasons: set[int]) -> dict[str, Any]:
        s = await self.get_series(series_id)
        for sea in s.get("seasons") or []:
            sn = sea.get("seasonNumber")
            sea["monitored"] = sn in monitored_seasons
        s["monitored"] = bool(monitored_seasons)
        return await self._req(self.sonarr_url, self.sonarr_key, "PUT", f"series/{series_id}", json_body=s)

    async def set_episodes_monitored(self, episode_ids: list[int], monitored: bool) -> Any:
        if not episode_ids:
            return None
        return await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "PUT",
            "episode/monitor",
            json_body={"episodeIds": episode_ids, "monitored": monitored},
        )

    async def trigger_episodes_search(self, episode_ids: list[int]) -> Any:
        return await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "POST",
            "command",
            json_body={"name": "EpisodeSearch", "episodeIds": episode_ids},
        )

    async def delete_series(self, series_id: int, delete_files: bool = True) -> None:
        await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "DELETE",
            f"series/{series_id}",
            params={
                "deleteFiles": "true" if delete_files else "false",
                "addImportListExclusion": "false",
            },
            timeout=30.0,
        )

    async def delete_episode_file(self, episode_file_id: int) -> None:
        await self._req(
            self.sonarr_url,
            self.sonarr_key,
            "DELETE",
            f"episodefile/{episode_file_id}",
            timeout=30.0,
        )

    async def delete_episode_and_unmonitor(self, episode_id: int, episode_file_id: int) -> None:
        await self.delete_episode_file(episode_file_id)
        await self.set_episodes_monitored([episode_id], monitored=False)

    async def delete_season_files_and_unmonitor(
        self, series_id: int, season_number: int, episode_file_ids: list[int]
    ) -> int:
        deleted = 0
        for ef_id in set(episode_file_ids):
            await self.delete_episode_file(ef_id)
            deleted += 1
        s = await self.get_series(series_id)
        for sea in s.get("seasons") or []:
            if sea.get("seasonNumber") == season_number:
                sea["monitored"] = False
        await self._req(self.sonarr_url, self.sonarr_key, "PUT", f"series/{series_id}", json_body=s)
        return deleted

    # ------------------------------------------------- qBittorrent (add-only)
    async def add_magnet(self, magnet_uri: str, category: str) -> None:
        if not self.qbit_url or not self.qbit_user or not self.qbit_pass:
            raise ArrError("qBittorrent add-only proxy is not configured.")
        if category not in ("movies", "tv"):
            raise ArrError(f"Unsupported category: {category}")
        try:
            async with httpx.AsyncClient(timeout=15.0) as c:
                r = await c.post(
                    f"{self.qbit_url}/api/v2/auth/login",
                    data={"username": self.qbit_user, "password": self.qbit_pass},
                )
                if r.status_code not in (200, 204) or r.text.strip() == "Fails.":
                    raise ArrError(f"qBittorrent login failed ({r.status_code}).")
                r2 = await c.post(
                    f"{self.qbit_url}/api/v2/torrents/add",
                    data={"urls": magnet_uri, "category": category},
                )
                if r2.status_code not in (200, 204) or r2.text.strip().lower().startswith("fails"):
                    raise ArrError(f"qBittorrent rejected magnet ({r2.status_code}): {r2.text[:120]}")
        except httpx.HTTPError as e:
            raise ArrError(f"qBittorrent connection error: {e}") from e

    async def add_torrent_bytes(
        self, torrent_bytes: bytes, category: str, filename: str = "release.torrent"
    ) -> None:
        if not self.qbit_url or not self.qbit_user or not self.qbit_pass:
            raise ArrError("qBittorrent add-only proxy is not configured.")
        if category not in ("movies", "tv"):
            raise ArrError(f"Unsupported category: {category}")
        try:
            async with httpx.AsyncClient(timeout=20.0) as c:
                r = await c.post(
                    f"{self.qbit_url}/api/v2/auth/login",
                    data={"username": self.qbit_user, "password": self.qbit_pass},
                )
                if r.status_code not in (200, 204) or r.text.strip() == "Fails.":
                    raise ArrError(f"qBittorrent login failed ({r.status_code}).")
                r2 = await c.post(
                    f"{self.qbit_url}/api/v2/torrents/add",
                    data={"category": category},
                    files={"torrents": (filename, torrent_bytes, "application/x-bittorrent")},
                )
                if r2.status_code not in (200, 204) or r2.text.strip().lower().startswith("fails"):
                    raise ArrError(f"qBittorrent rejected torrent ({r2.status_code}): {r2.text[:120]}")
        except httpx.HTTPError as e:
            raise ArrError(f"qBittorrent connection error: {e}") from e
