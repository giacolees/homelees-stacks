"""Deterministic deep Italian search via read-only Prowlarr proxy.

Isolated module gated by ENABLE_SMART_SEARCH=1 in telegram-bot/.env.
Communicates only with PROWLARR_URL (GET /api/v1/search and GET /*/download)
and never logs or exposes API keys in errors.
"""
import asyncio
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from media import fmt_size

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
    r"armor|ddl[ ._-]*ita)\b",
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
    tier: str  # "confirmed" | "probable" | "trap"
    badge: str  # "🇮🇹" | "🟡" | "⚠️"
    reason: str
    is_pack: bool
    resolution: int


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
    # Allow if ANY category is non-blocked (e.g. 2000, 5000, 5070, 8000 Other)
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
        # Short 1-2 word titles require all tokens; longer titles require >= 65%
        needed = len(toks) if len(toks) <= 2 else math.ceil(len(toks) * 0.65)
        if matched >= needed:
            return True
    return False


def _detect_spinoff_penalty(rel_title: str, kind: str, title: str, user_query: str) -> float:
    if kind not in ("tv", "anime"):
        return 0.0
    req_blob = f"{title} {user_query}".lower()
    # Check each spinoff match: penalize only if the user didn't ask for that spinoff
    for m in SPINOFF_MOVIE_RE.finditer(rel_title):
        token = m.group(0).strip().lower()
        if token and token not in req_blob:
            return -32.0
    return 0.0


def score_release(
    rel: dict[str, Any],
    kind: str,
    title: str,
    year: int | str | None = None,
    user_query: str = "",
) -> ScoredRelease | None:
    """Score a raw Prowlarr result for Italian likelihood, quality, kind match, and health."""
    if (rel.get("protocol") or "torrent").lower() != "torrent":
        return None
    rel_title = (rel.get("title") or "").strip()
    if not rel_title:
        return None
    if _has_blocked_category(rel):
        return None

    title_candidates = [title]
    if user_query and normalize(user_query) != normalize(title):
        title_candidates.append(user_query)
    if not _title_relevant(rel_title, title_candidates):
        return None

    has_ita = bool(EXPLICIT_ITA_RE.search(rel_title))
    ita_grp = ITA_GROUPS_RE.search(rel_title)
    has_multi = bool(MULTI_RE.search(rel_title))
    fr_trap = FRENCH_TRAP_RE.search(rel_title)

    # Smart ITA only surfaces releases with at least an Italian or MULTi signal
    if not (has_ita or ita_grp or has_multi):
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
    else:
        tier = "probable"
        badge = "🟡"
        score += 18.0
        reasons.append("MULTi (check audio)")

    # Resolution & source quality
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

    # Category soft hint
    score += _category_bonus(rel, kind)

    # Media-kind sanity (series pack vs movie/spinoff)
    size_bytes = int(rel.get("size") or 0)
    has_pack_tag = bool(SERIES_PACK_RE.search(rel_title))
    has_single_ep = bool(SINGLE_EP_RE.search(rel_title))
    spinoff_pen = _detect_spinoff_penalty(rel_title, kind, title, user_query)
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
        # Film: penalize TV season packs; reward matching year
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

    # Seeder health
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
    )


def _size_bucket(sz: int) -> int:
    # Public indexers like LimeTorrents round multi-GB sizes to ~0.1 GB
    return round(sz / 100_000_000) if sz >= 1_000_000_000 else round(sz / 10_000_000)


def deduplicate_releases(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate by lowercase infoHash, then collapse cross-indexer mirrors with matching size+resolution."""
    # Pass 1: exact infoHash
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

    # Pass 2: collapse mirrors where one indexer (e.g. LimeTorrents) omits infoHash & trims title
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


class SmartSearchClient:
    def __init__(self) -> None:
        self.prowlarr_url = os.environ.get("PROWLARR_URL", "http://prowlarr-ro-proxy:9696").rstrip("/")
        self.prowlarr_key = os.environ.get("PROWLARR_API_KEY", "").strip()
        self.flag_enabled = os.environ.get("ENABLE_SMART_SEARCH", "0").strip().lower() in ("1", "true", "yes", "on")

    @property
    def enabled(self) -> bool:
        return bool(self.flag_enabled and self.prowlarr_url and self.prowlarr_key)

    async def _query_prowlarr(self, client: httpx.AsyncClient, query: str, limit: int = 100) -> list[dict[str, Any]]:
        try:
            r = await client.get(
                f"{self.prowlarr_url}/api/v1/search",
                headers={"X-Api-Key": self.prowlarr_key},
                params={"query": query, "type": "search", "limit": limit},
            )
            if r.status_code >= 400:
                raise SmartSearchError(f"Prowlarr search failed ({r.status_code}): {redact_secrets(r.text[:160])}")
            data = r.json()
            return data if isinstance(data, list) else []
        except httpx.HTTPError as e:
            raise SmartSearchError(f"Prowlarr connection error: {redact_secrets(str(e))}") from e

    async def search(
        self,
        kind: str,
        title: str,
        year: int | str | None = None,
        user_query: str = "",
        limit: int = 5,
        on_expand: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[list[ScoredRelease], dict[str, Any]]:
        if not self.enabled:
            raise SmartSearchError("Smart ITA search is not enabled.")

        wave1 = build_wave1_queries(kind, title, user_query)
        raw: list[dict[str, Any]] = []
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=30.0) as client:
            res1 = await asyncio.gather(
                *(self._query_prowlarr(client, q) for q in wave1),
                return_exceptions=True,
            )
            for item in res1:
                if isinstance(item, Exception):
                    errors.append(redact_secrets(str(item)))
                else:
                    raw.extend(item)

            deduped = deduplicate_releases(raw)
            scored = [
                s for s in (score_release(r, kind, title, year=year, user_query=user_query) for r in deduped)
                if s is not None
            ]
            # Count solid seeded confirmed ITA hits (not penalized spinoffs)
            good_confirmed = [
                s for s in scored
                if s.tier == "confirmed"
                and int(s.release.get("seeders") or 0) > 0
                and s.score >= 50.0
            ]

            expanded = False
            if len(good_confirmed) < 3:
                wave2 = build_wave2_queries(kind, title, user_query, seen=set(wave1))
                if wave2:
                    expanded = True
                    if on_expand is not None:
                        try:
                            await on_expand()
                        except Exception:
                            pass
                    res2 = await asyncio.gather(
                        *(self._query_prowlarr(client, q) for q in wave2),
                        return_exceptions=True,
                    )
                    for item in res2:
                        if isinstance(item, Exception):
                            errors.append(redact_secrets(str(item)))
                        else:
                            raw.extend(item)
                    deduped = deduplicate_releases(raw)
                    scored = [
                        s for s in (score_release(r, kind, title, year=year, user_query=user_query) for r in deduped)
                        if s is not None
                    ]

        if not raw and errors:
            raise SmartSearchError(errors[0])

        # Drop 0-seeder hits if we have seeded options; sort by score then seeders
        seeded = [s for s in scored if int(s.release.get("seeders") or 0) > 0]
        pool = seeded if seeded else scored
        pool.sort(key=lambda s: (s.score, int(s.release.get("seeders") or 0)), reverse=True)

        # Avoid showing French traps if we already have >= 3 real confirmed/probable hits
        non_traps = [s for s in pool if s.tier != "trap"]
        if len(non_traps) >= 3:
            pool = non_traps

        return pool[:limit], {
            "raw_count": len(raw),
            "unique_count": len(deduped),
            "matched_count": len(scored),
            "expanded": expanded,
        }

    def _rewrite_proxy_url(self, url: str) -> str:
        """Rewrite Prowlarr download URL host to PROWLARR_URL so it traverses prowlarr-ro-proxy."""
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
                    # Bencoded .torrent files start with 'd'
                    if r.content[:1] == b"d":
                        return "torrent", r.content
            except httpx.HTTPError as e:
                if not info_hash:
                    raise SmartSearchError(f"Download resolve error: {redact_secrets(str(e))}") from e

        if info_hash:
            return "magnet", self._magnet_from_infohash(info_hash, title)

        raise SmartSearchError("Could not resolve a magnet link or .torrent file for this release.")
