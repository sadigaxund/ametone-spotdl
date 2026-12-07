"""Spotify links for Ametone: details from Spotify, audio matched from the user's other sources.

An Ametone source plugin (plugin API 1; the interface is in Ametone's `backend/ametone/sources.py`). Spotify's public
track page carries the title, artists, album, year, length and cover in its meta tags, so nothing needs a Spotify
account or API key. The audio is fetched through another installed source that can search: the best match is the
result whose length is closest to the Spotify track's.

Item ids are "sp-<Spotify track id>", so they never collide with another source's.
"""
import html
import json
import os
import re
import urllib.request
from typing import Callable, Optional
from urllib.parse import urlparse

__version__ = "1.0.0"

_TRACK = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?track/([A-Za-z0-9]{22})/?$")
_META = re.compile(r'<meta\s+(?:property|name)="([^"]+)"\s+content="([^"]*)"\s*/?>')
_TOLERANCE = 8  # seconds a match may differ from the Spotify length before it is ruled out
_UA = "Mozilla/5.0 (compatible; ametone-spotdl/1.0)"  # a browser UA gets the script-only page without meta tags


class NoMatch(RuntimeError):
    pass


def _page(track_id: str) -> dict:
    req = urllib.request.Request(f"https://open.spotify.com/track/{track_id}", headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        text = r.read().decode("utf-8", "replace")
    meta = {k: html.unescape(v) for k, v in _META.findall(text)}
    if not meta.get("og:title"):
        raise RuntimeError("Spotify did not describe this track.")
    # og:description: "Artist, Artist · Album · Song · 1987"
    parts = [p.strip() for p in meta.get("og:description", "").split("·")]
    artists = [a.strip() for a in (parts[0] if parts else "").split(",") if a.strip()]
    year = next((p for p in reversed(parts) if re.fullmatch(r"\d{4}", p)), "")
    album = parts[1] if len(parts) >= 4 else ""
    return {"title": meta["og:title"], "artists": artists, "album": album, "year": year,
            "duration": int(meta.get("music:duration") or 0) or None, "thumbnail": meta.get("og:image")}


def _others():
    """Other enabled sources that can search, in Ametone's order."""
    from ametone import sources  # the running Ametone
    return [s for s in sources.all_sources() if getattr(s, "id", "") != Source.id and hasattr(s, "search")]


def _words(s: str) -> set:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def best_match(want: dict, results: list) -> Optional[dict]:
    """The result closest in length to the Spotify track, preferring titles that contain the track's words."""
    title_words = _words(want["title"])
    scored = []
    for r in results:
        d = r.get("duration")
        if want.get("duration") and d and abs(d - want["duration"]) > _TOLERANCE:
            continue
        have = _words(f"{r.get('title', '')} {r.get('author', '')}")
        miss = len(title_words - have)
        gap = abs((d or 0) - (want.get("duration") or 0)) if d and want.get("duration") else _TOLERANCE
        live = 1 if ("live" in have and "live" not in title_words) else 0
        scored.append((miss, live, gap, r))
    scored.sort(key=lambda x: x[:3])
    return scored[0][3] if scored else None


class Source:
    api = 1
    id = "spotdl"
    name = "Spotify"
    hint = "Paste a Spotify track link"

    def item_id(self, url: str) -> Optional[str]:
        try:
            p = urlparse(url.strip() if "://" in url else "https://" + url.strip())
        except Exception:
            return None
        if (p.hostname or "").lower() not in ("open.spotify.com", "play.spotify.com"):
            return None
        m = _TRACK.match(p.path)
        if not m:
            raise ValueError("Only Spotify track links work for now (not albums or playlists).")
        return "sp-" + m.group(1)

    def info(self, url: str) -> dict:
        d = _page(self.item_id(url)[3:])
        return {"title": d["title"], "author": ", ".join(d["artists"]), "duration": d["duration"],
                "thumbnail": d["thumbnail"], "upload_date": f"{d['year']}0101" if d["year"] else None,
                "view_count": None, "artist_ref": None, "artist": ", ".join(d["artists"]), "album": d["album"]}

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
                hit = best_match(want, src.search(query, 8) or [])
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
