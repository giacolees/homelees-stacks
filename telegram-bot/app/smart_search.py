"""Deterministic deep Italian search + optional agy AI ranking via Unix socket.

Isolated module gated by:
  - ENABLE_SMART_SEARCH=1 (enables Prowlarr deep ITA search)
  - ENABLE_AGY_RANKER=1   (enables agy query planning & ranking via Unix socket;
                           falls back silently to heuristics if unavailable)
  - AGY_RANKER_MODE=hybrid|fast|deep (default: hybrid)
"""
import asyncio
import logging
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from media import fmt_size

log = logging.getLogger("homelees-bot.smart")

TIER_BADGES = {
    "confirmed": "🇮🇹",
    "probable": "🟡",
    "original": "🌍",
    "trap": "⚠️",
}

BLOCKED_CAT_RANGES = (
    (3000, 3999),  # Audio
    (4000, 4999),  # PC / Games
    (6000, 6999),  # XXX
    (7000, 7999),  # Books
)

STOP_WORDS = {
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "and", "or",
    "il", "lo", "la", "i", "gli", "le", "di", "da", "del", "della", "dei",
    "un", "uno", "una", "e", "ed", "per", "con", "su", "che",
}

EXPLICIT_ITA_RE = re.compile(
    r"\b(?:ita|italian|italiano|sub[ ._-]*ita|"
    r"ita[ ._-]*(?:eng|jpn|jap|fre|ger|spa)|"
    r"(?:eng|jpn|jap)[ ._-]*ita)\b",
    re.IGNORECASE,
)

ITA_GROUPS_RE = re.compile(
    r"\b(?:dynit|mircrew|stress|cannarflix|tntvillage|tnt[ ._-]*village|"
    r"scambioetico|ilcorsaronero|lullozzo|ph4nt0mx|jeddak|v3sp4ev3r|"
    r"realdmdj|salvotnt|cosmo[ ._-]*crew|herpc|bluworld|yamato[ ._-]*video|"
    r"armor|ddl[ ._-]*ita|nahom)\b",
    re.IGNORECASE,
)

MULTI_RE = re.compile(r"\bmulti\d*\b", re.IGNORECASE)

FRENCH_TRAP_RE = re.compile(
    r"\b(?:ark01|punisher694|vostfr|french|truefrench|vf|vfq|vff|vfi|multi[ ._-]*french)\b",
    re.IGNORECASE,
)

BAD_SOURCE_RE = re.compile(
    r"\b(?:cam|camrip|telesync|hdcam|hdts|ts|workprint|telecine)\b",
    re.IGNORECASE,
)

SERIES_PACK_RE = re.compile(
    r"\b(?:s\d{1,2}(?:[ ._-]*-[ ._-]*s?\d{1,2})?(?!e\d)|"
    r"season[ ._-]*\d+|stagione[ ._-]*\d+|complete|integrale|"
    r"episodi|1-\d{2,3}|01-\d{2,3}|batch|s01e01-\d{2,3})\b",
    re.IGNORECASE,
)

SINGLE_EP_RE = re.compile(
    r"\b(?:s\d{1,2}e\d{1,3}(?!-\d)|\d{1,2}x\d{2,3}(?!-\d)|ep\.?\s*\d{1,3}\b)",
    re.IGNORECASE,
)

SPINOFF_MOVIE_RE = re.compile(
    r"\b(?:movie\s*\d*|film|oav|ova|1\.11|2\.22|3\.33|3\.0\+1\.01?|"
    r"death\s*(?:&|and)\s*rebirth|death\s*\(true\)|end\s+of\s+evangelion|"
    r"rebuild\s+of|theatrical)\b",
    re.IGNORECASE,
)

YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

FALLBACK_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.qu.ax:6969/announce",
)


class SmartSearchError(Exception):
    pass


@dataclass
class ScoredRelease:
    release: dict[str, Any]
    score: float
    tier: str  # "confirmed" | "probable" | "original" | "trap"
    badge: str  # "🇮🇹" | "🟡" | "🌍" | "⚠️"
    reason: str
    is_pack: bool
    resolution: int
    imdb_match: bool = False


def redact_secrets(text: str) -> str:
    return re.sub(r"(apikey=)[^&\s\"']+", r"\1***", str(text), flags=re.IGNORECASE)


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _sig_tokens(text: str) -> list[str]:
    toks = [t for t in normalize(text).split() if len(t) >= 2 and t not in STOP_WORDS]
    if not toks:
        toks = [t for t in normalize(text).split() if t]
    return toks


def _extract_resolution(title: str) -> int:
    t = title.lower()
    if "2160p" in t or "4k" in t or "uhd" in t:
        return 2160
    if "1080p" in t or "1080" in t:
        return 1080
    if "720p" in t:
        return 720
    if "576p" in t:
        return 576
    if "480p" in t:
        return 480
    return 0


def _has_blocked_category(rel: dict[str, Any]) -> bool:
    cats = rel.get("categories") or []
    if not cats:
        return False
    ids = [int(c.get("id", 0)) for c in cats if isinstance(c, dict) and c.get("id")]
    if not ids:
        return False
    for cid in ids:
        if not any(lo <= cid <= hi for lo, hi in BLOCKED_CAT_RANGES):
            return False
    return True


def _category_bonus(rel: dict[str, Any], kind: str) -> float:
    cats = rel.get("categories") or []
    ids = [int(c.get("id", 0)) for c in cats if isinstance(c, dict) and c.get("id")]
    if kind == "film":
        if any(2000 <= cid <= 2999 for cid in ids):
            return 5.0
        if any(5000 <= cid <= 5999 for cid in ids):
            return -8.0
    else:
        if any(5000 <= cid <= 5999 for cid in ids):
            return 5.0
        if any(2000 <= cid <= 2999 for cid in ids) and not any(5000 <= cid <= 5999 for cid in ids):
            return -6.0
    return 0.0


def _title_relevant(rel_title: str, candidates: list[str]) -> bool:
    norm_rel = normalize(rel_title)
    if not norm_rel:
        return False
    rel_set = set(norm_rel.split())
    for cand in candidates:
        toks = _sig_tokens(cand)
        if not toks:
            continue
        matched = sum(1 for t in toks if t in rel_set or t in norm_rel)
        needed = len(toks) if len(toks) <= 2 else math.ceil(len(toks) * 0.65)
        if matched >= needed:
            return True
    return False


def _detect_spinoff_penalty(rel_title: str, kind: str, title: str, extra_titles: list[str]) -> float:
    if kind not in ("tv", "anime"):
        return 0.0
    req_blob = " ".join([title, *extra_titles]).lower()
    for m in SPINOFF_MOVIE_RE.finditer(rel_title):
        token = m.group(0).strip().lower()
        if token and token not in req_blob:
            return -32.0
    return 0.0


def _is_pack_release(rel_title: str, size_bytes: int, kind: str) -> bool:
    if kind not in ("tv", "anime"):
        return False
    has_pack = bool(SERIES_PACK_RE.search(rel_title))
    has_single = bool(SINGLE_EP_RE.search(rel_title))
    return has_pack or (not has_single and size_bytes >= 4_000_000_000)


def _imdb_num(imdb_id: str | int | None) -> int | None:
    if not imdb_id:
        return None
    m = re.search(r"(\d+)", str(imdb_id))
    return int(m.group(1)) if m else None


def score_release(
    rel: dict[str, Any],
    kind: str,
    title: str,
    year: int | str | None = None,
    user_query: str = "",
    extra_titles: list[str] | None = None,
    allow_untagged_italian_title: str = "",
    imdb_id: str | None = None,
    allow_original: bool = False,
) -> ScoredRelease | None:
    """Score a raw Prowlarr result for Italian likelihood, quality, kind match, and health."""
    if (rel.get("protocol") or "torrent").lower() != "torrent":
        return None
    rel_title = (rel.get("title") or "").strip()
    if not rel_title:
        return None
    if _has_blocked_category(rel):
        return None

    want_imdb = _imdb_num(imdb_id)
    rel_imdb = _imdb_num(rel.get("imdbId"))
    imdb_match = bool(want_imdb and rel_imdb and want_imdb == rel_imdb)

    extras = [t for t in ([user_query] + (extra_titles or [])) if t and normalize(t) != normalize(title)]
    title_candidates = [title, *extras]
    if not imdb_match and not _title_relevant(rel_title, title_candidates):
        return None

    has_ita = bool(EXPLICIT_ITA_RE.search(rel_title))
    ita_grp = ITA_GROUPS_RE.search(rel_title)
    has_multi = bool(MULTI_RE.search(rel_title))
    fr_trap = FRENCH_TRAP_RE.search(rel_title)
    matched_ita_title = bool(
        allow_untagged_italian_title
        and normalize(allow_untagged_italian_title) != normalize(title)
        and _title_relevant(rel_title, [allow_untagged_italian_title])
    )

    if not (has_ita or ita_grp or has_multi or matched_ita_title):
        if not (allow_original or imdb_match):
            return None

    score = 0.0
    reasons: list[str] = []

    if has_ita or ita_grp:
        tier = "confirmed"
        badge = "🇮🇹"
        score += 48.0
        if has_ita and ita_grp:
            score += 10.0
            reasons.append(f"ITA · {ita_grp.group(0)}")
        elif has_ita:
            reasons.append("ITA")
        else:
            reasons.append(f"group: {ita_grp.group(0)}")
    elif has_multi and fr_trap:
        tier = "trap"
        badge = "⚠️"
        score -= 30.0
        reasons.append(f"French MULTi? ({fr_trap.group(0)})")
    elif matched_ita_title:
        tier = "probable"
        badge = "🟡"
        score += 32.0
        reasons.append("Italian title")
    elif has_multi:
        tier = "probable"
        badge = "🟡"
        score += 18.0
        reasons.append("MULTi (check audio)")
    else:
        tier = "original"
        badge = "🌍"
        score += 14.0 if imdb_match else 4.0
        reasons.append("Original audio (no ITA)")

    if imdb_match:
        score += 20.0

    res = _extract_resolution(rel_title)
    if res == 1080:
        score += 15.0
    elif res == 2160:
        score += 10.0
    elif res == 720:
        score += 5.0

    tl = rel_title.lower()
    if BAD_SOURCE_RE.search(rel_title):
        score -= 50.0
        reasons.append("CAM/TS")
    elif "remux" in tl or "bluray" in tl or "bdrip" in tl or "bdmux" in tl or "brrip" in tl:
        score += 8.0
    elif "web-dl" in tl or "webdl" in tl or "webrip" in tl or "web" in tl:
        score += 5.0

    score += _category_bonus(rel, kind)

    size_bytes = int(rel.get("size") or 0)
    has_pack_tag = bool(SERIES_PACK_RE.search(rel_title))
    has_single_ep = bool(SINGLE_EP_RE.search(rel_title))
    spinoff_pen = _detect_spinoff_penalty(rel_title, kind, title, extras)
    is_pack = False

    if kind in ("tv", "anime"):
        score += spinoff_pen
        if spinoff_pen < 0:
            reasons.append("movie/OVA?")
        elif has_pack_tag or (not has_single_ep and size_bytes >= 4_000_000_000):
            is_pack = True
            score += 14.0
            reasons.append("pack")
        elif has_single_ep:
            score -= 6.0
    else:
        if has_pack_tag or has_single_ep:
            score -= 30.0
            reasons.append("TV pack?")
        try:
            want_year = int(year) if year else None
        except (TypeError, ValueError):
            want_year = None
        if want_year:
            found_years = [int(y) for y in YEAR_RE.findall(rel_title)]
            if found_years:
                if any(abs(y - want_year) <= 1 for y in found_years):
                    score += 8.0
                else:
                    score -= 15.0

    seeders = int(rel.get("seeders") or 0)
    if seeders <= 0:
        score -= 40.0
        reasons.append("0 seeds")
    else:
        score += min(math.log10(seeders + 1) * 14.0, 28.0)

    return ScoredRelease(
        release=rel,
        score=round(score, 2),
        tier=tier,
        badge=badge,
        reason=" · ".join(reasons[:2]),
        is_pack=is_pack,
        resolution=res,
        imdb_match=imdb_match,
    )


def _size_bucket(sz: int) -> int:
    return round(sz / 100_000_000) if sz >= 1_000_000_000 else round(sz / 10_000_000)


def deduplicate_releases(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate by lowercase infoHash, then collapse cross-indexer mirrors with matching size+resolution."""
    by_hash: dict[str, dict[str, Any]] = {}
    no_hash: list[dict[str, Any]] = []
    for rel in releases:
        ih = (rel.get("infoHash") or "").strip().lower()
        if ih:
            key = f"ih:{ih}"
            prev = by_hash.get(key)
            if prev is None or int(rel.get("seeders") or 0) > int(prev.get("seeders") or 0):
                by_hash[key] = rel
        else:
            no_hash.append(rel)

    merged: list[dict[str, Any]] = list(by_hash.values())
    seen_size_res: dict[tuple[int, int], int] = {}
    for idx, rel in enumerate(merged):
        sz = int(rel.get("size") or 0)
        if sz >= 100_000_000:
            sr_key = (_size_bucket(sz), _extract_resolution(rel.get("title", "")))
            seen_size_res.setdefault(sr_key, idx)

    for rel in no_hash:
        sz = int(rel.get("size") or 0)
        res = _extract_resolution(rel.get("title", ""))
        if sz >= 100_000_000:
            sr_key = (_size_bucket(sz), res)
            existing_idx = seen_size_res.get(sr_key)
            if existing_idx is not None:
                prev = merged[existing_idx]
                if int(rel.get("seeders") or 0) > int(prev.get("seeders") or 0):
                    merged[existing_idx] = rel
                continue
            seen_size_res[sr_key] = len(merged)
        merged.append(rel)

    return merged


def build_wave1_queries(kind: str, title: str, user_query: str = "") -> list[str]:
    clean_title = title.strip()
    clean_uq = user_query.strip()
    queries: list[str] = [f"{clean_title} ITA"]
    if clean_uq and normalize(clean_uq) != normalize(clean_title) and len(normalize(clean_uq)) >= 3:
        queries.append(f"{clean_uq} ITA")
    else:
        queries.append(clean_title)
    return queries


def build_wave2_queries(kind: str, title: str, user_query: str = "", seen: set[str] | None = None) -> list[str]:
    clean_title = title.strip()
    seen_norm = {normalize(q) for q in (seen or set())}
    if kind == "anime":
        candidates = [f"{clean_title} stress", f"{clean_title} Dynit", f"{clean_title} MULTi"]
    else:
        candidates = [f"{clean_title} MIRCrew", f"{clean_title} MULTi"]
    if user_query and normalize(user_query) != normalize(clean_title):
        candidates.append(user_query.strip())
    out = []
    for c in candidates:
        if normalize(c) not in seen_norm:
            seen_norm.add(normalize(c))
            out.append(c)
    return out[:2]


def format_smart_summary(sr: ScoredRelease) -> str:
    rel = sr.release
    res_s = f"{sr.resolution}p" if sr.resolution else "SD/?"
    seeds = int(rel.get("seeders") or 0)
    size_s = fmt_size(rel.get("size") or 0)
    idx = rel.get("indexer") or "?"
    return f"{sr.badge} {sr.reason} · {res_s} · {seeds}s · {size_s} · {idx}"


def smart_button_label(num: int, sr: ScoredRelease) -> str:
    rel = sr.release
    res_s = f"{sr.resolution}p" if sr.resolution else "?"
    seeds = int(rel.get("seeders") or 0)
    size_s = fmt_size(rel.get("size") or 0)
    idx = (rel.get("indexer") or "?")[:10]
    tag = "pack " if sr.is_pack else ""
    label = f"{num}. {sr.badge} {tag}{res_s} · {seeds}s · {size_s} · {idx}"
    return label[:60]


class AgyRankerClient:
    """Client for host homelees-agy-ranker over mounted Unix domain socket."""

    def __init__(self) -> None:
        self.sock_path = os.environ.get("AGY_RANKER_SOCK", "/run/agy-ranker/sock").strip()
        self.flag_enabled = os.environ.get("ENABLE_AGY_RANKER", "0").strip().lower() in ("1", "true", "yes", "on")
        self.mode = os.environ.get("AGY_RANKER_MODE", "hybrid").strip().lower()

    @property
    def enabled(self) -> bool:
        return bool(self.flag_enabled and self.sock_path and os.path.exists(self.sock_path))

    @property
    def deep_verify_enabled(self) -> bool:
        return self.enabled and self.mode in ("hybrid", "deep")

    async def _post(self, path: str, payload: dict[str, Any], timeout: float = 35.0) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        try:
            transport = httpx.AsyncHTTPTransport(uds=self.sock_path)
            async with httpx.AsyncClient(transport=transport, base_url="http://agy-ranker", timeout=timeout) as c:
                r = await c.post(path, json=payload)
                if r.status_code != 200:
                    log.warning("agy-ranker %s returned %s: %s", path, r.status_code, r.text[:160])
                    return None
                data = r.json()
                return data if isinstance(data, dict) else None
        except Exception as e:
            log.warning("agy-ranker %s failed (falling back): %s", path, e)
            return None

    async def plan_queries(
        self,
        kind: str,
        title: str,
        year: Any,
        user_query: str,
        original_title: str = "",
        original_language: str = "",
        studio: str = "",
    ) -> dict[str, Any] | None:
        return await self._post(
            "/plan-queries",
            {
                "kind": kind,
                "title": title,
                "year": year,
                "user_query": user_query,
                "original_title": original_title,
                "original_language": original_language,
                "studio": studio,
            },
            timeout=45.0,
        )

    async def rank(
        self,
        kind: str,
        title: str,
        year: Any,
        italian_title: str,
        candidates: list[ScoredRelease],
        original_title: str = "",
        original_language: str = "",
        scope_label: str = "",
    ) -> list[dict[str, Any]] | None:
        payload_cands = [
            {
                "idx": i,
                "title": (sr.release.get("title") or "")[:150],
                "size": fmt_size(sr.release.get("size") or 0),
                "seeders": int(sr.release.get("seeders") or 0),
                "indexer": sr.release.get("indexer") or "?",
                "imdb_match": sr.imdb_match,
            }
            for i, sr in enumerate(candidates[:25])
        ]
        res = await self._post(
            "/rank",
            {
                "kind": kind,
                "title": title,
                "year": year,
                "italian_title": italian_title,
                "original_title": original_title,
                "original_language": original_language,
                "scope_label": scope_label,
                "candidates": payload_cands,
            },
            timeout=35.0,
        )
        if not res or not res.get("picks"):
            return None
        return res["picks"]

    async def verify(
        self,
        kind: str,
        title: str,
        year: Any,
        candidates: list[ScoredRelease],
    ) -> list[dict[str, Any]] | None:
        payload_cands = [
            {
                "idx": i,
                "title": (sr.release.get("title") or "")[:150],
                "size": fmt_size(sr.release.get("size") or 0),
                "seeders": int(sr.release.get("seeders") or 0),
                "indexer": sr.release.get("indexer") or "?",
            }
            for i, sr in enumerate(candidates[:6])
        ]
        res = await self._post(
            "/verify",
            {"kind": kind, "title": title, "year": year, "candidates": payload_cands},
            timeout=60.0,
        )
        if not res or not res.get("picks"):
            return None
        return res["picks"]


class SmartSearchClient:
    def __init__(self) -> None:
        self.prowlarr_url = os.environ.get("PROWLARR_URL", "http://prowlarr-ro-proxy:9696").rstrip("/")
        self.prowlarr_key = os.environ.get("PROWLARR_API_KEY", "").strip()
        self.flag_enabled = os.environ.get("ENABLE_SMART_SEARCH", "0").strip().lower() in ("1", "true", "yes", "on")
        # Optional comma-separated indexer IDs to split fast vs slow indexers so 1 hung indexer never drops fast results
        self.fast_indexers = [x.strip() for x in os.environ.get("PROWLARR_FAST_INDEXERS", "1,8,10,13").split(",") if x.strip().isdigit()]
        self.slow_indexers = [x.strip() for x in os.environ.get("PROWLARR_SLOW_INDEXERS", "9").split(",") if x.strip().isdigit()]
        self.agy = AgyRankerClient()

    @property
    def enabled(self) -> bool:
        return bool(self.flag_enabled and self.prowlarr_url and self.prowlarr_key)

    @property
    def deep_verify_enabled(self) -> bool:
        return self.enabled and self.agy.deep_verify_enabled

    async def _query_prowlarr_raw(
        self,
        client: httpx.AsyncClient,
        query: str,
        indexer_ids: list[str] | None = None,
        limit: int = 100,
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        params: list[tuple[str, Any]] = [("query", query), ("type", "search"), ("limit", limit)]
        for iid in (indexer_ids or []):
            params.append(("indexerIds", iid))
        try:
            r = await client.get(
                f"{self.prowlarr_url}/api/v1/search",
                headers={"X-Api-Key": self.prowlarr_key},
                params=params,
                timeout=timeout,
            )
            if r.status_code >= 400:
                raise SmartSearchError(f"Prowlarr search failed ({r.status_code}): {redact_secrets(r.text[:160])}")
            data = r.json()
            return data if isinstance(data, list) else []
        except httpx.HTTPError as e:
            raise SmartSearchError(f"Prowlarr connection error: {redact_secrets(str(e))}") from e

    async def _query_prowlarr(self, client: httpx.AsyncClient, query: str, limit: int = 100) -> list[dict[str, Any]]:
        """Query fast and slow indexer groups independently so a hung indexer never drops fast hits."""
        if not self.fast_indexers:
            return await self._query_prowlarr_raw(client, query, None, limit=limit, timeout=16.0)
        tasks = [self._query_prowlarr_raw(client, query, self.fast_indexers, limit=limit, timeout=10.0)]
        if self.slow_indexers:
            tasks.append(self._query_prowlarr_raw(client, query, self.slow_indexers, limit=limit, timeout=11.0))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        merged: list[dict[str, Any]] = []
        errs: list[Exception] = []
        for item in results:
            if isinstance(item, Exception):
                errs.append(item)
            else:
                merged.extend(item)
        if not merged and len(errs) == len(tasks):
            raise errs[0]
        return merged

    async def search(
        self,
        kind: str,
        title: str,
        year: int | str | None = None,
        user_query: str = "",
        limit: int = 5,
        on_status: Callable[[str], Awaitable[None]] | None = None,
        original_title: str = "",
        original_language: str = "",
        imdb_id: str = "",
        studio: str = "",
        scope_label: str = "",
    ) -> tuple[list[ScoredRelease], dict[str, Any]]:
        if not self.enabled:
            raise SmartSearchError("Smart ITA search is not enabled.")

        clean_scope = (scope_label or "").strip()
        if clean_scope and re.fullmatch(r"S\d{2}(?:E\d{2})?", clean_scope, re.IGNORECASE):
            wave1 = [f"{title.strip()} {clean_scope} ITA", f"{title.strip()} {clean_scope}"]
        else:
            wave1 = build_wave1_queries(kind, title, user_query)
        clean_imdb = (imdb_id or "").strip()
        if clean_imdb and re.fullmatch(r"tt\d+", clean_imdb, re.IGNORECASE):
            wave1.append(clean_imdb)
        seen_norm = {normalize(q) for q in wave1}
        raw: list[dict[str, Any]] = []
        errors: list[str] = []
        italian_title = ""
        alt_titles: list[str] = []

        async with httpx.AsyncClient(timeout=30.0) as client:
            # Wave 1 + agy query planning run in parallel (0s added wait for query planning)
            prowlarr_tasks = [self._query_prowlarr(client, q) for q in wave1]
            plan_task = (
                self.agy.plan_queries(
                    kind,
                    title,
                    year,
                    user_query,
                    original_title=original_title,
                    original_language=original_language,
                    studio=studio,
                )
                if self.agy.enabled
                else asyncio.sleep(0, result=None)
            )
            gathered = await asyncio.gather(*prowlarr_tasks, plan_task, return_exceptions=True)
            res1 = gathered[:-1]
            plan = gathered[-1] if not isinstance(gathered[-1], Exception) else None

            for item in res1:
                if isinstance(item, Exception):
                    errors.append(redact_secrets(str(item)))
                else:
                    raw.extend(item)

            # Extract Italian/alternate queries & ITA/ENG dub availability from agy
            ai_extra_queries: list[str] = []
            release_info: dict[str, str] = {}
            if isinstance(plan, dict):
                italian_title = (plan.get("italian_title") or "").strip()
                alt_titles = [t for t in (plan.get("alt_titles") or []) if isinstance(t, str) and t.strip()]
                release_info = {
                    "ita_dub": (plan.get("ita_dub") or "unknown").strip(),
                    "eng_dub": (plan.get("eng_dub") or "unknown").strip(),
                    "release_note": (plan.get("release_note") or "").strip(),
                }
                for q in (plan.get("queries") or []):
                    nq = normalize(q)
                    if nq and nq not in seen_norm:
                        seen_norm.add(nq)
                        ai_extra_queries.append(q.strip())
                ai_extra_queries = ai_extra_queries[:2]

            ita_dub_absent = release_info.get("ita_dub") in ("no", "sub_only", "unreleased")
            extra_titles = ([italian_title] if italian_title else []) + ([original_title] if original_title else []) + alt_titles

            def _score_all(allow_orig: bool) -> tuple[list[dict[str, Any]], list[ScoredRelease]]:
                dd = deduplicate_releases(raw)
                sc = [
                    s for s in (
                        score_release(
                            r,
                            kind,
                            title,
                            year=year,
                            user_query=user_query,
                            extra_titles=extra_titles,
                            allow_untagged_italian_title=italian_title,
                            imdb_id=clean_imdb,
                            allow_original=allow_orig,
                        )
                        for r in dd
                    )
                    if s is not None
                ]
                return dd, sc

            deduped, scored = _score_all(allow_orig=False)
            good_confirmed = [
                s for s in scored
                if s.tier == "confirmed"
                and int(s.release.get("seeders") or 0) > 0
                and s.score >= 50.0
            ]

            # Collapse AI alternate-title queries + Wave 2 into AT MOST ONE follow-up wave (keeps latency low)
            followup_queries: list[str] = list(ai_extra_queries)
            if len(good_confirmed) < 3 and not ita_dub_absent:
                for q in build_wave2_queries(kind, title, user_query, seen=seen_norm):
                    if normalize(q) not in seen_norm:
                        seen_norm.add(normalize(q))
                        followup_queries.append(q)
            followup_queries = followup_queries[:3]

            expanded = False
            if followup_queries and not (ita_dub_absent and any(s.imdb_match for s in _score_all(allow_orig=True)[1])):
                expanded = True
                if on_status is not None:
                    hint = f" ({italian_title})" if italian_title and normalize(italian_title) != normalize(title) else ""
                    await on_status(f"🔎 Searching alternate titles / groups{hint}...")
                res2 = await asyncio.gather(
                    *(self._query_prowlarr(client, q) for q in followup_queries),
                    return_exceptions=True,
                )
                for item in res2:
                    if isinstance(item, Exception):
                        errors.append(redact_secrets(str(item)))
                    else:
                        raw.extend(item)
                deduped, scored = _score_all(allow_orig=False)

            # If no confirmed Italian releases exist (or AI confirmed no ITA dub), build original-audio fallback pool
            if ita_dub_absent and not any(s.tier == "confirmed" for s in scored):
                deduped, orig_scored = _score_all(allow_orig=True)
                orig_seeded = [s for s in orig_scored if int(s.release.get("seeders") or 0) > 0]
                orig_pool = orig_seeded if orig_seeded else orig_scored
                orig_pool.sort(key=lambda s: (s.score, int(s.release.get("seeders") or 0)), reverse=True)
                orig_non_traps = [s for s in orig_pool if s.tier != "trap"]
                if len(orig_non_traps) >= 2:
                    orig_pool = orig_non_traps
                return [], {
                    "raw_count": len(raw),
                    "unique_count": len(deduped),
                    "matched_count": 0,
                    "expanded": expanded,
                    "ai_used": True,
                    "italian_title": italian_title,
                    "release_info": release_info,
                    "ita_absent": True,
                    "original_pool": orig_pool[:limit],
                }

            if not any(s.tier == "confirmed" for s in scored):
                deduped, scored = _score_all(allow_orig=True)

        if not raw and errors:
            raise SmartSearchError(errors[0])

        seeded = [s for s in scored if int(s.release.get("seeders") or 0) > 0]
        pool = seeded if seeded else scored
        pool.sort(key=lambda s: (s.score, int(s.release.get("seeders") or 0)), reverse=True)

        # AI Re-ranking over top ~25 real candidates (graceful fallback to heuristics)
        ai_used = False
        if self.agy.enabled and pool:
            if on_status is not None:
                await on_status(f"🤖 Ranking {min(len(pool), 25)} candidates with AI...")
            picks = await self.agy.rank(
                kind,
                title,
                year,
                italian_title or title,
                pool[:25],
                original_title=original_title,
                original_language=original_language,
                scope_label=clean_scope,
            )
            if picks:
                ranked: list[ScoredRelease] = []
                for p in picks:
                    idx = p["idx"]
                    if 0 <= idx < min(len(pool), 25):
                        base_sr = pool[idx]
                        tier = p["tier"]
                        ranked.append(ScoredRelease(
                            release=base_sr.release,
                            score=base_sr.score,
                            tier=tier,
                            badge=TIER_BADGES.get(tier, "🟡"),
                            reason=p["reason"],
                            is_pack=base_sr.is_pack,
                            resolution=base_sr.resolution,
                            imdb_match=base_sr.imdb_match,
                        ))
                if ranked:
                    ai_used = True
                    non_traps = [s for s in ranked if s.tier != "trap"]
                    final_list = (non_traps if len(non_traps) >= 2 else ranked)[:limit]
                    return final_list, {
                        "raw_count": len(raw),
                        "unique_count": len(deduped),
                        "matched_count": len(scored),
                        "expanded": expanded,
                        "ai_used": True,
                        "italian_title": italian_title,
                        "release_info": release_info,
                    }

        non_traps = [s for s in pool if s.tier != "trap"]
        if len(non_traps) >= 2:
            pool = non_traps

        return pool[:limit], {
            "raw_count": len(raw),
            "unique_count": len(deduped),
            "matched_count": len(scored),
            "expanded": expanded,
            "ai_used": ai_used,
            "italian_title": italian_title,
            "release_info": release_info,
        }

    async def verify_candidates(
        self,
        kind: str,
        title: str,
        year: int | str | None,
        candidates: list[ScoredRelease],
    ) -> list[ScoredRelease] | None:
        if not self.deep_verify_enabled or not candidates:
            return None
        picks = await self.agy.verify(kind, title, year, candidates)
        if not picks:
            return None
        updated: list[ScoredRelease] = []
        seen: set[int] = set()
        for p in picks:
            idx = p["idx"]
            if 0 <= idx < len(candidates) and idx not in seen:
                seen.add(idx)
                base_sr = candidates[idx]
                tier = p["tier"]
                updated.append(ScoredRelease(
                    release=base_sr.release,
                    score=base_sr.score,
                    tier=tier,
                    badge=TIER_BADGES.get(tier, "🟡"),
                    reason=p["reason"],
                    is_pack=base_sr.is_pack,
                    resolution=base_sr.resolution,
                ))
        return updated or None

    def _rewrite_proxy_url(self, url: str) -> str:
        target = urlsplit(self.prowlarr_url)
        src = urlsplit(url)
        return urlunsplit((target.scheme, target.netloc, src.path, src.query, ""))

    def _magnet_from_infohash(self, info_hash: str, title: str) -> str:
        tr = "".join(f"&tr={quote(t, safe='')}" for t in FALLBACK_TRACKERS)
        return f"magnet:?xt=urn:btih:{info_hash.strip()}&dn={quote(title or 'download', safe='')}{tr}"

    async def resolve_download(self, rel: dict[str, Any]) -> tuple[str, str | bytes]:
        """Resolve a Prowlarr result into ('magnet', uri) or ('torrent', bytes)."""
        raw_url = (rel.get("magnetUrl") or rel.get("downloadUrl") or "").strip()
        if raw_url.lower().startswith("magnet:"):
            return "magnet", raw_url

        info_hash = (rel.get("infoHash") or "").strip()
        title = (rel.get("title") or "release").strip()

        if raw_url:
            proxy_url = self._rewrite_proxy_url(raw_url)
            try:
                async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client:
                    r = await client.get(proxy_url, headers={"X-Api-Key": self.prowlarr_key})
                if r.status_code in (301, 302, 303, 307, 308):
                    loc = (r.headers.get("location") or "").strip()
                    if loc.lower().startswith("magnet:"):
                        return "magnet", loc
                elif r.status_code == 200 and r.content:
                    if r.content[:1] == b"d":
                        return "torrent", r.content
            except httpx.HTTPError as e:
                if not info_hash:
                    raise SmartSearchError(f"Download resolve error: {redact_secrets(str(e))}") from e

        if info_hash:
            return "magnet", self._magnet_from_infohash(info_hash, title)

        raise SmartSearchError("Could not resolve a magnet link or .torrent file for this release.")
