#!/usr/bin/env python3
"""
Audio CD ripper with Rich TUI.

Workflow:
  1. Detect disc / read TOC
  2. Rip tracks (cdparanoia)
  3. Encode to FLAC
  4. Find metadata (CD-Text → MusicBrainz → CDDB → interactive Discogs)
  5. Tag files & embed cover art
  6. Copy to music library
  7. Cleanup staging & eject

Usage:
  python3 scripts/ripper.py
  python3 scripts/ripper.py --config config.toml
  python3 scripts/ripper.py --device /dev/rdisk7

Dependencies:
  pip install rich
  System: cd-paranoia (or cdparanoia), flac, metaflac, drutil (macOS)
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:
    import tomllib
except ModuleNotFoundError:
    print("Python 3.11+ required (tomllib missing).", file=sys.stderr)
    sys.exit(2)

try:
    from rich.columns import Columns
    from rich.console import Console
    from rich.live import Live
    from rich.panel import Panel
    from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn
    from rich.prompt import Confirm, Prompt
    from rich import box
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text
except ImportError:
    print("Install rich for the TUI:  pip install rich", file=sys.stderr)
    sys.exit(1)


# ── Constants ─────────────────────────────────────────────────────────────────

STEP_DETECT = 0
STEP_RIP = 1
STEP_ENCODE = 2
STEP_METADATA = 3
STEP_TAG = 4
STEP_COPY = 5
STEP_CLEANUP = 6

STEP_NAMES = [
    "Detect disc",
    "Rip tracks",
    "Encode FLAC",
    "Find metadata",
    "Tag & rename",
    "Copy to library",
    "Cleanup & eject",
]

DISCOGS_RATE_DELAY = 0.5  # seconds between Discogs API calls


# ── Config ────────────────────────────────────────────────────────────────────

@dataclass
class Config:
    staging: Path
    music_flac: Path
    audio_device: str
    auto_eject: bool
    discogs_token: str
    discogs_ua: str
    discogs_timeout: int
    discogs_prefetch: int
    cddb_server: str
    cddb_timeout: int
    track_rip_timeout: int
    cleanup_staging: bool


def load_config(path: Path) -> Config:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    t = raw.get("target", {})
    tools = raw.get("tools", {})
    return Config(
        staging=Path(t.get("staging", "/tmp/cd-rip-staging")).expanduser(),
        music_flac=Path(t.get("music_flac", "/tmp/cd-rip-out")).expanduser(),
        audio_device=tools.get("audio_device", "/dev/rdisk2"),
        auto_eject=bool(tools.get("auto_eject", True)),
        discogs_token=str(tools.get("audio_discogs_token", "")),
        discogs_ua=str(tools.get("audio_discogs_user_agent", "cd-ripper/2.0 +https://github.com/user/cd-archive")),
        discogs_timeout=int(tools.get("audio_discogs_timeout_sec", 20)),
        discogs_prefetch=int(tools.get("audio_discogs_prefetch_limit", 10)),
        cddb_server=str(tools.get("audio_cddb_server", "gnudb.gnudb.org")),
        cddb_timeout=int(tools.get("audio_cddb_timeout_sec", 15)),
        track_rip_timeout=int(tools.get("audio_track_rip_timeout_sec", 300)),
        cleanup_staging=bool(tools.get("audio_cleanup_staging", True)),
    )


# ── State dataclasses ─────────────────────────────────────────────────────────

@dataclass
class TrackInfo:
    n: int
    sectors: int = 0
    duration_s: float = 0.0
    ripped: bool = False
    encoded: bool = False
    error: str = ""


@dataclass
class TOC:
    tracks: list[TrackInfo]
    offsets: list[int]   # LBA frame offsets for each track
    leadout: int = 0     # LBA frame of lead-out (end of disc)

    @property
    def track_count(self) -> int:
        return len(self.tracks)


@dataclass
class AlbumMeta:
    artist: str = "Unknown Artist"
    album: str = "Unknown Album"
    year: str = ""
    tracks: dict[int, str] = field(default_factory=dict)
    cover_url: Optional[str] = None
    source: str = ""


@dataclass
class RipState:
    step: int = STEP_DETECT
    step_detail: str = ""
    toc: Optional[TOC] = None
    meta: Optional[AlbumMeta] = None
    staging_dir: Optional[Path] = None
    final_dir: Optional[Path] = None
    log: list[str] = field(default_factory=list)
    error: Optional[str] = None
    finished: bool = False
    disc_id: str = ""       # CDDB disc ID
    mb_disc_id: str = ""    # MusicBrainz disc ID

    def log_msg(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        entry = f"[{ts}] {msg}"
        self.log.append(entry)
        if len(self.log) > 200:
            self.log = self.log[-200:]


# ── Subprocess helpers ────────────────────────────────────────────────────────

def run_cmd(
    cmd: list[str],
    timeout: Optional[int] = None,
    check: bool = True,
    input_text: Optional[str] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=check,
        input=input_text,
    )


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def find_paranoia() -> Optional[str]:
    for name in ("cd-paranoia", "cdparanoia"):
        b = which(name)
        if b:
            return b
    return None


def safe_name(s: str, fallback: str = "Unknown") -> str:
    """Filesystem-safe name component."""
    s = s.strip()
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .") or fallback


# ── Device discovery ──────────────────────────────────────────────────────────

def discover_device_candidates(configured: str) -> list[str]:
    """
    Build an ordered list of device paths to try for the optical drive.
    Tries: configured path → rdisk/disk variant → ioreg discovery → auto (no -d flag).
    """
    seen: set[str] = set()
    candidates: list[str] = []

    def add(dev: str) -> None:
        d = dev.strip()
        if not d:
            return
        if not d.startswith("/dev/"):
            d = f"/dev/{d}"
        if d not in seen:
            seen.add(d)
            candidates.append(d)

    add(configured)
    # Prefer raw device (rdisk) for sequential reads; add the other variant too
    if configured.startswith("/dev/rdisk"):
        add(configured.replace("/dev/rdisk", "/dev/disk", 1))
    elif configured.startswith("/dev/disk"):
        add(configured.replace("/dev/disk", "/dev/rdisk", 1))

    # Discover via ioreg (works even when drutil is absent / returns empty)
    for cls in ("IOCDMedia", "IODVDMedia", "IOBDMedia"):
        try:
            result = subprocess.run(
                ["ioreg", "-r", "-c", cls, "-l"],
                text=True, capture_output=True, timeout=10, check=False,
            )
            for m in re.finditer(r'"BSD Name"\s*=\s*"([^"]+)"', result.stdout):
                bsd = m.group(1)
                # Strip partition suffix (e.g. "disk7s1" → "disk7")
                base = re.sub(r"s\d+$", "", bsd)
                add(f"/dev/r{base}")  # prefer raw device
                add(f"/dev/{base}")
        except Exception:
            pass

    return candidates


def wait_for_disc_ready(log: list[str], timeout: int = 90, poll: float = 2.0) -> bool:
    """
    Poll ioreg until macOS reports an audio CD (IOCDMedia with CD_DA content).
    Returns True when ready, False if timeout expires.
    Also accepts any optical media if the CD_DA check takes too long.
    """
    def _log(msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        log.append(f"[{ts}] {msg}")

    deadline = time.monotonic() + timeout
    last_status = ""
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                ["ioreg", "-r", "-c", "IOCDMedia", "-l"],
                text=True, capture_output=True, timeout=10, check=False,
            )
            out = result.stdout
            if '"Content" = "CD_DA"' in out:
                _log("Audio CD ready (ioreg: CD_DA)")
                return True
            # Drive is present but disc still spinning up
            if "IOCDMedia" in out and last_status != "spinning":
                _log("Drive detected, waiting for disc to spin up…")
                last_status = "spinning"
        except Exception:
            pass
        time.sleep(poll)
    return False


# ── TOC reading ───────────────────────────────────────────────────────────────

def _parse_toc_output(output: str) -> Optional[TOC]:
    """Parse cdparanoia -Q stderr/stdout into a TOC. Returns None if no tracks found."""
    tracks: list[TrackInfo] = []
    offsets: list[int] = []
    leadout = 0

    for line in output.splitlines():
        line = line.strip()
        # Track line: "  1.  17668 [03:55.43]        0 [00:00.00]    no   no  2"
        m = re.match(
            r"^\s*(\d+)\.\s+"                      # track number
            r"(\d+)\s+\[(\d+):(\d+)\.\d+\]\s+"     # length: sectors [MM:SS.FF]
            r"(\d+)\s+\[(\d+):(\d+)\.\d+\]",        # begin:  sectors [MM:SS.FF]
            line,
        )
        if m:
            n = int(m.group(1))
            length_sectors = int(m.group(2))
            length_min, length_sec = int(m.group(3)), int(m.group(4))
            begin_sector = int(m.group(5))
            duration = length_min * 60 + length_sec
            tracks.append(TrackInfo(n=n, sectors=length_sectors, duration_s=duration))
            offsets.append(begin_sector)
            continue

        # TOTAL line: cdparanoia reports cumulative sectors = leadout position
        m_total = re.match(r"^TOTAL\s+(\d+)", line)
        if m_total:
            leadout = int(m_total.group(1))

    if not tracks:
        return None

    if not leadout and tracks and offsets:
        leadout = offsets[-1] + tracks[-1].sectors

    return TOC(tracks=tracks, offsets=offsets, leadout=leadout)


def read_toc(configured_device: str, log: Optional[list[str]] = None) -> tuple[TOC, str]:
    """
    Read disc TOC via cdparanoia -Q, trying multiple device paths.
    Returns (TOC, working_device).  Raises RuntimeError if nothing works.
    """
    para = find_paranoia()
    if not para:
        raise RuntimeError(
            "cdparanoia / cd-paranoia not found.\n"
            "Install with:  brew install libcdio-paranoia"
        )

    def _log(msg: str) -> None:
        if log is not None:
            ts = time.strftime("%H:%M:%S")
            log.append(f"[{ts}] {msg}")

    candidates = discover_device_candidates(configured_device)
    last_output = ""

    for dev in candidates:
        _log(f"Trying device {dev}…")
        try:
            result = subprocess.run(
                [para, "-d", dev, "-Q"],
                text=True, capture_output=True, timeout=60,
            )
            output = result.stderr or result.stdout or ""
            last_output = output
            toc = _parse_toc_output(output)
            if toc:
                if dev != configured_device:
                    _log(f"  Device fallback: using {dev}")
                return toc, dev
            # cdparanoia exited 0 but no tracks — try next
            _log(f"  {dev}: no tracks in output")
        except subprocess.TimeoutExpired:
            _log(f"  {dev}: timeout")
        except Exception as e:
            _log(f"  {dev}: {e}")

    # Final fallback: let libcdio auto-pick (no -d flag)
    _log("Trying auto device selection (no -d flag)…")
    try:
        result = subprocess.run(
            [para, "-Q"],
            text=True, capture_output=True, timeout=60,
        )
        output = result.stderr or result.stdout or ""
        last_output = output
        toc = _parse_toc_output(output)
        if toc:
            _log("  Auto device selection succeeded")
            return toc, "auto"
    except Exception as e:
        _log(f"  Auto selection failed: {e}")

    raise RuntimeError(
        f"Cannot read disc TOC. Tried: {', '.join(candidates)} + auto.\n"
        f"Last cdparanoia output:\n{last_output[:500]}"
    )


def calc_cddb_disc_id(toc: TOC) -> str:
    """Calculate CDDB disc ID (8-hex-digit string) from TOC."""
    def digit_sum(n: int) -> int:
        s = 0
        while n > 0:
            s += n % 10
            n //= 10
        return s

    # CDDB offsets include the 2-second (150-frame) lead-in
    cddb_offsets = [o + 150 for o in toc.offsets]
    cddb_leadout = toc.leadout + 150

    checksum = sum(digit_sum(o // 75) for o in cddb_offsets) % 0xFF
    total_secs = (cddb_leadout - cddb_offsets[0]) // 75 if cddb_offsets else 0
    disc_id = (checksum << 24) | (total_secs << 8) | toc.track_count
    return f"{disc_id:08x}"


def calc_mb_disc_id(toc: TOC) -> str:
    """
    Calculate MusicBrainz disc ID from TOC.
    Spec: https://musicbrainz.org/doc/Disc_ID_Calculation
    """
    first = 1
    last = toc.track_count
    # MusicBrainz includes the 150-frame CD lead-in in offsets
    mb_offsets = [o + 150 for o in toc.offsets]
    mb_leadout = toc.leadout + 150

    # Data string: 2-char first/last track, then 8-char hex offsets (leadout + 99 slots)
    data = f"{first:02X}{last:02X}{mb_leadout:08X}"
    for i in range(99):
        data += f"{mb_offsets[i]:08X}" if i < len(mb_offsets) else "00000000"

    digest = hashlib.sha1(data.encode("ascii")).digest()
    b64 = base64.b64encode(digest).decode("ascii")
    # MusicBrainz uses URL-safe substitutions for base64
    return b64.replace("+", ".").replace("/", "_").replace("=", "-")


# ── MusicBrainz lookup ────────────────────────────────────────────────────────

def lookup_musicbrainz(mb_disc_id: str, ua: str, timeout: int = 15) -> Optional[AlbumMeta]:
    """
    Query MusicBrainz by disc ID. Returns the best AlbumMeta or None.
    Also sets cover_url to the Cover Art Archive front image if available.
    """
    url = (
        f"https://musicbrainz.org/ws/2/discid/{urllib.parse.quote(mb_disc_id)}"
        f"?fmt=json&inc=artist-credits+recordings"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None  # not in MB database
        return None
    except Exception:
        return None

    releases = data.get("releases", [])
    if not releases:
        return None

    # Pick release with the most tracks across all media
    def track_count(r: dict) -> int:
        return sum(len(m.get("tracks", [])) for m in r.get("media", []))

    best = max(releases, key=track_count)
    meta = AlbumMeta(source=f"MusicBrainz ({mb_disc_id[:8]}…)")

    # Artist from artist-credit
    ac = best.get("artist-credit", [])
    artist_parts: list[str] = []
    for a in ac:
        if isinstance(a, dict):
            name = a.get("name") or (a.get("artist") or {}).get("name", "")
            joinphrase = a.get("joinphrase", "")
            if name:
                artist_parts.append(name + joinphrase)
    meta.artist = "".join(artist_parts).strip() or "Unknown Artist"

    # Album title
    meta.album = best.get("title", "").strip() or "Unknown Album"

    # Year (date is "YYYY", "YYYY-MM", or "YYYY-MM-DD")
    date = best.get("date", "") or ""
    meta.year = date[:4] if date else ""

    # Tracks from first medium that has tracks
    for medium in best.get("media", []):
        tracks = medium.get("tracks", [])
        if tracks:
            for t in tracks:
                pos = t.get("position", 0)
                title = (t.get("title") or "").strip()
                if pos and title:
                    meta.tracks[pos] = title
            break  # use first medium only

    # Cover art: query Cover Art Archive JSON API to get stable thumbnail URL
    release_id = best.get("id", "")
    if release_id:
        meta.cover_url = _caa_thumbnail_url(release_id, ua, timeout)

    return meta


def _caa_thumbnail_url(release_id: str, ua: str, timeout: int) -> Optional[str]:
    """
    Return a 500px thumbnail URL for a MusicBrainz release from the Cover Art Archive.

    CAA redirects coverartarchive.org → archive.org; the redirect chain breaks urllib's
    redirect handling for some endpoints.  We bypass that by constructing the predictable
    archive.org index URL directly, fetching the JSON, and returning the stable numbered
    thumbnail URL (which downloads cleanly over HTTP).
    """
    try:
        index_url = f"https://archive.org/download/mbid-{release_id}/index.json"
        req = urllib.request.Request(index_url, headers={"User-Agent": ua})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        images = data.get("images", [])
        front = next((im for im in images if im.get("front")), images[0] if images else None)
        if not front:
            return None
        thumbs = front.get("thumbnails") or {}
        return thumbs.get("500") or thumbs.get("large") or front.get("image")
    except Exception:
        return None


# ── CD-Text reading ───────────────────────────────────────────────────────────

def read_cdtext(track_count: int) -> Optional[AlbumMeta]:
    """Read CD-Text via drutil (macOS). Returns None if not available."""
    drutil = which("drutil")
    if not drutil:
        return None
    try:
        result = run_cmd([drutil, "cdtext"], check=False, timeout=20)
        raw = result.stdout or ""
    except Exception:
        return None

    if not raw.strip():
        return None

    meta = AlbumMeta(source="CD-Text")
    current_track: Optional[int] = None

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue

        # Track header
        m_track = re.search(r"\btrack\b\D*(\d{1,2})", line, re.IGNORECASE)
        if m_track:
            current_track = int(m_track.group(1))
            continue

        # Key=Value
        m_kv = re.match(r"^(title|performer|artist)\s*[:=]\s*(.+)$", line, re.IGNORECASE)
        if not m_kv:
            continue
        key = m_kv.group(1).lower()
        val = m_kv.group(2).strip().strip('"')
        if not val:
            continue

        if current_track and 1 <= current_track <= track_count:
            if key == "title":
                meta.tracks[current_track] = val
        else:
            if key in {"performer", "artist"} and meta.artist == "Unknown Artist":
                meta.artist = val
            elif key == "title" and meta.album == "Unknown Album":
                meta.album = val

    if meta.artist == "Unknown Artist" and meta.album == "Unknown Album" and not meta.tracks:
        return None  # CD-Text present but unparseable
    return meta


# ── CDDB / GnuDB lookup ───────────────────────────────────────────────────────

_CDDB_HELLO = "ripper localhost ripper 2.0"


def _cddb_request(server: str, cmd: str, timeout: int) -> str:
    params = urllib.parse.urlencode({"cmd": cmd, "hello": _CDDB_HELLO, "proto": "6"})
    url = f"http://{server}/~cddb/cddb.cgi?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "cd-ripper/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def lookup_cddb(server: str, disc_id: str, toc: TOC, timeout: int) -> Optional[AlbumMeta]:
    """Query CDDB/GnuDB by disc ID. Returns AlbumMeta or None."""
    offsets_str = " ".join(str(o + 150) for o in toc.offsets)
    total_secs = (toc.leadout + 150 - toc.offsets[0] - 150) // 75 if toc.offsets else 0

    try:
        query_cmd = f"cddb query {disc_id} {toc.track_count} {offsets_str} {total_secs}"
        response = _cddb_request(server, query_cmd, timeout)
    except Exception:
        return None

    lines = response.strip().splitlines()
    if not lines:
        return None

    category = cddb_id = None
    status_line = lines[0]

    if status_line.startswith("200 "):
        # Exact match: "200 category discid title"
        parts = status_line[4:].split(" ", 2)
        if len(parts) >= 2:
            category, cddb_id = parts[0], parts[1]
    elif status_line.startswith(("211 ", "210 ")):
        # Multiple matches — take first
        for ln in lines[1:]:
            if ln.strip() in {".", ""}:
                break
            parts = ln.split(" ", 2)
            if len(parts) >= 2:
                category, cddb_id = parts[0], parts[1]
                break

    if not category or not cddb_id:
        return None

    try:
        record = _cddb_request(server, f"cddb read {category} {cddb_id}", timeout)
    except Exception:
        return None

    meta = AlbumMeta(source=f"CDDB/GnuDB ({disc_id})")
    dtitle_parts: list[str] = []

    for line in record.splitlines():
        if line.startswith("#"):
            continue
        if line.startswith("DTITLE="):
            dtitle_parts.append(line[7:])
        elif line.startswith("DYEAR="):
            meta.year = line[6:].strip()
        else:
            m = re.match(r"^TTITLE(\d+)=(.+)$", line)
            if m:
                idx = int(m.group(1)) + 1  # CDDB is 0-indexed
                title = m.group(2).strip()
                # Append continuation lines
                if idx in meta.tracks:
                    meta.tracks[idx] += title
                else:
                    meta.tracks[idx] = title

    dtitle = "".join(dtitle_parts).strip()
    if " / " in dtitle:
        meta.artist, meta.album = [p.strip() for p in dtitle.split(" / ", 1)]
    elif dtitle:
        meta.album = dtitle

    if meta.album == "Unknown Album":
        return None
    return meta


# ── Discogs API ───────────────────────────────────────────────────────────────

def _discogs_get(url: str, token: str, ua: str, timeout: int) -> Optional[dict]:
    headers = {"User-Agent": ua}
    if token:
        headers["Authorization"] = f"Discogs token={token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def discogs_search(query: str, token: str, ua: str, timeout: int) -> list[dict]:
    """Return up to 25 Discogs search results."""
    params = urllib.parse.urlencode({"q": query, "type": "release,master", "per_page": "25"})
    data = _discogs_get(f"https://api.discogs.com/database/search?{params}", token, ua, timeout)
    if not data:
        return []
    results = data.get("results", [])
    # Deduplicate
    seen: set[str] = set()
    out: list[dict] = []
    for r in results:
        key = f"{r.get('type')}:{r.get('id')}"
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def discogs_fetch_detail(rid: int, rtype: str, token: str, ua: str, timeout: int) -> Optional[dict]:
    """Fetch full release or master details from Discogs."""
    base = "masters" if rtype == "master" else "releases"
    detail = _discogs_get(f"https://api.discogs.com/{base}/{rid}", token, ua, timeout)
    if not detail:
        return None
    # For masters, also fetch the main release to get complete tracklist/images
    if rtype == "master":
        main_rel = detail.get("main_release")
        if main_rel:
            time.sleep(DISCOGS_RATE_DELAY)
            rel = _discogs_get(f"https://api.discogs.com/releases/{main_rel}", token, ua, timeout)
            if rel:
                if not detail.get("tracklist") and rel.get("tracklist"):
                    detail["tracklist"] = rel["tracklist"]
                if not detail.get("images") and rel.get("images"):
                    detail["images"] = rel["images"]
                if not detail.get("artists") and rel.get("artists"):
                    detail["artists"] = rel["artists"]
    return detail


def extract_discogs_meta(result: dict, detail: dict) -> AlbumMeta:
    """Build AlbumMeta from a Discogs result + detail dict."""
    meta = AlbumMeta(source=f"Discogs {result.get('type','release')}:{result.get('id','')}")

    # Artist
    artists = detail.get("artists") or []
    if artists and isinstance(artists[0], dict):
        raw_artist = str(artists[0].get("name", "")).strip()
        # Remove Discogs duplicate-disambiguation suffix "(N)"
        meta.artist = re.sub(r"\s*\(\d+\)\s*$", "", raw_artist) or "Unknown Artist"

    # Album title: prefer detail.title, fall back to result.title "Artist - Album" format
    detail_title = str(detail.get("title", "")).strip()
    result_title = str(result.get("title", "")).strip()

    if detail_title and " - " not in detail_title:
        meta.album = detail_title
    elif " - " in result_title:
        _artist_part, album_part = result_title.split(" - ", 1)
        meta.album = album_part.strip() or detail_title or "Unknown Album"
        if meta.artist == "Unknown Artist" and _artist_part:
            meta.artist = _artist_part.strip()
    elif detail_title:
        meta.album = detail_title

    # Year
    meta.year = str(detail.get("year", result.get("year", "")) or "").strip()

    # Tracks
    seq = 1
    for t in detail.get("tracklist", []):
        if not isinstance(t, dict):
            continue
        if str(t.get("type_", "track")).lower() not in {"track", ""}:
            continue
        ttitle = str(t.get("title", "")).strip()
        if not ttitle:
            continue
        pos = str(t.get("position", "")).strip()
        # Parse position: numeric positions only; vinyl-style (A1/B2) or missing → sequential
        try:
            n = int(pos)
        except (ValueError, TypeError):
            # Non-numeric (vinyl sides A1/B2, blank, etc.) — use seq so side-B tracks
            # don't overwrite side-A tracks with the same number.
            n = seq
        meta.tracks[n] = ttitle
        seq += 1

    # Cover art
    images = detail.get("images") or []
    if images:
        primary = next((im for im in images if isinstance(im, dict) and im.get("type") == "primary"), None)
        img = primary or (images[0] if isinstance(images[0], dict) else None)
        if img:
            meta.cover_url = img.get("uri") or img.get("uri150")

    return meta


# ── Cover art + tagging ───────────────────────────────────────────────────────

def download_cover(url: str, ua: str, timeout: int) -> Optional[bytes]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def embed_cover_in_flac(flac_path: Path, cover_data: bytes) -> bool:
    """Embed cover art into a FLAC file using metaflac."""
    metaflac = which("metaflac")
    if not metaflac:
        return False
    suffix = ".png" if cover_data[:4] == b"\x89PNG" else ".jpg"
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(cover_data)
        tmp.flush()
        tmp.close()
        # Remove existing picture blocks
        run_cmd([metaflac, "--remove", "--block-type=PICTURE", str(flac_path)], check=False, timeout=15)
        # Import picture: "type|mime|description|WIDTHxHEIGHT|filename"
        pic_spec = f"3|{mime}|Front cover||{tmp.name}"
        run_cmd([metaflac, f"--import-picture-from={pic_spec}", str(flac_path)], check=True, timeout=15)
        return True
    except Exception:
        return False
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def tag_flac(flac_path: Path, artist: str, album: str, title: str, track: int, year: str = "") -> bool:
    metaflac = which("metaflac")
    if not metaflac:
        return False
    cmd = [
        metaflac,
        "--remove-tag=ARTIST",
        "--remove-tag=ALBUM",
        "--remove-tag=TITLE",
        "--remove-tag=TRACKNUMBER",
        "--remove-tag=DATE",
        f"--set-tag=ARTIST={artist}",
        f"--set-tag=ALBUM={album}",
        f"--set-tag=TITLE={title}",
        f"--set-tag=TRACKNUMBER={track:02d}",
    ]
    if year:
        cmd.append(f"--set-tag=DATE={year}")
    cmd.append(str(flac_path))
    try:
        run_cmd(cmd, check=True, timeout=30)
        return True
    except Exception:
        return False


# ── Ripping + encoding ────────────────────────────────────────────────────────

def rip_track(device: str, track: int, out_wav: Path, timeout: int, para_bin: str) -> None:
    """Rip a single audio track to WAV using cdparanoia."""
    cmd = [para_bin, "-d", device, str(track), str(out_wav)]
    result = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        stderr = (result.stderr or result.stdout or "")[:300]
        raise RuntimeError(f"cdparanoia exit {result.returncode}: {stderr}")
    if not out_wav.exists() or out_wav.stat().st_size < 4096:
        raise RuntimeError(f"Track {track}: output WAV missing or suspiciously small")


def encode_flac(wav_path: Path, flac_path: Path) -> None:
    """Encode a WAV file to FLAC at compression level 8."""
    flac_bin = which("flac")
    if not flac_bin:
        raise RuntimeError("flac not found. Install with: brew install flac")
    result = subprocess.run(
        [flac_bin, "-8", "-f", "-o", str(flac_path), str(wav_path)],
        text=True,
        capture_output=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(f"flac exit {result.returncode}: {(result.stderr or '')[:200]}")
    if not flac_path.exists():
        raise RuntimeError(f"FLAC output not created: {flac_path}")


# ── TUI rendering ─────────────────────────────────────────────────────────────

def make_step_text(state: RipState) -> Text:
    txt = Text()
    for i, name in enumerate(STEP_NAMES):
        if i < state.step:
            txt.append(f"  ✓  {i + 1}. {name}\n", style="green")
        elif i == state.step:
            detail = f"  — {state.step_detail}" if state.step_detail else ""
            txt.append(f"  ⟳  {i + 1}. {name}{detail}\n", style="bold yellow")
        else:
            txt.append(f"       {i + 1}. {name}\n", style="dim")
    return txt


def make_track_grid(toc: TOC) -> Text:
    txt = Text()
    for t in toc.tracks:
        if t.error:
            icon, style = "✗", "bold red"
        elif t.encoded:
            icon, style = "✓", "green"
        elif t.ripped:
            icon, style = "⟳", "yellow"
        else:
            icon, style = "·", "dim"
        txt.append(f" {icon}{t.n:02d}", style=style)
        if t.n % 8 == 0:
            txt.append("\n")
    return txt


def make_log_text(log: list[str], lines: int = 10) -> Text:
    txt = Text()
    for entry in log[-lines:]:
        txt.append(entry + "\n", style="dim")
    return txt


def render_state(state: RipState, device: str) -> Panel:
    """Build the full Rich Panel renderable from current state."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(min_width=40)

    # Header info
    header = Text()
    header.append("Device: ", style="dim")
    header.append(device, style="cyan")
    if state.disc_id:
        header.append(f"  Disc ID: ", style="dim")
        header.append(state.disc_id, style="cyan")
    if state.meta:
        header.append(f"\n{state.meta.artist}", style="bold")
        header.append(" — ", style="dim")
        header.append(state.meta.album, style="bold")
        if state.meta.year:
            header.append(f" ({state.meta.year})", style="dim")
        header.append(f"  [{state.meta.source}]", style="dim italic")
    grid.add_row(header)

    # Steps
    grid.add_row(Panel(make_step_text(state), title="Steps", border_style="blue", padding=(0, 1)))

    # Track grid (if disc has been detected)
    if state.toc:
        grid.add_row(Panel(make_track_grid(state.toc), title=f"Tracks ({state.toc.track_count})", border_style="blue", padding=(0, 1)))

    # Error
    if state.error:
        grid.add_row(Text(f"ERROR: {state.error}", style="bold red"))

    # Log
    grid.add_row(Panel(make_log_text(state.log), title="Log", border_style="blue", padding=(0, 1)))

    title_style = "bold green" if state.finished else "bold blue"
    return Panel(grid, title="🎵  Audio CD Ripper", border_style=title_style, padding=(0, 1))


# ── Interactive Discogs search ────────────────────────────────────────────────

def _parse_discogs_ref(s: str) -> Optional[tuple[int, str]]:
    """
    Detect a Discogs URL, short form, or plain ID in s.
    Returns (release_id, rtype) or None.

    Accepted formats:
      https://www.discogs.com/release/368061-Miles-Davis-Kind-Of-Blue
      https://www.discogs.com/master/12345-...
      release:368061  /  master:12345
      368061            (plain integer → assumes 'release')
    """
    s = s.strip()
    m = re.match(r"https?://(?:www\.)?discogs\.com/(release|master)/(\d+)", s)
    if m:
        return int(m.group(2)), m.group(1)
    m = re.match(r"^(release|master):(\d+)$", s, re.IGNORECASE)
    if m:
        return int(m.group(2)), m.group(1).lower()
    if re.match(r"^\d+$", s):
        return int(s), "release"
    return None


def interactive_discogs_search(
    console: Console,
    cfg: Config,
    hint: str,
    expected_tracks: int,
) -> Optional[AlbumMeta]:
    """
    Full-screen interactive Discogs search.
    Returns AlbumMeta if user selects a match, None to skip.
    """
    console.print()
    console.rule("[bold cyan]Metadata Search — Discogs[/bold cyan]")
    console.print(f"  Expected tracks: [cyan]{expected_tracks}[/cyan]")
    console.print("  [dim]Tip: paste a Discogs URL or release ID to fetch directly[/dim]")
    console.print()

    query = hint

    while True:
        # Ask for search query or direct URL/ID
        if query:
            new_q = Prompt.ask("  Search / Discogs URL or ID", default=query, console=console)
        else:
            new_q = Prompt.ask("  Search / Discogs URL or ID ([bold]q[/bold] to skip)", console=console)
            if new_q.strip().lower() in {"q", ""}:
                return None
        query = new_q.strip()
        if not query:
            return None

        # Direct Discogs URL or release ID — skip search entirely
        parsed = _parse_discogs_ref(query)
        if parsed:
            rid, rtype = parsed
            console.print(f"  [dim]Fetching Discogs {rtype} {rid}…[/dim]")
            detail = discogs_fetch_detail(rid, rtype, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
            if not detail:
                console.print("  [red]Could not fetch that release. Check the URL/ID.[/red]")
                query = ""
                continue
            fake_result = {
                "type": rtype, "id": rid,
                "title": detail.get("title", ""),
                "year": detail.get("year", ""),
            }
            direct_meta = extract_discogs_meta(fake_result, detail)
            console.print()
            console.rule(f"[bold]{direct_meta.artist} — {direct_meta.album}[/bold] ({direct_meta.year})")
            console.print(f"  [dim]{len(direct_meta.tracks)} tracks  (expected {expected_tracks})[/dim]")
            for tn, tt in sorted(direct_meta.tracks.items()):
                console.print(f"    [dim]{tn:02d}.[/dim] {tt}")
            console.print()
            if Confirm.ask("  Use this release?", default=True, console=console):
                return direct_meta
            query = ""
            continue

        # Search Discogs
        console.print(f"  [dim]Searching:[/dim] {query}", end="")
        results = discogs_search(query, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
        console.print(f"  [dim]→ {len(results)} results[/dim]")

        if not results:
            console.print("  [yellow]No results. Try a different search.[/yellow]")
            query = ""
            continue

        # Fetch details for top N results to get track counts
        fetch_n = min(len(results), cfg.discogs_prefetch)
        console.print(f"  [dim]Fetching details for top {fetch_n} results…[/dim]")
        enriched: list[dict] = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            console=console,
            transient=True,
        ) as progress:
            task = progress.add_task("Fetching…", total=fetch_n)
            for r in results[:fetch_n]:
                rtype = r.get("type", "release")
                rid = int(r.get("id", 0))
                detail = discogs_fetch_detail(rid, rtype, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
                if detail:
                    meta = extract_discogs_meta(r, detail)
                    r["_meta"] = meta
                    r["_track_count"] = len(meta.tracks)
                else:
                    r["_meta"] = None
                    r["_track_count"] = 0
                enriched.append(r)
                progress.advance(task)
                time.sleep(DISCOGS_RATE_DELAY)

        # Sort: exact track count match → near match → any
        enriched.sort(key=lambda r: (
            0 if r["_track_count"] == expected_tracks else 1,
            abs(r["_track_count"] - expected_tracks),
            -r["_track_count"],
        ))

        # Display results table
        table = Table(
            show_header=True,
            header_style="bold cyan",
            box=box.ROUNDED,
            padding=(0, 1),
        )
        table.add_column("#", style="bold", width=3, justify="right")
        table.add_column("Artist — Album", min_width=38)
        table.add_column("Year", width=6)
        table.add_column("Tracks", width=7, justify="right")
        table.add_column("Type", width=8)

        for i, r in enumerate(enriched, start=1):
            title = r.get("title", "")
            year = str(r.get("year", "") or "")
            tc = r["_track_count"]
            rtype = r.get("type", "")

            if tc == expected_tracks:
                tc_str = f"[bold green]{tc} ✓[/bold green]"
            elif tc > 0:
                tc_str = f"[yellow]{tc}[/yellow]"
            else:
                tc_str = "[dim]?[/dim]"

            table.add_row(str(i), title, year, tc_str, rtype)

        console.print()
        console.print(table)
        console.print()
        console.print(
            "  [dim]Enter [bold]number[/bold] to select  "
            "[bold]v N[/bold] to view tracklist  "
            "[bold]s[/bold] to search again  "
            "[bold]q[/bold] to skip metadata[/dim]"
        )

        # User picks from this result set
        while True:
            choice = input("  > ").strip().lower()

            if choice == "q":
                return None

            if choice == "s":
                query = ""
                break  # back to outer while loop

            if choice.startswith("v "):
                try:
                    idx = int(choice[2:].strip()) - 1
                    if 0 <= idx < len(enriched):
                        r = enriched[idx]
                        meta: Optional[AlbumMeta] = r.get("_meta")
                        if meta:
                            console.print()
                            console.rule(f"[bold]{meta.artist} — {meta.album}[/bold] ({meta.year})")
                            for tn, tt in sorted(meta.tracks.items()):
                                console.print(f"    [dim]{tn:02d}.[/dim] {tt}")
                            console.print()
                        else:
                            console.print("  [yellow]Details not available.[/yellow]")
                except (ValueError, IndexError):
                    pass
                continue

            try:
                idx = int(choice) - 1
                if 0 <= idx < len(enriched):
                    meta = enriched[idx].get("_meta")
                    if meta:
                        return meta
                    console.print("  [yellow]Could not load details for that entry.[/yellow]")
                else:
                    console.print(f"  [dim]Enter a number between 1 and {len(enriched)}[/dim]")
            except ValueError:
                console.print("  [dim]Enter a number, 's', 'v N', or 'q'[/dim]")


def prompt_manual_metadata(console: Console, track_count: int, hint: AlbumMeta) -> AlbumMeta:
    """Ask user for artist / album / year. Track titles are left generic for later fixing."""
    console.print()
    console.rule("[bold cyan]Manual Metadata Entry[/bold cyan]")
    meta = AlbumMeta(source="manual")

    artist = Prompt.ask("  Artist", default=hint.artist if hint.artist != "Unknown Artist" else "", console=console)
    album = Prompt.ask("  Album title", default=hint.album if hint.album != "Unknown Album" else "", console=console)
    year = Prompt.ask("  Year", default=hint.year or "", console=console)
    meta.artist = artist.strip() or "Unknown Artist"
    meta.album = album.strip() or "Unknown Album"
    meta.year = year.strip()

    # Leave track titles empty — they will be "Track NN" placeholders.
    # Run fix_audio_metadata.py on the library directory afterwards to apply
    # proper titles and cover art.
    console.print(
        f"  [dim]Track titles: generic (Track 01 … Track {track_count:02d}). "
        "Fix later with fix_audio_metadata.py.[/dim]"
    )

    return meta


# ── Main workflow ─────────────────────────────────────────────────────────────

class AudioRipper:
    def __init__(self, cfg: Config, device: str, console: Console) -> None:
        self.cfg = cfg
        self.device = device
        self.console = console
        self.state = RipState()
        self._live: Optional[Live] = None

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _log(self, msg: str) -> None:
        self.state.log_msg(msg)

    def _refresh(self) -> None:
        if self._live:
            self._live.update(render_state(self.state, self.device))

    def _pause_live(self) -> None:
        """Stop the live display for interactive input."""
        if self._live:
            self._live.stop()

    def _resume_live(self) -> None:
        """Restart the live display after interactive input."""
        if self._live:
            self._live.start()

    def _set_step(self, step: int, detail: str = "") -> None:
        self.state.step = step
        self.state.step_detail = detail
        self._refresh()

    # ── Steps ─────────────────────────────────────────────────────────────────

    def step_detect(self) -> None:
        """Step 0: Wait for disc, read TOC, calculate disc IDs."""
        self._set_step(STEP_DETECT, "Waiting for disc…")
        self._log("Waiting for audio CD to be ready…")
        self._refresh()

        ready = wait_for_disc_ready(self.state.log, timeout=90, poll=2.0)
        if not ready:
            raise RuntimeError(
                "No audio CD detected within 90 s. "
                "Make sure the disc is inserted and the drive is connected."
            )

        self._set_step(STEP_DETECT, "Reading TOC…")
        self._refresh()

        toc, working_device = read_toc(self.device, log=self.state.log)
        if working_device != self.device:
            self.device = working_device  # update so ripping uses the same device
        disc_id = calc_cddb_disc_id(toc)
        mb_disc_id = calc_mb_disc_id(toc)
        self.state.toc = toc
        self.state.disc_id = disc_id
        self.state.mb_disc_id = mb_disc_id
        self._log(f"TOC read: {toc.track_count} tracks")
        self._log(f"CDDB disc ID: {disc_id}  MB disc ID: {mb_disc_id[:8]}…")
        self._set_step(STEP_DETECT, f"{toc.track_count} tracks")
        self._refresh()

        # Create staging directory
        stamp = time.strftime("%Y%m%d-%H%M%S")
        staging = self.cfg.staging / f"rip-{disc_id}-{stamp}"
        staging.mkdir(parents=True, exist_ok=True)
        self.state.staging_dir = staging
        self._log(f"Staging: {staging}")

    def step_rip(self) -> None:
        """Step 1: Rip all tracks with cdparanoia."""
        self._set_step(STEP_RIP)
        toc = self.state.toc
        assert toc and self.state.staging_dir

        para = find_paranoia()
        if not para:
            raise RuntimeError("cdparanoia/cd-paranoia not found.")

        failed: list[int] = []

        for track in toc.tracks:
            self._set_step(STEP_RIP, f"track {track.n}/{toc.track_count}")
            self._log(f"Ripping track {track.n:02d}…")
            self._refresh()

            wav_path = self.state.staging_dir / f"track{track.n:02d}.wav"
            t_start = time.monotonic()
            try:
                rip_track(self.device, track.n, wav_path, self.cfg.track_rip_timeout, para)
                elapsed = time.monotonic() - t_start
                track.ripped = True
                self._log(f"  Track {track.n:02d} ripped ({elapsed:.0f}s)")
            except Exception as e:
                track.error = str(e)
                failed.append(track.n)
                self._log(f"  Track {track.n:02d} FAILED: {e}")

            self._refresh()

        # Retry failed tracks interactively
        if failed:
            self._pause_live()
            self.console.print()
            self.console.print(f"[yellow]  {len(failed)} track(s) failed: {failed}[/yellow]")
            for n in list(failed):
                if Confirm.ask(f"  Retry track {n:02d}?", default=True, console=self.console):
                    wav_path = self.state.staging_dir / f"track{n:02d}.wav"
                    track = next(t for t in toc.tracks if t.n == n)
                    try:
                        self._log(f"Retrying track {n:02d}…")
                        rip_track(self.device, n, wav_path, self.cfg.track_rip_timeout, para)
                        track.ripped = True
                        track.error = ""
                        failed.remove(n)
                        self.console.print(f"  [green]Track {n:02d} OK on retry[/green]")
                    except Exception as e:
                        track.error = str(e)
                        self.console.print(f"  [red]Track {n:02d} still failed: {e}[/red]")
            self._resume_live()

        ripped_count = sum(1 for t in toc.tracks if t.ripped)
        self._log(f"Ripped {ripped_count}/{toc.track_count} tracks")

    def step_encode(self) -> None:
        """Step 2: Encode WAV files to FLAC."""
        self._set_step(STEP_ENCODE)
        toc = self.state.toc
        assert toc and self.state.staging_dir

        for track in toc.tracks:
            if not track.ripped:
                continue
            wav_path = self.state.staging_dir / f"track{track.n:02d}.wav"
            flac_path = self.state.staging_dir / f"track{track.n:02d}.flac"
            self._set_step(STEP_ENCODE, f"track {track.n}/{toc.track_count}")
            self._log(f"Encoding track {track.n:02d} → FLAC…")
            self._refresh()
            try:
                encode_flac(wav_path, flac_path)
                track.encoded = True
                wav_path.unlink(missing_ok=True)
                self._log(f"  Track {track.n:02d} encoded")
            except Exception as e:
                track.error = str(e)
                self._log(f"  Track {track.n:02d} encode FAILED: {e}")
            self._refresh()

        encoded_count = sum(1 for t in toc.tracks if t.encoded)
        self._log(f"Encoded {encoded_count}/{toc.track_count} tracks")

    def step_metadata(self) -> None:
        """Step 3: Gather metadata via CD-Text → MusicBrainz → CDDB → interactive Discogs."""
        self._set_step(STEP_METADATA)
        toc = self.state.toc
        assert toc

        meta: Optional[AlbumMeta] = None
        hint_query = ""

        # 1. CD-Text (on-disc, instant)
        self._set_step(STEP_METADATA, "CD-Text…")
        self._log("Trying CD-Text…")
        self._refresh()
        cdtext = read_cdtext(toc.track_count)
        if cdtext and cdtext.album != "Unknown Album":
            self._log(f"  CD-Text: {cdtext.artist} — {cdtext.album}")
            meta = cdtext
            hint_query = f"{cdtext.artist} {cdtext.album}"
        else:
            self._log("  CD-Text: not found")

        # 2. MusicBrainz disc ID lookup (TOC-based, very reliable)
        self._set_step(STEP_METADATA, "MusicBrainz…")
        self._log(f"Querying MusicBrainz ({self.state.mb_disc_id[:8]}…)…")
        self._refresh()
        mb_meta = lookup_musicbrainz(self.state.mb_disc_id, self.cfg.discogs_ua)
        if mb_meta and mb_meta.album != "Unknown Album":
            self._log(f"  MusicBrainz: {mb_meta.artist} — {mb_meta.album} ({len(mb_meta.tracks)} tracks)")
            if not meta:
                meta = mb_meta
            else:
                # Merge: MB fills in tracks/year if CD-Text is incomplete
                if not meta.tracks and mb_meta.tracks:
                    meta.tracks = mb_meta.tracks
                if not meta.year and mb_meta.year:
                    meta.year = mb_meta.year
                if not meta.cover_url and mb_meta.cover_url:
                    meta.cover_url = mb_meta.cover_url
            hint_query = f"{mb_meta.artist} {mb_meta.album}"
        else:
            self._log("  MusicBrainz: no match")

        # 3. CDDB/GnuDB (as additional fallback / track title source)
        if not meta or not meta.tracks:
            self._set_step(STEP_METADATA, "CDDB…")
            self._log(f"Querying CDDB ({self.state.disc_id})…")
            self._refresh()
            cddb = lookup_cddb(self.cfg.cddb_server, self.state.disc_id, toc, self.cfg.cddb_timeout)
            if cddb:
                self._log(f"  CDDB: {cddb.artist} — {cddb.album}")
                if not meta:
                    meta = cddb
                    hint_query = f"{cddb.artist} {cddb.album}"
                else:
                    if not meta.tracks and cddb.tracks:
                        meta.tracks = cddb.tracks
                    if not meta.year and cddb.year:
                        meta.year = cddb.year
                    if meta.artist == "Unknown Artist" and cddb.artist != "Unknown Artist":
                        meta.artist = cddb.artist
            else:
                self._log("  CDDB: no match")

        # ── Interactive phase ──────────────────────────────────────────────────
        self._pause_live()
        self.console.print()
        self.console.rule("[bold]Metadata[/bold]")

        if meta and meta.album != "Unknown Album":
            self.console.print(
                f"  [bold]{meta.artist}[/bold] — [bold]{meta.album}[/bold]"
                + (f" ([dim]{meta.year}[/dim])" if meta.year else "")
            )
            self.console.print(
                f"  {len(meta.tracks)}/{toc.track_count} track titles  "
                f"  cover: {'yes' if meta.cover_url else 'no'}  "
                f"  [{meta.source}]"
            )
        else:
            self.console.print("  [yellow]No automatic metadata found.[/yellow]")

        # Decide whether to go to Discogs
        auto_ok = (
            meta is not None
            and meta.album != "Unknown Album"
            and len(meta.tracks) == toc.track_count
            and meta.cover_url
        )
        if auto_ok:
            self.console.print()
            choice = Prompt.ask(
                "  Metadata complete. What next?",
                choices=["use", "discogs", "manual"],
                default="use",
                console=self.console,
            )
        else:
            self.console.print(
                "  [dim]manual[/dim] = enter artist/album now, fix track titles later with fix_audio_metadata.py"
            )
            self.console.print()
            choice = Prompt.ask(
                "  What next?",
                choices=["manual", "discogs", "use"],
                default="manual",
                console=self.console,
            )

        if choice == "discogs":
            discogs_meta = interactive_discogs_search(
                self.console, self.cfg, hint_query, toc.track_count
            )
            if discogs_meta:
                meta = discogs_meta
            elif not meta:
                choice = "manual"  # fall through to manual if Discogs skipped with nothing

        if choice == "manual" or not meta:
            meta = prompt_manual_metadata(self.console, toc.track_count, meta or AlbumMeta())

        self.state.meta = meta
        self._log(f"Metadata: {meta.artist} — {meta.album} ({meta.source})")
        self._resume_live()
        self._refresh()

    def step_tag(self) -> None:
        """Step 4: Tag FLAC files, rename, embed cover art."""
        self._set_step(STEP_TAG)
        toc = self.state.toc
        meta = self.state.meta
        assert toc and meta and self.state.staging_dir

        # Download cover art
        cover_data: Optional[bytes] = None
        if meta.cover_url:
            self._log(f"Downloading cover art…")
            self._refresh()
            cover_data = download_cover(meta.cover_url, self.cfg.discogs_ua, self.cfg.discogs_timeout)
            if cover_data:
                self._log(f"  Cover art downloaded ({len(cover_data) // 1024} KB)")
                # Save cover.jpg to staging dir
                cover_file = self.state.staging_dir / "cover.jpg"
                cover_file.write_bytes(cover_data)
            else:
                self._log("  Cover art download failed")
        self._refresh()

        # Tag and rename each track
        for track in toc.tracks:
            if not track.encoded:
                continue
            flac_path = self.state.staging_dir / f"track{track.n:02d}.flac"
            if not flac_path.exists():
                continue

            title = meta.tracks.get(track.n, f"Track {track.n:02d}")
            tag_flac(flac_path, meta.artist, meta.album, title, track.n, meta.year)

            # Embed cover art
            if cover_data:
                embed_cover_in_flac(flac_path, cover_data)

            # Rename to "NN - Title.flac"
            new_name = f"{track.n:02d} - {safe_name(title)}.flac"
            new_path = self.state.staging_dir / new_name
            if new_path != flac_path and not new_path.exists():
                flac_path.rename(new_path)

            self._log(f"  Tagged: {new_name}")
            self._refresh()

        self._set_step(STEP_TAG, "done")

    def step_copy(self) -> None:
        """Step 5: Copy tagged files to music library (with drive-reconnect retry)."""
        self._set_step(STEP_COPY)
        meta = self.state.meta
        assert meta and self.state.staging_dir

        album_dir_name = f"{safe_name(meta.artist)} - {safe_name(meta.album)}"
        if meta.year:
            album_dir_name += f" ({meta.year})"

        while True:
            try:
                dest = self.cfg.music_flac / album_dir_name
                if dest.exists():
                    dest = self.cfg.music_flac / f"{album_dir_name} [{self.state.disc_id}]"

                dest.mkdir(parents=True, exist_ok=True)
                self._log(f"Copying to: {dest}")
                self._refresh()

                for f in sorted(self.state.staging_dir.iterdir()):
                    if f.suffix in {".flac", ".jpg", ".png"}:
                        target = dest / f.name
                        if not target.exists():
                            shutil.copy2(f, target)
                            self._log(f"  Copied: {f.name}")
                        else:
                            self._log(f"  Skipped (exists): {f.name}")

                self.state.final_dir = dest
                self._log(f"Library copy done: {dest}")
                self._set_step(STEP_COPY, "done")
                self._refresh()
                return

            except OSError as e:
                self._pause_live()
                self.console.print(f"\n[bold yellow]Copy failed:[/bold yellow] {e}")
                self.console.print(
                    "  Files are safe in staging. Reconnect the drive, then press "
                    "[bold]Enter[/bold] to retry  (Ctrl-C to abort).\n"
                    f"  [dim]Staging: {self.state.staging_dir}[/dim]"
                )
                try:
                    input("  > ")
                except (EOFError, KeyboardInterrupt):
                    raise RuntimeError(
                        f"Copy aborted after drive error: {e}\n"
                        f"Files remain in staging: {self.state.staging_dir}\n"
                        f"Run:  python3 scripts/fix_audio_metadata.py "
                        f'"{self.state.staging_dir}" --copy-to-library'
                    ) from e
                self._log("Retrying copy after drive reconnect…")
                self._resume_live()

    def step_cleanup(self) -> None:
        """Step 6: Remove staging directory and eject disc."""
        self._set_step(STEP_CLEANUP)

        # Remove staging if all tracks encoded successfully
        if self.cfg.cleanup_staging and self.state.staging_dir:
            toc = self.state.toc
            all_ok = toc and all(t.encoded for t in toc.tracks if t.ripped)
            if all_ok:
                shutil.rmtree(self.state.staging_dir, ignore_errors=True)
                self._log("Staging directory removed")
            else:
                self._log("Staging kept (some tracks not fully processed)")
        self._refresh()

        # Eject
        if self.cfg.auto_eject:
            drutil = which("drutil")
            if drutil:
                try:
                    subprocess.run([drutil, "tray", "eject"], timeout=10, check=False, capture_output=True)
                    self._log("Disc ejected")
                except Exception:
                    self._log("Eject failed (eject manually)")
            else:
                self._log("drutil not found — please eject manually")
        self._refresh()

        self.state.finished = True
        self._set_step(STEP_CLEANUP, "done")

    # ── Main run ──────────────────────────────────────────────────────────────

    def _run_once(self) -> bool:
        """Run all steps for one disc. Returns True if completed successfully."""
        with Live(
            render_state(self.state, self.device),
            console=self.console,
            refresh_per_second=4,
            screen=False,
        ) as live:
            self._live = live
            try:
                self.step_detect()
                self.step_rip()
                self.step_encode()
                self.step_metadata()  # pauses/resumes live internally for interactive input
                self.step_tag()
                self.step_copy()
                self.step_cleanup()
                return True

            except KeyboardInterrupt:
                self._pause_live()
                self.console.print("\n[yellow]Interrupted.[/yellow]")
                raise  # re-raise so the loop can exit cleanly
            except Exception as e:
                self.state.error = str(e)
                self._refresh()
                self._pause_live()
                self.console.print(f"\n[bold red]Error:[/bold red] {e}")
                return False
            finally:
                self._live = None

    def _print_summary(self) -> None:
        self.console.print()
        if self.state.final_dir:
            self.console.rule("[bold green]Done[/bold green]")
            self.console.print(f"  Output: [bold]{self.state.final_dir}[/bold]")
        if self.state.meta:
            m = self.state.meta
            self.console.print(f"  [bold]{m.artist}[/bold] — [bold]{m.album}[/bold]" +
                                (f" ({m.year})" if m.year else ""))
        toc = self.state.toc
        if toc:
            ok = sum(1 for t in toc.tracks if t.encoded)
            failed = [t.n for t in toc.tracks if t.error]
            line = f"  Tracks: [green]{ok} OK[/green]"
            if failed:
                line += f"  [red]{len(failed)} failed: {failed}[/red]"
            self.console.print(line)

    def run(self) -> None:
        """
        Main loop: rip one disc, show summary, wait for next disc or quit.
        Press Ctrl-C or type 'q' at the prompt to exit.
        """
        disc_num = 0
        while True:
            disc_num += 1

            if disc_num > 1:
                # Reset state for the next disc
                self.state = RipState()
                self.console.print()
                self.console.rule(f"[bold blue]Ready for disc {disc_num}[/bold blue]")
                self.console.print(
                    "  Insert the next CD, then press [bold]Enter[/bold]  "
                    "(or type [bold]q[/bold] to quit)"
                )
                try:
                    ans = input("  > ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    self.console.print("\n[yellow]Exiting.[/yellow]")
                    break
                if ans in ("q", "quit", "exit"):
                    self.console.print("Goodbye.")
                    break

            # Run the disc
            try:
                success = self._run_once()
            except KeyboardInterrupt:
                self.console.print("\n[yellow]Exiting.[/yellow]")
                break

            self._print_summary()

            if not success:
                self.console.print()
                try:
                    ans = input("  Error occurred. Continue with next disc? [Y/n]: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    break
                if ans in ("n", "no"):
                    break


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audio CD ripper with Rich TUI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--config", default="config.toml",
        help="Path to config.toml (default: ./config.toml)",
    )
    parser.add_argument(
        "--device", default="",
        help="Override optical drive device (e.g. /dev/rdisk7)",
    )
    args = parser.parse_args()

    config_path = Path(args.config).expanduser()
    if not config_path.exists():
        print(f"Config not found: {config_path}", file=sys.stderr)
        print("Copy config.example.toml to config.toml and edit.", file=sys.stderr)
        return 2

    cfg = load_config(config_path)
    device = args.device.strip() or cfg.audio_device

    console = Console()
    console.print(f"[bold blue]🎵 Audio CD Ripper[/bold blue]  device=[cyan]{device}[/cyan]  config=[dim]{config_path}[/dim]")
    console.print()

    ripper = AudioRipper(cfg, device, console)
    ripper.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
