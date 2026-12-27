"""Spotify links for Ametone: details from Spotify, audio matched from the user's other sources.

An Ametone source plugin (plugin API 1; the interface is in Ametone's `backend/ametone/sources.py`). Spotify's public
track page carries the title, artists, album, year, length and cover in its meta tags, so nothing needs a Spotify
account or API key. The audio is fetched through another installed source that can search: its song search first when
it has one, then its plain search; the match is by one of the track's artists, of the right length, closest first.

Item ids are "sp-<Spotify track id>", so they never collide with another source's.
"""
import functools
import html
import json
import os
import re
import urllib.error
import urllib.request
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

__version__ = "1.4.0"

_TRACK = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?track/([A-Za-z0-9]{22})/?$")
_LIST = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(?:user/[^/]+/)?(album|playlist)/([A-Za-z0-9]{22})/?$")
_TRACK_URI = re.compile(r"^spotify:track:([A-Za-z0-9]{22})$")
_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_EMBED_MAX = 100  # the most tracks Spotify's embedded player names
_META = re.compile(r'<meta\s+(?:property|name)="([^"]+)"\s+content="([^"]*)"\s*/?>')
_TOLERANCE = 8  # seconds a match may differ from the Spotify length before it is ruled out
_UA = "Mozilla/5.0 (compatible; ametone-spotdl/1.0)"  # a browser UA gets the script-only page without meta tags


class NoMatch(RuntimeError):
    """No source has the track's audio. Ametone does not try it again by itself (`not_found`)."""
    not_found = True


class Missing(ValueError):
    """An album or playlist that is private, deleted or never was. Ametone words it by `missing`."""
    missing = True


class Tracks(list):
    """A list's tracks; `total`: how many it has when these are only the first of them."""
    total: Optional[int] = None


def _get(path: str) -> str:
    req = urllib.request.Request(f"https://open.spotify.com/{path}", headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", "replace")


def _total(kind: str, ref: str) -> Optional[int]:
    """How many tracks a list has, from its page; None when the page does not say."""
    meta = {k: html.unescape(v) for k, v in _META.findall(_get(f"{kind}/{ref}"))}
    n = meta.get("music:song_count") or next(iter(re.findall(r"(\d+) songs", meta.get("og:description", ""))), "")
    return int(n) if str(n).isdigit() else None


def _list(kind: str, ref: str) -> list:
    """The tracks of an album or a playlist, from Spotify's embedded player (its page names none)."""
    try:
        found = _NEXT.search(_get(f"embed/{kind}/{ref}"))
        entity = json.loads(found.group(1))["props"]["pageProps"].get("state", {}).get("data", {}).get("entity") if found else None
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            raise Missing("This list is private or does not exist.") from e
        raise
    if not found:
        raise RuntimeError("Spotify did not describe this list.")
    if not entity:
        raise Missing("This list is private or does not exist.")
    tracks = entity.get("trackList") or []
    # One cover for an album's rows; a playlist's picture is none of its tracks'.
    pics = (entity.get("visualIdentity") or {}).get("image") or [] if kind == "album" else []
    cover = next((p["url"] for p in sorted(pics, key=lambda p: abs((p.get("maxWidth") or 0) - 300)) if p.get("url")), None)
    out = Tracks()
    for t in tracks:
        m = _TRACK_URI.match(t.get("uri") or "")
        if not m:
            continue  # an episode, or a file of the list's owner
        out.append({"id": "sp-" + m.group(1), "url": f"https://open.spotify.com/track/{m.group(1)}", "title": t.get("title"),
                    "author": (t.get("subtitle") or "").replace("\u00a0", " "), "duration": round((t.get("duration") or 0) / 1000) or None,
                    "thumbnail": cover})
    if len(tracks) >= _EMBED_MAX:
        try:
            total = _total(kind, ref)
        except Exception:
            total = None
        if total and total > len(tracks):
            out.total = total
    return out


def _embed_artists(track_id: str) -> list:
    """Each artist's own name, from the embedded player (the page joins them with commas, which names may hold)."""
    try:
        found = _NEXT.search(_get(f"embed/track/{track_id}"))
        entity = json.loads(found.group(1))["props"]["pageProps"]["state"]["data"]["entity"] if found else {}
    except Exception:
        return []
    return [a["name"].strip() for a in entity.get("artists") or [] if isinstance(a, dict) and (a.get("name") or "").strip()]


@functools.lru_cache(maxsize=64)
def _page(track_id: str) -> dict:
    meta = {k: html.unescape(v) for k, v in _META.findall(_get(f"track/{track_id}"))}
    if not meta.get("og:title"):
        raise RuntimeError("Spotify did not describe this track.")
    # og:description: "Artist, Artist · Album · Song · 1987"
    parts = [p.strip() for p in meta.get("og:description", "").split("·")]
    artists = _embed_artists(track_id) or [a.strip() for a in (parts[0] if parts else "").split(",") if a.strip()]
    year = next((p for p in reversed(parts) if re.fullmatch(r"\d{4}", p)), "")
    album = parts[1] if len(parts) >= 4 else ""
    track = meta.get("music:album:track") or ""
    return {"title": meta["og:title"], "artists": artists, "album": album, "year": year,
            "track": int(track) if track.isdigit() else None,
            "duration": int(meta.get("music:duration") or 0) or None, "thumbnail": meta.get("og:image")}


def _others():
    """Other enabled sources that can search, in Ametone's order."""
    from ametone import sources  # the running Ametone
    return [s for s in sources.all_sources() if getattr(s, "id", "") != Source.id and hasattr(s, "search")]


def _words(s: str) -> set:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def _artist_ok(want: dict, r: dict) -> bool:
    """One of the track's artists is named by the result (its artists, else its title and channel)."""
    named = " ".join(r.get("artists") or []) or f"{r.get('title', '')} {r.get('author', '')}"
    have = _words(named)
    return any(_words(a) and _words(a) <= have for a in want.get("artists") or []) or not want.get("artists")


def best_match(want: dict, results: list, need_artist: bool = False) -> Optional[dict]:
    """The result closest in length to the Spotify track, preferring the track's artist and titles that contain the
    track's words; `need_artist`: only results by one of its artists."""
    title_words = _words(want["title"])
    scored = []
    for r in results:
        d = r.get("duration")
        if want.get("duration") and d and abs(d - want["duration"]) > _TOLERANCE:
            continue
        artist = 0 if _artist_ok(want, r) else 1
        if need_artist and artist:
            continue
        have = _words(f"{r.get('title', '')} {r.get('author', '')}")
        miss = len(title_words - have)
        gap = abs((d or 0) - (want.get("duration") or 0)) if d and want.get("duration") else _TOLERANCE
        live = 1 if ("live" in have and "live" not in title_words) else 0
        scored.append((artist, miss, live, gap, r))
    scored.sort(key=lambda x: x[:4])
    return scored[0][4] if scored else None


def _find(src, want: dict, query: str) -> Optional[dict]:
    """A source's song search first (album versions, by the track's artist), then its plain search."""
    if callable(getattr(src, "search_songs", None)):
        try:
            hit = best_match(want, src.search_songs(query, 4) or [], need_artist=True)
            if hit:
                return hit
        except Exception:
            pass
    return best_match(want, src.search(query, 8) or [])


def _parse(url: str):
    """The link's parts when it is Spotify's, else None."""
    try:
        p = urlparse(url.strip() if "://" in url else "https://" + url.strip())
    except Exception:
        return None
    return p if (p.hostname or "").lower() in ("open.spotify.com", "play.spotify.com") else None


class Source:
    api = 1
    id = "spotdl"
    name = "Spotify"
    hint = "Paste a Spotify link: a track, an album or a playlist"
    home = "https://open.spotify.com/"

    def item_id(self, url: str) -> Optional[str]:
        p = _parse(url)
        if p is None:
            return None
        m = _TRACK.match(p.path)
        # A track picked out in its album's link names that track.
        mark = _TRACK_URI.match((parse_qs(p.query).get("highlight") or [""])[0])
        if not m and not mark:
            raise ValueError("This Spotify link names no track.")
        return "sp-" + (m or mark).group(1)

    def is_list(self, url: str) -> Optional[bool]:
        """Whether a link names an album or a playlist, from its address (Ametone's optional `is_list`)."""
        p = _parse(url)
        if p is None:
            return None
        listed = _LIST.match(p.path) and not _TRACK_URI.match((parse_qs(p.query).get("highlight") or [""])[0])
        return bool(listed)

    def items(self, url: str) -> Optional[list]:
        """The tracks of an album's or a playlist's link, as search results to pick from (Ametone's optional `items`)."""
        p = _parse(url)
        m = _LIST.match(p.path) if p else None
        if not m or _TRACK_URI.match((parse_qs(p.query).get("highlight") or [""])[0]):
            return None
        return _list(m.group(1), m.group(2))

    def info(self, url: str) -> dict:
        d = _page(self.item_id(url)[3:])
        return {"title": d["title"], "author": ", ".join(d["artists"]), "artists": d["artists"], "duration": d["duration"],
                "thumbnail": d["thumbnail"], "upload_date": f"{d['year']}0101" if d["year"] else None,
                "view_count": None, "artist_ref": None, "artist": ", ".join(d["artists"]), "album": d["album"],
                "track": d["track"]}

    def cover(self, url: str) -> Optional[bytes]:
        """The album picture Spotify's page names (og:image), https only."""
        pic = _page(self.item_id(url)[3:]).get("thumbnail") or ""
        if not pic.startswith("https://"):
            return None
        req = urllib.request.Request(pic, headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read(20 * 1024 * 1024 + 1)
        return data if 0 < len(data) <= 20 * 1024 * 1024 else None

    def fetch(self, url: str, dest_dir: str, item_id: str, progress: Callable[[float], None]) -> str:
        want = _page(item_id[3:])
        query = f"{' '.join(want['artists'][:2])} {want['title']}".strip()
        progress(2)
        tried = []
        for src in _others():
            try:
                hit = _find(src, want, query)
            except Exception:
                continue
            if not hit:
                tried.append(src.name)
                continue
            path = src.fetch(hit["url"], dest_dir, src.item_id(hit["url"]), lambda p: progress(2 + p * 0.98))
            ext = os.path.splitext(path)[1]
            final = os.path.join(dest_dir, item_id + ext)
            if os.path.abspath(path) != os.path.abspath(final):
                os.replace(path, final)
            progress(100)
            return final
        if not _others():
            raise NoMatch("Spotify plays no full audio: add a source plugin that can search.")
        raise NoMatch(f"No match of the right length for \"{want['title']}\" in {', '.join(tried) or 'your sources'}.")

    def friendly_error(self, exc: Exception) -> Optional[str]:
        if isinstance(exc, NoMatch):
            return str(exc)
        msg = str(exc).lower()
        if "spotify did not describe" in msg:
            return "Spotify did not describe this track (is the link right?)."
        if "timed out" in msg or "urlopen" in msg:
            return "Couldn't reach Spotify. Check the server's internet connection."
        return None
