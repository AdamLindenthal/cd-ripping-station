#!/usr/bin/env python3
"""
Disc archiver for macOS optical drives.

Supports:
- audio CDs via cdparanoia-style backend (preferred), optional legacy backends
- DVD-Video via makemkvcon (fallback to ISO image)
- data discs via recursive copy with hash dedupe
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pwd
import re
import select
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    print("Python 3.11+ is required (tomllib not available).", file=sys.stderr)
    sys.exit(2)


DISC_AUDIO = "audio_cd"
DISC_DVD_VIDEO = "dvd_video"
DISC_DATA = "data_disc"
DISC_NONE = "no_disc"


@dataclass
class Config:
    music_mp3: Path
    music_flac: Path
    dvd_video: Path
    data: Path
    staging: Path
    index_db: Path
    audio_device: str
    dvd_device: str
    auto_eject: bool
    io_timeout_sec: int
    io_retries: int
    audio_rip_timeout_sec: int
    dvd_rip_timeout_sec: int
    audio_metadata_sources: str
    audio_lookup_methods: str
    audio_fallback_no_lookup: bool
    audio_metadata_timeout_sec: int
    audio_direct_fallback: bool
    audio_backend: str
    audio_flac_only: bool
    audio_prompt_unknown: bool
    audio_retry_failed_tracks_prompt: bool
    audio_track_rip_timeout_sec: int
    audio_cleanup_staging: bool
    audio_beets_import: bool
    audio_beets_cmd: str
    audio_beets_timeout_sec: int
    audio_beets_live_output: bool
    audio_cddb_server: str
    audio_cddb_timeout_sec: int
    audio_discogs_enabled: bool
    audio_discogs_token: str
    audio_discogs_user_agent: str
    audio_discogs_timeout_sec: int
    audio_prompt_timeout_sec: int
    audio_discogs_prefetch_limit: int
    post_run_chown_user: str
    post_run_chown_from_sudo: bool
    wait_for_media: bool
    media_poll_sec: int
    mount_wait_sec: int


class ArchiveError(RuntimeError):
    pass


def run(
    cmd: list[str],
    check: bool = True,
    capture: bool = True,
    timeout: Optional[int] = None,
    env: Optional[dict[str, str]] = None,
    cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        capture_output=capture,
        timeout=timeout,
        env=env,
        cwd=str(cwd) if cwd else None,
    )


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def resolve_chown_target(cfg: Config) -> tuple[Optional[int], Optional[int], str]:
    spec = cfg.post_run_chown_user.strip()
    if spec:
        user_part, group_part = (spec.split(":", 1) + [""])[:2] if ":" in spec else (spec, "")
        uid: Optional[int] = None
        gid: Optional[int] = None
        if user_part:
            uid = pwd.getpwnam(user_part).pw_uid
            if not group_part:
                gid = pwd.getpwnam(user_part).pw_gid
        if group_part:
            import grp  # local import to avoid unnecessary dependency at startup

            gid = grp.getgrnam(group_part).gr_gid
        return uid, gid, spec

    if cfg.post_run_chown_from_sudo:
        sudo_user = os.environ.get("SUDO_USER", "").strip()
        if sudo_user:
            pw = pwd.getpwnam(sudo_user)
            return pw.pw_uid, pw.pw_gid, f"{sudo_user}:{pw.pw_gid}"
    return None, None, ""


def apply_ownership(path: Path, uid: Optional[int], gid: Optional[int], recursive: bool) -> Optional[str]:
    if uid is None and gid is None:
        return None
    try:
        if recursive and path.is_dir():
            for root, dirs, files in os.walk(path):
                root_p = Path(root)
                os.chown(root_p, uid if uid is not None else -1, gid if gid is not None else -1)
                for d in dirs:
                    p = root_p / d
                    os.chown(p, uid if uid is not None else -1, gid if gid is not None else -1)
                for f in files:
                    p = root_p / f
                    os.chown(p, uid if uid is not None else -1, gid if gid is not None else -1)
        else:
            if path.exists():
                os.chown(path, uid if uid is not None else -1, gid if gid is not None else -1)
    except Exception as e:
        return str(e)
    return None


def remove_if_empty(path: Path) -> None:
    try:
        if path.exists() and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except Exception:
        pass


def prune_empty_dirs(root: Path) -> None:
    if not root.exists() or not root.is_dir():
        return
    dirs = sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True)
    for d in dirs:
        remove_if_empty(d)
    remove_if_empty(root)


def now_stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "disc"


def load_config(path: Path) -> Config:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    target = raw.get("target", {})
    tools = raw.get("tools", {})

    required_target = ["music_mp3", "music_flac", "dvd_video", "data", "staging", "index_db"]
    missing = [k for k in required_target if k not in target]
    if missing:
        raise ArchiveError(f"Missing config keys in [target]: {', '.join(missing)}")

    return Config(
        music_mp3=Path(target["music_mp3"]).expanduser(),
        music_flac=Path(target["music_flac"]).expanduser(),
        dvd_video=Path(target["dvd_video"]).expanduser(),
        data=Path(target["data"]).expanduser(),
        staging=Path(target["staging"]).expanduser(),
        index_db=Path(target["index_db"]).expanduser(),
        audio_device=tools.get("audio_device", "/dev/rdisk2"),
        dvd_device=tools.get("dvd_device", "/dev/rdisk2"),
        auto_eject=bool(tools.get("auto_eject", True)),
        io_timeout_sec=int(tools.get("io_timeout_sec", 45)),
        io_retries=int(tools.get("io_retries", 1)),
        audio_rip_timeout_sec=int(tools.get("audio_rip_timeout_sec", 5400)),
        dvd_rip_timeout_sec=int(tools.get("dvd_rip_timeout_sec", 14400)),
        audio_metadata_sources=str(tools.get("audio_metadata_sources", "cdtext,cddb,discogs,prompt")),
        audio_lookup_methods=str(tools.get("audio_lookup_methods", "cddb,cdtext")),
        audio_fallback_no_lookup=bool(tools.get("audio_fallback_no_lookup", True)),
        audio_metadata_timeout_sec=int(tools.get("audio_metadata_timeout_sec", 120)),
        audio_direct_fallback=bool(tools.get("audio_direct_fallback", False)),
        audio_backend=str(tools.get("audio_backend", "paranoia")),
        audio_flac_only=bool(tools.get("audio_flac_only", True)),
        audio_prompt_unknown=bool(tools.get("audio_prompt_unknown", True)),
        audio_retry_failed_tracks_prompt=bool(tools.get("audio_retry_failed_tracks_prompt", True)),
        audio_track_rip_timeout_sec=int(tools.get("audio_track_rip_timeout_sec", 600)),
        audio_cleanup_staging=bool(tools.get("audio_cleanup_staging", True)),
        audio_beets_import=bool(tools.get("audio_beets_import", False)),
        audio_beets_cmd=str(tools.get("audio_beets_cmd", "beet import -A {rip_root}")),
        audio_beets_timeout_sec=int(tools.get("audio_beets_timeout_sec", 600)),
        audio_beets_live_output=bool(tools.get("audio_beets_live_output", True)),
        audio_cddb_server=str(tools.get("audio_cddb_server", "gnudb.gnudb.org")),
        audio_cddb_timeout_sec=int(tools.get("audio_cddb_timeout_sec", 15)),
        audio_discogs_enabled=bool(tools.get("audio_discogs_enabled", True)),
        audio_discogs_token=str(tools.get("audio_discogs_token", "")),
        audio_discogs_user_agent=str(tools.get("audio_discogs_user_agent", "cd-archive/1.0")),
        audio_discogs_timeout_sec=int(tools.get("audio_discogs_timeout_sec", 20)),
        audio_prompt_timeout_sec=int(tools.get("audio_prompt_timeout_sec", 45)),
        audio_discogs_prefetch_limit=int(tools.get("audio_discogs_prefetch_limit", 6)),
        post_run_chown_user=str(tools.get("post_run_chown_user", "")),
        post_run_chown_from_sudo=bool(tools.get("post_run_chown_from_sudo", True)),
        wait_for_media=bool(tools.get("wait_for_media", True)),
        media_poll_sec=int(tools.get("media_poll_sec", 2)),
        mount_wait_sec=int(tools.get("mount_wait_sec", 25)),
    )


def eject_optical_tray() -> tuple[bool, str]:
    drutil = shutil.which("drutil")
    if not drutil:
        return False, "drutil not found"

    commands = [[drutil, "tray", "eject"], [drutil, "eject"]]
    for cmd in commands:
        try:
            run(cmd, check=True, capture=True)
            return True, " ".join(cmd)
        except subprocess.CalledProcessError:
            continue
    return False, "drutil eject command failed"


def init_db(db_path: Path) -> sqlite3.Connection:
    ensure_dir(db_path.parent)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            mtime REAL NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_hash_size ON files(sha256, size)")
    conn.commit()
    return conn


def write_missing_report(path: Path, title: str, items: list[str]) -> None:
    if not items:
        return
    lines = [f"# {title}", "", f"Generated: {dt.datetime.now().isoformat()}", ""]
    for item in items:
        lines.append(f"- {item}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_abcde_env(cfg: Config, notes: list[str]) -> dict[str, str]:
    env = dict(os.environ)
    if shutil.which("icedax"):
        return env
    cdda2wav = shutil.which("cdda2wav")
    if not cdda2wav:
        return env

    shim_dir = cfg.staging / "bin"
    ensure_dir(shim_dir)
    shim = shim_dir / "icedax"
    if not shim.exists():
        shim.write_text(f"#!/usr/bin/env bash\nexec \"{cdda2wav}\" \"$@\"\n", encoding="utf-8")
        shim.chmod(0o755)
    env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
    notes.append("using icedax compatibility shim -> cdda2wav")
    return env


def parse_track_count_from_cddiscid(device: str) -> int:
    out = run(["cd-discid", device], check=True, capture=True, timeout=15).stdout.strip()
    # Format: "<discid> <track_count> <offset1> ... <total_seconds>"
    parts = out.split()
    if len(parts) < 2:
        raise ArchiveError(f"Unexpected cd-discid output: {out}")
    return int(parts[1])


def parse_disc_layout_from_cddiscid(device: str) -> tuple[list[int], int]:
    out = run(["cd-discid", device], check=True, capture=True, timeout=15).stdout.strip()
    parts = out.split()
    if len(parts) < 4:
        raise ArchiveError(f"Unexpected cd-discid output: {out}")
    track_count = int(parts[1])
    offsets = [int(v) for v in parts[2 : 2 + track_count]]
    total_seconds = int(parts[2 + track_count])
    leadout = total_seconds * 75 + 150
    return offsets, leadout


def parse_cddiscid_full(device: str) -> tuple[str, int, list[int], int]:
    out = run(["cd-discid", device], check=True, capture=True, timeout=15).stdout.strip()
    parts = out.split()
    if len(parts) < 4:
        raise ArchiveError(f"Unexpected cd-discid output: {out}")
    discid = parts[0]
    track_count = int(parts[1])
    offsets = [int(v) for v in parts[2 : 2 + track_count]]
    total_seconds = int(parts[2 + track_count])
    return discid, track_count, offsets, total_seconds


def safe_name(value: str, fallback: str) -> str:
    cleaned = value.strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    return cleaned or fallback


def decode_cddb_value(v: str) -> str:
    # CDDB escape format frequently uses \n and \t sequences.
    return v.replace("\\n", "\n").replace("\\t", "\t").strip()


def prompt_cddb_choice(candidates: list[tuple[str, str, str]]) -> Optional[tuple[str, str, str]]:
    if not candidates:
        return None
    if not sys.stdin.isatty():
        return candidates[0]
    print("Multiple CDDB metadata matches found:", file=sys.stderr)
    for i, (_, _, title) in enumerate(candidates, start=1):
        print(f"  {i}. {title}", file=sys.stderr)
    ans = input(f"Select match [1-{len(candidates)}] (Enter for 1): ").strip()
    if not ans:
        return candidates[0]
    try:
        idx = int(ans)
        if 1 <= idx <= len(candidates):
            return candidates[idx - 1]
    except ValueError:
        pass
    return candidates[0]


def is_cddb_advisory_title(title: str) -> bool:
    t = title.strip().lower()
    advisory_markers = [
        "not compatible app",
        "we recommend",
        "another program",
        "gnudb.org/howto.php",
        "fre:ac",
    ]
    return any(m in t for m in advisory_markers)


def cddb_hello_value() -> str:
    return f"user {socket.gethostname()} cd-archive 1.0"


def cddb_request(cfg: Config, cmd: str, hello: str) -> str:
    params = urllib.parse.urlencode({"cmd": cmd, "hello": hello, "proto": 6})
    url = f"http://{cfg.audio_cddb_server}/~cddb/cddb.cgi?{params}"
    with urllib.request.urlopen(url, timeout=cfg.audio_cddb_timeout_sec) as resp:
        return resp.read().decode("latin-1", errors="replace")


def valid_cddb_candidate(cat: str, discid_value: str, title: str) -> bool:
    valid_categories = {
        "blues",
        "classical",
        "country",
        "data",
        "folk",
        "jazz",
        "misc",
        "newage",
        "reggae",
        "rock",
        "soundtrack",
    }
    cat_l = cat.strip().lower()
    discid_s = discid_value.strip().lower()
    if cat_l not in valid_categories:
        return False
    if not re.fullmatch(r"[0-9a-f]{8}", discid_s):
        return False
    if is_cddb_advisory_title(title):
        return False
    return True


def cddb_read_entry(cfg: Config, cat: str, discid_read: str, hello: str) -> tuple[Optional[str], Optional[str], dict[int, str], list[str]]:
    notes: list[str] = []
    track_titles: dict[int, str] = {}
    cmd_read = f"cddb read {cat} {discid_read}"
    read_body = cddb_request(cfg, cmd_read, hello)
    read_lines = read_body.splitlines()
    if not read_lines:
        notes.append("CDDB read returned empty response")
        return None, None, track_titles, notes
    read_first = read_lines[0].strip()
    read_code = int(read_first.split()[0]) if read_first and read_first.split() else 0
    if read_code not in {210, 215}:
        notes.append(f"CDDB read failed ({read_first})")
        return None, None, track_titles, notes

    album_artist: Optional[str] = None
    album_title: Optional[str] = None
    for line in read_lines[1:]:
        if not line or line == ".":
            break
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = decode_cddb_value(val)
        if key == "DTITLE":
            if " / " in val:
                artist, title = val.split(" / ", 1)
                album_artist = artist.strip() or None
                album_title = title.strip() or None
            else:
                album_title = val.strip() or None
        elif key.startswith("TTITLE"):
            m = re.match(r"TTITLE(\d+)$", key)
            if m:
                idx = int(m.group(1)) + 1
                track_titles[idx] = val

    notes.append("metadata source: CDDB")
    return album_artist, album_title, track_titles, notes


def cddb_web_search_candidates(cfg: Config, query: str) -> list[tuple[str, str, str]]:
    q = query.strip()
    if not q:
        return []
    hosts = [cfg.audio_cddb_server]
    if cfg.audio_cddb_server.startswith("gnudb."):
        hosts.append("gnudb.org")
    if "gnudb.org" not in hosts:
        hosts.append("gnudb.org")

    candidates: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for host in hosts:
        urls = [
            f"https://{host}/search.php?words={urllib.parse.quote_plus(q)}",
            f"http://{host}/search.php?words={urllib.parse.quote_plus(q)}",
            f"https://{host}/?words={urllib.parse.quote_plus(q)}",
            f"http://{host}/?words={urllib.parse.quote_plus(q)}",
        ]
        for url in urls:
            try:
                with urllib.request.urlopen(url, timeout=cfg.audio_cddb_timeout_sec) as resp:
                    body = resp.read().decode("latin-1", errors="replace")
            except Exception:
                continue
            # Try to parse patterns like: "rock 1a2b3c4d Artist / Album"
            for m in re.finditer(r"\b([a-z]+)\s+([0-9a-f]{8})\s+([^<\n\r]+)", body, flags=re.IGNORECASE):
                cat, discid_value, title = m.group(1), m.group(2), m.group(3).strip()
                if valid_cddb_candidate(cat, discid_value, title):
                    key = (cat.lower(), discid_value.lower(), title)
                    if key not in seen:
                        seen.add(key)
                        candidates.append(key)
            # Parse links like /cd/rock/1a2b3c4d
            for m in re.finditer(r"/cd/([a-z]+)/([0-9a-f]{8})", body, flags=re.IGNORECASE):
                cat, discid_value = m.group(1), m.group(2)
                if valid_cddb_candidate(cat, discid_value, q):
                    key = (cat.lower(), discid_value.lower(), q)
                    if key not in seen:
                        seen.add(key)
                        candidates.append(key)
            if candidates:
                return candidates
    return candidates


def lookup_cddb_metadata(cfg: Config, search_hint: Optional[str] = None) -> tuple[Optional[str], Optional[str], dict[int, str], list[str]]:
    notes: list[str] = []
    track_titles: dict[int, str] = {}
    hello = cddb_hello_value()

    candidates: list[tuple[str, str, str]] = []
    used_disc_query = False
    if shutil.which("cd-discid"):
        try:
            discid, track_count, offsets, total_seconds = parse_cddiscid_full(cfg.audio_device)
            used_disc_query = True
            cmd_query = f"cddb query {discid} {track_count} {' '.join(str(x) for x in offsets)} {total_seconds}"
            body = cddb_request(cfg, cmd_query, hello)
            lines = body.splitlines()
            if lines:
                first = lines[0].strip()
                code = int(first.split()[0]) if first and first.split() else 0
                if code == 200:
                    parts = first.split(maxsplit=3)
                    if len(parts) >= 4 and valid_cddb_candidate(parts[1], parts[2], parts[3]):
                        candidates.append((parts[1].lower(), parts[2].lower(), parts[3].strip()))
                elif code in {210, 211}:
                    for line in lines[1:]:
                        line = line.strip()
                        if not line or line == ".":
                            break
                        p = line.split(maxsplit=2)
                        if len(p) == 3 and valid_cddb_candidate(p[0], p[1], p[2]):
                            candidates.append((p[0].lower(), p[1].lower(), p[2].strip()))
                elif code in {202, 401, 402, 403, 409}:
                    notes.append(f"CDDB no match or service issue ({first})")
                else:
                    notes.append(f"CDDB unexpected query response: {first}")
        except Exception as e:
            notes.append(f"CDDB disc query failed: {e}")
    else:
        notes.append("CDDB disc query skipped: cd-discid not found")

    if not candidates and search_hint:
        notes.append(f"CDDB text search query: {search_hint}")
        candidates = cddb_web_search_candidates(cfg, search_hint)
        if candidates:
            notes.append("CDDB text search produced candidate(s)")
        else:
            notes.append("CDDB text search returned no candidates")

    if not candidates:
        if used_disc_query:
            notes.append("CDDB query returned no valid candidates")
        return None, None, track_titles, notes

    choice = prompt_cddb_choice(candidates)
    if not choice:
        notes.append("CDDB selection cancelled")
        return None, None, track_titles, notes
    cat, discid_read, _ = choice
    album_artist, album_title, tracks, read_notes = cddb_read_entry(cfg, cat, discid_read, hello)
    notes.extend(read_notes)
    track_titles.update(tracks)
    return album_artist, album_title, track_titles, notes


def discogs_headers(cfg: Config) -> dict[str, str]:
    headers = {"User-Agent": cfg.audio_discogs_user_agent}
    if cfg.audio_discogs_token:
        headers["Authorization"] = f"Discogs token={cfg.audio_discogs_token}"
    return headers


def discogs_get_json(cfg: Config, url: str) -> dict:
    req = urllib.request.Request(url, headers=discogs_headers(cfg))
    with urllib.request.urlopen(req, timeout=cfg.audio_discogs_timeout_sec) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body)


def download_cover_image(url: str, out_dir: Path, user_agent: str, timeout_sec: int) -> Optional[Path]:
    if not url:
        return None
    ensure_dir(out_dir)
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = resp.read()
        ctype = str(resp.headers.get("Content-Type", "")).lower()
    out_jpg = out_dir / "cover.jpg"
    # Already JPEG-like: store directly as cover.jpg.
    if "jpeg" in ctype or "jpg" in ctype:
        out_jpg.write_bytes(data)
        return out_jpg

    suffix = ".img"
    if "png" in ctype:
        suffix = ".png"
    elif "webp" in ctype:
        suffix = ".webp"
    elif "gif" in ctype:
        suffix = ".gif"
    tmp_src = out_dir / f"cover-source{suffix}"
    tmp_src.write_bytes(data)

    # Default conversion path on macOS.
    sips = shutil.which("sips")
    if sips:
        try:
            run([sips, "-s", "format", "jpeg", str(tmp_src), "--out", str(out_jpg)], check=True, capture=True, timeout=60)
            try:
                tmp_src.unlink()
            except Exception:
                pass
            return out_jpg
        except Exception:
            pass

    # Fallback conversion path when available.
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp_src), str(out_jpg)], check=True, capture=True, timeout=120)
            try:
                tmp_src.unlink()
            except Exception:
                pass
            return out_jpg
        except Exception:
            pass

    # Last resort: keep original bytes with source extension.
    return tmp_src


def discogs_search_candidates(cfg: Config, query: str) -> list[dict]:
    q = query.strip()
    if not q:
        return []
    params = {"q": q, "type": "master,release", "per_page": 20}
    if cfg.audio_discogs_token:
        params["token"] = cfg.audio_discogs_token
    url = "https://api.discogs.com/database/search?" + urllib.parse.urlencode(params)
    data = discogs_get_json(cfg, url)
    results = data.get("results", [])
    candidates: list[dict] = []
    for r in results:
        rtype = str(r.get("type", "")).lower()
        if rtype not in {"master", "release"}:
            continue
        rid = r.get("master_id") if rtype == "master" else r.get("id")
        if not rid:
            continue
        title = str(r.get("title", "")).strip() or "(untitled)"
        year = str(r.get("year", "")).strip()
        labels = r.get("label") or []
        label = labels[0] if labels else ""
        candidates.append(
            {
                "type": rtype,
                "id": int(rid),
                "title": title,
                "year": year,
                "label": label,
            }
        )
    return candidates


def prompt_discogs_choice(candidates: list[dict], expected_tracks: Optional[int] = None) -> Optional[dict]:
    if not candidates:
        return None
    if not sys.stdin.isatty():
        return candidates[0]
    print("Discogs matches:", file=sys.stderr)
    for i, c in enumerate(candidates, start=1):
        yr = f" ({c['year']})" if c.get("year") else ""
        lbl = f" [{c['label']}]" if c.get("label") else ""
        tc = c.get("track_count")
        tc_text = f" tracks={tc}" if isinstance(tc, int) and tc > 0 else ""
        exp = f" expected={expected_tracks}" if expected_tracks else ""
        print(f"  {i}. {c['title']}{yr}{lbl}{tc_text}{exp} <{c['type']}:{c['id']}>", file=sys.stderr)
    ans = input(f"Select Discogs match [1-{len(candidates)}] (Enter for 1): ").strip()
    if not ans:
        return candidates[0]
    try:
        idx = int(ans)
        if 1 <= idx <= len(candidates):
            return candidates[idx - 1]
    except ValueError:
        pass
    return candidates[0]


def parse_discogs_track_index(position: str, seq: int) -> int:
    p = (position or "").strip()
    if not p:
        return seq
    m_num = re.match(r"^(\d{1,3})$", p)
    if m_num:
        return int(m_num.group(1))
    m_suffix = re.search(r"(\d{1,3})$", p)
    if m_suffix:
        return int(m_suffix.group(1))
    return seq


def split_discogs_title(title: str) -> tuple[Optional[str], Optional[str]]:
    t = title.strip()
    if " - " in t:
        a, b = t.split(" - ", 1)
        return (a.strip() or None, b.strip() or None)
    return (None, t or None)


def fetch_discogs_detail(cfg: Config, dtype: str, did: int) -> dict:
    if dtype == "master":
        detail = discogs_get_json(cfg, f"https://api.discogs.com/masters/{did}")
        # Master entries may miss complete tracklist/cover details; enrich from main release.
        main_rel = detail.get("main_release")
        if main_rel:
            try:
                rel_detail = discogs_get_json(cfg, f"https://api.discogs.com/releases/{int(main_rel)}")
                if isinstance(rel_detail, dict):
                    if not detail.get("tracklist") and rel_detail.get("tracklist"):
                        detail["tracklist"] = rel_detail.get("tracklist")
                    if not detail.get("images") and rel_detail.get("images"):
                        detail["images"] = rel_detail.get("images")
                    if not detail.get("artists") and rel_detail.get("artists"):
                        detail["artists"] = rel_detail.get("artists")
            except Exception:
                pass
        return detail
    return discogs_get_json(cfg, f"https://api.discogs.com/releases/{did}")


def extract_discogs_metadata_from_detail(choice: dict, detail: dict) -> tuple[Optional[str], Optional[str], dict[int, str], Optional[str], list[str]]:
    notes: list[str] = []
    artist = None
    album = None
    title_field = str(detail.get("title", "")).strip()
    if title_field:
        _, album_guess = split_discogs_title(title_field)
        album = album_guess or album
    artists = detail.get("artists") or []
    if artists and isinstance(artists, list):
        primary = artists[0]
        if isinstance(primary, dict):
            artist = str(primary.get("name", "")).strip() or None
    if not artist or not album:
        c_artist, c_album = split_discogs_title(str(choice.get("title", "")))
        artist = artist or c_artist
        album = album or c_album

    track_titles: dict[int, str] = {}
    tracklist = detail.get("tracklist") or []
    seq = 1
    for t in tracklist:
        if not isinstance(t, dict):
            continue
        ttype = str(t.get("type_", "track")).lower()
        if ttype not in {"track", ""}:
            continue
        ttitle = str(t.get("title", "")).strip()
        if not ttitle:
            continue
        pos = str(t.get("position", "")).strip()
        idx = parse_discogs_track_index(pos, seq)
        track_titles[idx] = ttitle
        seq += 1

    cover_url: Optional[str] = None
    images = detail.get("images") or []
    if isinstance(images, list):
        primary = None
        for im in images:
            if isinstance(im, dict) and str(im.get("type", "")).lower() == "primary":
                primary = im
                break
        use_img = primary or (images[0] if images and isinstance(images[0], dict) else None)
        if isinstance(use_img, dict):
            cover_url = str(use_img.get("uri", "")).strip() or str(use_img.get("uri150", "")).strip() or None

    dtype = choice["type"]
    did = int(choice["id"])
    notes.append(f"metadata source: Discogs ({dtype}:{did})")
    return artist, album, track_titles, cover_url, notes


def lookup_discogs_metadata(
    cfg: Config, query: str, expected_tracks: Optional[int] = None
) -> tuple[Optional[str], Optional[str], dict[int, str], Optional[str], list[str]]:
    notes: list[str] = []
    if not cfg.audio_discogs_enabled:
        notes.append("Discogs disabled by config")
        return None, None, {}, None, notes
    candidates = discogs_search_candidates(cfg, query)
    if not candidates:
        notes.append("Discogs search returned no matches")
        return None, None, {}, None, notes
    # Prefetch limited candidate details so user can choose an entry with real tracklist.
    prefetch = min(len(candidates), max(0, cfg.audio_discogs_prefetch_limit))
    for i in range(prefetch):
        c = candidates[i]
        try:
            d = fetch_discogs_detail(cfg, c["type"], int(c["id"]))
            _, _, tt, _, _ = extract_discogs_metadata_from_detail(c, d)
            c["track_count"] = len(tt)
        except Exception:
            c["track_count"] = 0
    if expected_tracks:
        candidates.sort(
            key=lambda c: (
                0 if c.get("track_count", 0) == expected_tracks else 1,
                abs(c.get("track_count", 0) - expected_tracks),
                -c.get("track_count", 0),
            )
        )
    else:
        candidates.sort(key=lambda c: -c.get("track_count", 0))

    pool = list(candidates)
    while pool:
        choice = prompt_discogs_choice(pool, expected_tracks=expected_tracks)
        if not choice:
            notes.append("Discogs selection cancelled")
            return None, None, {}, None, notes
        dtype = choice["type"]
        did = int(choice["id"])
        detail = fetch_discogs_detail(cfg, dtype, did)
        artist, album, track_titles, cover_url, pick_notes = extract_discogs_metadata_from_detail(choice, detail)
        notes.extend(pick_notes)
        if expected_tracks and len(track_titles) < max(1, expected_tracks // 2) and sys.stdin.isatty():
            print(
                f"Selected entry has only {len(track_titles)} track titles for expected {expected_tracks}.",
                file=sys.stderr,
            )
            retry = input("Choose another Discogs result? [Y/n]: ").strip().lower()
            if retry not in {"n", "no"}:
                pool = [c for c in pool if not (c["type"] == dtype and int(c["id"]) == did)]
                if not pool:
                    return artist, album, track_titles, cover_url, notes
                continue
        return artist, album, track_titles, cover_url, notes

    notes.append("Discogs candidate pool exhausted")
    return None, None, {}, None, notes


def parse_track_count_from_cdparanoia_q(output_text: str) -> int:
    tracks: set[int] = set()
    for line in output_text.splitlines():
        m = re.match(r"^\s*(\d+)\.\s", line)
        if m:
            tracks.add(int(m.group(1)))
    if not tracks:
        raise ArchiveError("Unable to parse track count from cdparanoia/cd-paranoia -Q output")
    return max(tracks)


def read_cdtext_metadata(track_count: int) -> tuple[str, str, dict[int, str], list[str]]:
    notes: list[str] = []
    track_titles: dict[int, str] = {}
    album_artist = "Unknown Artist"
    album_title = "Unknown Album"

    drutil = shutil.which("drutil")
    if not drutil:
        notes.append("drutil not found; CD-Text unavailable")
        return album_artist, album_title, track_titles, notes

    try:
        raw = run([drutil, "cdtext"], check=False, capture=True, timeout=20).stdout
    except Exception as e:
        notes.append(f"CD-Text query failed: {e}")
        return album_artist, album_title, track_titles, notes

    if not raw.strip():
        notes.append("CD-Text empty or not present on disc")
        return album_artist, album_title, track_titles, notes

    current_track: Optional[int] = None
    current_track_has_title = False
    for original in raw.splitlines():
        line = original.strip()
        if not line:
            continue
        m_track = re.search(r"\btrack\b\D*(\d{1,2})", line, flags=re.IGNORECASE)
        if m_track:
            current_track = int(m_track.group(1))
            current_track_has_title = False
            continue

        m_keyval = re.match(r"^(title|performer|artist)\s*[:=]\s*(.+)$", line, flags=re.IGNORECASE)
        if not m_keyval:
            continue
        key = m_keyval.group(1).lower()
        value = m_keyval.group(2).strip().strip('"')
        if not value:
            continue
        if current_track and 1 <= current_track <= track_count:
            if key == "title":
                track_titles[current_track] = value
                current_track_has_title = True
            elif key in {"performer", "artist"} and not current_track_has_title:
                # Keep performer only as very weak fallback when no title exists.
                track_titles.setdefault(current_track, value)
            continue

        if key in {"performer", "artist"} and album_artist == "Unknown Artist":
            album_artist = value
        elif key == "title" and album_title == "Unknown Album":
            album_title = value

    if album_artist == "Unknown Artist" and album_title == "Unknown Album" and not track_titles:
        notes.append("CD-Text present but no parseable metadata")
    else:
        notes.append("metadata source: CD-Text")
    return album_artist, album_title, track_titles, notes


def prompt_for_audio_metadata(
    cfg: Config,
    album_artist: str,
    album_title: str,
    track_titles: dict[int, str],
    track_count: int,
) -> tuple[str, str, dict[int, str]]:
    unknown = (
        album_artist.strip().lower() == "unknown artist"
        or album_title.strip().lower() == "unknown album"
    )
    if not (cfg.audio_prompt_unknown and unknown and sys.stdin.isatty()):
        return album_artist, album_title, track_titles

    print("Metadata unresolved. Enter album metadata (press Enter to keep defaults).", file=sys.stderr)
    artist_in = input(f"Album artist [{album_artist}]: ").strip()
    title_in = input(f"Album title [{album_title}]: ").strip()
    if artist_in:
        album_artist = artist_in
    if title_in:
        album_title = title_in

    if not track_titles:
        print("Track titles not resolved. You can keep generic names.", file=sys.stderr)
        customize = input("Enter custom track titles now? [y/N]: ").strip().lower() in {"y", "yes"}
        if customize:
            for idx in range(1, track_count + 1):
                t = input(f"Track {idx:02d} title [Track {idx:02d}]: ").strip()
                if t:
                    track_titles[idx] = t
    return album_artist, album_title, track_titles


def prompt_for_search_hint(default_hint: str = "", timeout_sec: int = 45) -> str:
    if not sys.stdin.isatty():
        return default_hint
    prompt = f"Metadata search text [{default_hint}] (auto in {timeout_sec}s): " if default_hint else f"Metadata search text (auto in {timeout_sec}s): "
    print(prompt, end="", flush=True)
    try:
        ready, _, _ = select.select([sys.stdin], [], [], max(1, timeout_sec))
        if not ready:
            print("")
            return default_hint
        val = sys.stdin.readline().strip()
        return val or default_hint
    except Exception:
        return default_hint


def parse_tracknum(value: str) -> Optional[int]:
    if not value:
        return None
    m = re.match(r"^\s*(\d{1,2})", value)
    if not m:
        return None
    return int(m.group(1))


def read_flac_tag_value(metaflac_bin: Optional[str], flac_file: Path, tag_name: str) -> str:
    if not metaflac_bin:
        return ""
    try:
        out = run(
            [metaflac_bin, f"--show-tag={tag_name}", str(flac_file)],
            check=False,
            capture=True,
            timeout=15,
        ).stdout
    except Exception:
        return ""
    last_val = ""
    for line in out.splitlines():
        if "=" in line:
            _, val = line.split("=", 1)
            last_val = val.strip()
    return last_val


def enrich_metadata_from_flacs(
    album_artist: str,
    album_title: str,
    track_titles: dict[int, str],
    album_dir: Path,
    metaflac_bin: Optional[str],
) -> tuple[str, str, dict[int, str]]:
    merged_titles = dict(track_titles)
    if not album_dir.exists():
        return album_artist, album_title, merged_titles
    for f in sorted(album_dir.glob("*.flac")):
        tag_artist = read_flac_tag_value(metaflac_bin, f, "ARTIST")
        tag_album = read_flac_tag_value(metaflac_bin, f, "ALBUM")
        tag_title = read_flac_tag_value(metaflac_bin, f, "TITLE")
        tag_track = read_flac_tag_value(metaflac_bin, f, "TRACKNUMBER")
        if (not album_artist or album_artist == "Unknown Artist") and tag_artist:
            album_artist = tag_artist
        if (not album_title or album_title == "Unknown Album") and tag_album:
            album_title = tag_album
        tnum = parse_tracknum(tag_track)
        if tnum and tag_title and tnum not in merged_titles:
            merged_titles[tnum] = tag_title
    return album_artist or "Unknown Artist", album_title or "Unknown Album", merged_titles


def make_unique_path(path: Path, current: Optional[Path] = None) -> Path:
    if not path.exists() or (current and path == current):
        return path
    stem = path.stem
    suffix = path.suffix
    idx = 1
    while True:
        cand = path.with_name(f"{stem}.nameconflict-{idx}{suffix}")
        if not cand.exists() or (current and cand == current):
            return cand
        idx += 1


def normalize_audio_tree(
    rip_root: Path,
    album_dir: Path,
    album_artist: str,
    album_title: str,
    track_titles: dict[int, str],
    metaflac_bin: Optional[str],
) -> Path:
    if not album_dir.exists():
        return album_dir
    flacs = sorted(album_dir.glob("*.flac"))
    seq = 1
    for f in flacs:
        raw_track = read_flac_tag_value(metaflac_bin, f, "TRACKNUMBER")
        track_no = parse_tracknum(raw_track)
        if track_no is None:
            m = re.match(r"^(\d{1,2})\s*-", f.name)
            track_no = int(m.group(1)) if m else seq
        title = track_titles.get(track_no) or read_flac_tag_value(metaflac_bin, f, "TITLE") or f"Track {track_no:02d}"
        if metaflac_bin:
            tag_cmd = [
                metaflac_bin,
                "--remove-tag=ARTIST",
                "--remove-tag=ALBUM",
                "--remove-tag=TITLE",
                "--remove-tag=TRACKNUMBER",
                f"--set-tag=ARTIST={album_artist}",
                f"--set-tag=ALBUM={album_title}",
                f"--set-tag=TITLE={title}",
                f"--set-tag=TRACKNUMBER={track_no:02d}",
                str(f),
            ]
            run(tag_cmd, check=False, capture=True, timeout=30)
        target_name = f"{track_no:02d} - {safe_name(title, f'Track {track_no:02d}')}.flac"
        target_path = make_unique_path(album_dir / target_name, current=f)
        if target_path != f:
            f.rename(target_path)
        seq += 1

    new_album_name = f"{safe_name(album_artist, 'Unknown Artist')} - {safe_name(album_title, 'Unknown Album')}"
    desired_dir = rip_root / new_album_name
    if desired_dir == album_dir:
        return album_dir
    desired_dir = make_unique_path(desired_dir)
    album_dir.rename(desired_dir)
    return desired_dir


def run_beets_enrich(cfg: Config, rip_root: Path, notes: list[str]) -> None:
    if not cfg.audio_beets_import:
        return
    cmd_text = cfg.audio_beets_cmd.strip()
    if not cmd_text:
        notes.append("beets enrich skipped: audio_beets_cmd is empty")
        return
    parts = shlex.split(cmd_text)
    if "{rip_root}" in cmd_text:
        rendered = cmd_text.replace("{rip_root}", str(rip_root))
        cmd = shlex.split(rendered)
    else:
        cmd = parts + [str(rip_root)]
    started = time.time()
    notes.append(f"beets enrich start: {' '.join(cmd)}")
    if "import" in cmd and "-A" not in cmd:
        notes.append("beets warning: command may be interactive (missing -A)")
    try:
        proc = run(
            cmd,
            check=False,
            capture=not cfg.audio_beets_live_output,
            timeout=max(30, cfg.audio_beets_timeout_sec),
        )
        elapsed = int(time.time() - started)
        if proc.returncode == 0:
            notes.append(f"beets enrich ok ({elapsed}s)")
        else:
            notes.append(f"beets enrich failed ({proc.returncode}, {elapsed}s): {' '.join(cmd)}")
            if not cfg.audio_beets_live_output:
                stderr = (proc.stderr or "").strip()
                if stderr:
                    notes.append(f"beets stderr: {stderr[:400]}")
    except subprocess.TimeoutExpired:
        elapsed = int(time.time() - started)
        notes.append(f"beets enrich timeout after {elapsed}s; continuing")
    except Exception as e:
        notes.append(f"beets enrich error: {e}")


def discover_optical_device_candidates(configured_device: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def add(dev: str) -> None:
        d = dev.strip()
        if not d:
            return
        if not d.startswith("/dev/"):
            d = f"/dev/{d}"
        if d not in seen:
            seen.add(d)
            candidates.append(d)

    add(configured_device)
    if configured_device.startswith("/dev/rdisk"):
        add(configured_device.replace("/dev/rdisk", "/dev/disk", 1))
    elif configured_device.startswith("/dev/disk"):
        add(configured_device.replace("/dev/disk", "/dev/rdisk", 1))

    # Try to discover current optical media BSD names and map to whole-disk nodes.
    for cls in ["IOCDMedia", "IODVDMedia", "IOBDMedia"]:
        try:
            out = run(["ioreg", "-r", "-c", cls, "-l"], check=True, capture=True, timeout=10).stdout
        except Exception:
            continue
        for m in re.finditer(r'"BSD Name"\s*=\s*"([^"]+)"', out):
            bsd = m.group(1)
            base = re.sub(r"s\d+$", "", bsd)
            add(f"/dev/{base}")
            add(f"/dev/r{base}")

    return candidates


def run_audio_rip_paranoia(cfg: Config, disc_label: str, dry_run: bool = False) -> tuple[Path, list[str], list[str]]:
    rip_root = cfg.staging / "audio" / f"{now_stamp()}-{slugify(disc_label)}"
    wav_root = cfg.staging / "audio-wav" / f"{now_stamp()}-{slugify(disc_label)}"
    if not dry_run:
        ensure_dir(rip_root)
        ensure_dir(wav_root)
    progress_log = rip_root / "rip-progress.log"

    def log_progress(message: str) -> None:
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {message}"
        print(line, file=sys.stderr, flush=True)
        if not dry_run:
            try:
                with progress_log.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    paranoia = shutil.which("cd-paranoia") or shutil.which("cdparanoia")
    flac_bin = shutil.which("flac")
    metaflac_bin = shutil.which("metaflac")
    if not paranoia:
        raise ArchiveError("Missing cdparanoia backend. Install libcdio/cdparanoia and ensure cd-paranoia or cdparanoia is in PATH.")
    if not flac_bin:
        raise ArchiveError("Missing flac encoder. Install with: brew install flac")

    if dry_run:
        print(f"[dry-run] {paranoia} -d {cfg.audio_device} -Q")
        return rip_root, [], ["dry-run: paranoia backend"]

    notes: list[str] = []
    toc = None
    active_audio_device: Optional[str] = None
    last_probe_err = ""
    for cand in discover_optical_device_candidates(cfg.audio_device):
        log_progress(f"audio: reading disc TOC from {cand}")
        try:
            toc = run([paranoia, "-d", cand, "-Q"], check=True, capture=True, timeout=30)
            active_audio_device = cand
            if cand != cfg.audio_device:
                notes.append(f"audio device fallback used: {cand}")
            break
        except subprocess.CalledProcessError as e:
            last_probe_err = f"{e.stdout or ''}\n{e.stderr or ''}".strip()
            lowered = last_probe_err.lower()
            if "permission denied" in lowered:
                notes.append(f"device permission denied: {cand}")
            elif "came up empty" in lowered:
                notes.append(f"no optical media class for device: {cand}")
            else:
                notes.append(f"device probe failed: {cand}")

    # Final fallback: allow cdparanoia/libcdio to auto-pick device.
    if toc is None:
        log_progress("audio: reading disc TOC with auto device selection")
        try:
            toc = run([paranoia, "-Q"], check=True, capture=True, timeout=30)
            notes.append("audio device auto-selection used")
        except subprocess.CalledProcessError as e:
            last_probe_err = f"{e.stdout or ''}\n{e.stderr or ''}".strip()
            raise ArchiveError(
                "Cannot access optical device for audio rip. "
                f"Configured device: {cfg.audio_device}. "
                "Tried configured path, rdisk/disk variants, ioreg-discovered devices, and auto selection. "
                f"Last backend output: {last_probe_err}"
            ) from e

    assert toc is not None
    track_count = parse_track_count_from_cdparanoia_q(f"{toc.stdout}\n{toc.stderr}")
    log_progress(f"audio: detected {track_count} track(s)")
    sources = [s.strip().lower() for s in cfg.audio_metadata_sources.split(",") if s.strip()]
    prompt_requested = "prompt" in sources
    album_artist = "Unknown Artist"
    album_title = "Unknown Album"
    track_titles: dict[int, str] = {}

    if "cdtext" in sources:
        log_progress("audio: metadata lookup via CD-Text")
        ct_artist, ct_title, ct_tracks, ct_notes = read_cdtext_metadata(track_count)
        notes.extend(ct_notes)
        if ct_artist and ct_artist != "Unknown Artist":
            album_artist = ct_artist
        if ct_title and ct_title != "Unknown Album":
            album_title = ct_title
        track_titles.update(ct_tracks)

    needs_more_meta = (
        album_artist == "Unknown Artist" or album_title == "Unknown Album" or len(track_titles) < track_count
    )
    if needs_more_meta and "cddb" in sources:
        log_progress("audio: metadata lookup via CDDB/GnuDB")
        search_hint = ""
        if disc_label and disc_label.lower() not in {"optical-disc", "audio-cd", "unknown"}:
            search_hint = disc_label
        elif album_title != "Unknown Album":
            search_hint = album_title
        try:
            cb_artist, cb_title, cb_tracks, cb_notes = lookup_cddb_metadata(cfg, search_hint=search_hint or None)
            notes.extend(cb_notes)
            if cb_artist:
                album_artist = cb_artist
            if cb_title:
                album_title = cb_title
            for k, v in cb_tracks.items():
                track_titles.setdefault(k, v)
        except Exception as e:
            notes.append(f"CDDB lookup failed: {e}")
            log_progress(f"audio: CDDB lookup failed ({e})")

    notes.append("audio backend: paranoia")
    album_dir = rip_root / f"{safe_name(album_artist, 'Unknown Artist')} - {safe_name(album_title, 'Unknown Album')}"
    ensure_dir(album_dir)
    log_progress(f"audio: ripping to staging folder {album_dir}")

    failed_by_track: dict[int, str] = {}

    def rip_track(idx: int) -> tuple[bool, str]:
        wav_path = wav_root / f"track-{idx:02d}.wav"
        flac_title = track_titles.get(idx, f"Track {idx:02d}")
        flac_path = album_dir / f"{idx:02d} - {safe_name(flac_title, f'Track {idx:02d}')}.flac"
        try:
            log_progress(f"audio: track {idx:02d}/{track_count} read start")
            read_cmd = [paranoia]
            if active_audio_device:
                read_cmd += ["-d", active_audio_device]
            read_cmd += [str(idx), str(wav_path)]
            run(
                read_cmd,
                check=True,
                capture=True,
                timeout=max(120, cfg.audio_track_rip_timeout_sec),
            )
            log_progress(f"audio: track {idx:02d}/{track_count} encode FLAC")
            run([flac_bin, "-f", "-8", "-o", str(flac_path), str(wav_path)], check=True, capture=True, timeout=1200)
            if metaflac_bin:
                tag_cmd = [
                    metaflac_bin,
                    f"--set-tag=ARTIST={album_artist}",
                    f"--set-tag=ALBUM={album_title}",
                    f"--set-tag=TITLE={flac_title}",
                    f"--set-tag=TRACKNUMBER={idx:02d}",
                    str(flac_path),
                ]
                run(tag_cmd, check=False, capture=True, timeout=30)
            log_progress(f"audio: track {idx:02d}/{track_count} done")
            return True, ""
        except Exception as e:
            log_progress(f"audio: track {idx:02d}/{track_count} failed ({e})")
            return False, str(e)
        finally:
            try:
                if wav_path.exists():
                    wav_path.unlink()
            except Exception:
                pass

    for idx in range(1, track_count + 1):
        ok, err = rip_track(idx)
        if not ok:
            failed_by_track[idx] = err

    if failed_by_track and cfg.audio_retry_failed_tracks_prompt and sys.stdin.isatty():
        print("", file=sys.stderr)
        print("Some tracks failed. Optional retry pass is available.", file=sys.stderr)
        retry = input("Retry failed tracks one-by-one? [y/N]: ").strip().lower() in {"y", "yes"}
        if retry:
            for idx in sorted(list(failed_by_track.keys())):
                ans = input(f"Retry Track {idx:02d}? [Y/n]: ").strip().lower()
                if ans in {"n", "no"}:
                    continue
                ok, err = rip_track(idx)
                if ok:
                    notes.append(f"retry recovered Track {idx:02d}")
                    log_progress(f"audio: retry recovered track {idx:02d}")
                    del failed_by_track[idx]
                else:
                    failed_by_track[idx] = err

    failed_tracks = [f"Track {idx:02d} ({failed_by_track[idx]})" for idx in sorted(failed_by_track.keys())]
    log_progress("audio: optional beets enrichment")
    run_beets_enrich(cfg, rip_root, notes)

    log_progress("audio: post-process metadata from FLAC tags")
    album_artist, album_title, track_titles = enrich_metadata_from_flacs(
        album_artist, album_title, track_titles, album_dir, metaflac_bin
    )
    still_unknown = (
        album_artist.strip().lower() == "unknown artist"
        or album_title.strip().lower() == "unknown album"
    )
    if still_unknown and "discogs" in sources and prompt_requested and cfg.audio_prompt_unknown:
        search_seed = " ".join(
            x
            for x in [
                album_artist if album_artist != "Unknown Artist" else "",
                album_title if album_title != "Unknown Album" else "",
            ]
            if x
        ).strip()
        if not search_seed and disc_label.lower() not in {"optical-disc", "audio-cd", "unknown"}:
            search_seed = disc_label
        log_progress("audio: metadata unresolved; requesting query for Discogs lookup")
        query = prompt_for_search_hint(search_seed, timeout_sec=cfg.audio_prompt_timeout_sec)
        if query:
            try:
                d_artist, d_album, d_tracks, d_cover, d_notes = lookup_discogs_metadata(
                    cfg, query, expected_tracks=track_count
                )
                notes.extend(d_notes)
                if d_artist:
                    album_artist = d_artist
                if d_album:
                    album_title = d_album
                for k, v in d_tracks.items():
                    track_titles.setdefault(k, v)
                if d_cover:
                    try:
                        cover_path = download_cover_image(
                            d_cover, album_dir, cfg.audio_discogs_user_agent, cfg.audio_discogs_timeout_sec
                        )
                        if cover_path:
                            notes.append(f"cover downloaded: {cover_path.name}")
                    except Exception as e:
                        notes.append(f"cover download failed: {e}")
                still_unknown = (
                    album_artist.strip().lower() == "unknown artist"
                    or album_title.strip().lower() == "unknown album"
                )
            except Exception as e:
                notes.append(f"Discogs lookup failed: {e}")

    if still_unknown and "cddb" in sources and prompt_requested and cfg.audio_prompt_unknown:
        search_seed = " ".join(
            x
            for x in [
                album_artist if album_artist != "Unknown Artist" else "",
                album_title if album_title != "Unknown Album" else "",
            ]
            if x
        ).strip()
        if not search_seed and disc_label.lower() not in {"optical-disc", "audio-cd", "unknown"}:
            search_seed = disc_label
        log_progress("audio: metadata unresolved; requesting search text for second CDDB attempt")
        query = prompt_for_search_hint(search_seed, timeout_sec=cfg.audio_prompt_timeout_sec)
        if query:
            try:
                cb_artist, cb_title, cb_tracks, cb_notes = lookup_cddb_metadata(cfg, search_hint=query)
                notes.extend(cb_notes)
                if cb_artist:
                    album_artist = cb_artist
                if cb_title:
                    album_title = cb_title
                for k, v in cb_tracks.items():
                    track_titles.setdefault(k, v)
                still_unknown = (
                    album_artist.strip().lower() == "unknown artist"
                    or album_title.strip().lower() == "unknown album"
                )
            except Exception as e:
                notes.append(f"CDDB prompted lookup failed: {e}")

    if prompt_requested and still_unknown and cfg.audio_prompt_unknown:
        log_progress("audio: metadata unresolved; prompting user")
        album_artist, album_title, track_titles = prompt_for_audio_metadata(
            cfg, album_artist, album_title, track_titles, track_count
        )

    log_progress("audio: normalizing filenames and album directory")
    normalize_audio_tree(
        rip_root=rip_root,
        album_dir=album_dir,
        album_artist=album_artist,
        album_title=album_title,
        track_titles=track_titles,
        metaflac_bin=metaflac_bin,
    )
    notes.append(f"progress log: {progress_log}")
    log_progress("audio: rip phase complete")
    return rip_root, failed_tracks, notes


def direct_audio_fallback_rip(cfg: Config, rip_root: Path, notes: list[str]) -> list[str]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ArchiveError("Direct audio fallback requires ffmpeg")
    if not shutil.which("cd-discid"):
        raise ArchiveError("Direct audio fallback requires cd-discid")
    missing_tracks: list[str] = []
    missing = []
    if not ffmpeg:
        missing.append("ffmpeg")
    if not shutil.which("cd-discid"):
        missing.append("cd-discid")
    if missing:
        raise ArchiveError(f"Direct audio fallback unavailable. Missing: {', '.join(missing)}")

    offsets, leadout = parse_disc_layout_from_cddiscid(cfg.audio_device)
    wav_dir = cfg.staging / "audio-wav" / f"direct-{now_stamp()}"
    ensure_dir(wav_dir)
    album_dir = rip_root / "Unknown Artist - Unknown Album"
    ensure_dir(album_dir)

    for idx, start in enumerate(offsets, start=1):
        end = offsets[idx] if idx < len(offsets) else leadout
        frames = end - start
        if frames <= 0:
            missing_tracks.append(f"Track {idx:02d} (invalid frame range)")
            continue

        raw_path = wav_dir / f"track-{idx:02d}.raw"
        try:
            run(
                [
                    "dd",
                    f"if={cfg.audio_device}",
                    f"of={raw_path}",
                    "bs=2352",
                    f"skip={start}",
                    f"count={frames}",
                    "status=none",
                ],
                check=True,
                capture=True,
                timeout=cfg.io_timeout_sec * max(3, cfg.io_retries + 1),
            )
        except Exception as e:
            missing_tracks.append(f"Track {idx:02d} (dd read failed: {e})")
            continue

        track_name = f"{idx:02d} - Track {idx}"
        flac_out = album_dir / f"{track_name}.flac"
        try:
            run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "s16be", "-ar", "44100", "-ac", "2", "-i", str(raw_path), str(flac_out)],
                check=True,
                capture=True,
                timeout=1200,
            )
            if not cfg.audio_flac_only:
                mp3_out = album_dir / f"{track_name}.mp3"
                run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-f",
                        "s16be",
                        "-ar",
                        "44100",
                        "-ac",
                        "2",
                        "-i",
                        str(raw_path),
                        "-codec:a",
                        "libmp3lame",
                        "-q:a",
                        "2",
                        str(mp3_out),
                    ],
                    check=True,
                    capture=True,
                    timeout=1200,
                )
        except Exception as e:
            missing_tracks.append(f"Track {idx:02d} (encode failed: {e})")
        try:
            raw_path.unlink()
        except Exception:
            pass
    notes.append("used direct dd+ffmpeg fallback (metadata limited)")
    return missing_tracks


def file_sha256(path: Path) -> str:
    out = run(["shasum", "-a", "256", str(path)], check=True, capture=True).stdout.strip()
    # shasum output: "<hash>  <path>"
    return out.split()[0]


def file_sha256_resilient(path: Path, cfg: Config) -> tuple[Optional[str], Optional[str]]:
    attempts = max(1, cfg.io_retries + 1)
    last_err: Optional[str] = None
    for i in range(attempts):
        try:
            out = run(
                ["shasum", "-a", "256", str(path)],
                check=True,
                capture=True,
                timeout=cfg.io_timeout_sec,
            ).stdout.strip()
            digest = out.split()[0]
            return digest, None
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {cfg.io_timeout_sec}s"
        except subprocess.CalledProcessError as e:
            last_err = (e.stderr or e.stdout or "").strip() or f"exit {e.returncode}"
        if i < attempts - 1:
            continue
    return None, last_err or "unknown hash error"


def copy_file_resilient(src: Path, dst: Path, cfg: Config, dry_run: bool) -> Optional[str]:
    if dry_run:
        return None
    attempts = max(1, cfg.io_retries + 1)
    last_err: Optional[str] = None
    for i in range(attempts):
        try:
            run(
                ["cp", "-p", str(src), str(dst)],
                check=True,
                capture=True,
                timeout=cfg.io_timeout_sec,
            )
            return None
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {cfg.io_timeout_sec}s"
        except subprocess.CalledProcessError as e:
            last_err = (e.stderr or e.stdout or "").strip() or f"exit {e.returncode}"
        if i < attempts - 1:
            continue
    return last_err or "unknown copy error"


def index_file(conn: sqlite3.Connection, path: Path, sha: str | None = None) -> None:
    st = path.stat()
    digest = sha or file_sha256(path)
    conn.execute(
        """
        INSERT INTO files(path, size, sha256, mtime)
        VALUES(?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
          size = excluded.size,
          sha256 = excluded.sha256,
          mtime = excluded.mtime
        """,
        (str(path), st.st_size, digest, st.st_mtime),
    )


def hash_exists_elsewhere(conn: sqlite3.Connection, sha: str, size: int) -> Optional[str]:
    row = conn.execute(
        "SELECT path FROM files WHERE sha256 = ? AND size = ? LIMIT 1",
        (sha, size),
    ).fetchone()
    return row[0] if row else None


def conflict_safe_path(dst: Path, src_sha: str) -> Path:
    suffix = dst.suffix
    stem = dst.stem if suffix else dst.name
    short_sha = src_sha[:8]
    candidate = dst.with_name(f"{stem}.conflict-{short_sha}{suffix}")
    counter = 1
    while candidate.exists():
        candidate = dst.with_name(f"{stem}.conflict-{short_sha}-{counter}{suffix}")
        counter += 1
    return candidate


def copy_file_with_dedupe(
    cfg: Config,
    conn: sqlite3.Connection,
    src_file: Path,
    dst_file: Path,
    unreadable_items: list[str],
    dry_run: bool = False,
) -> str:
    ensure_dir(dst_file.parent)
    src_stat = src_file.stat()
    src_sha, src_hash_err = file_sha256_resilient(src_file, cfg)
    if not src_sha:
        unreadable_items.append(f"{src_file} (hash failed: {src_hash_err})")
        return "unreadable_skipped"
    write_dst = dst_file

    if dst_file.exists() and dst_file.is_file():
        dst_stat = dst_file.stat()
        if dst_stat.st_size == src_stat.st_size:
            dst_sha, dst_hash_err = file_sha256_resilient(dst_file, cfg)
            if dst_sha and dst_sha == src_sha:
                return "skipped_same_path"
            if not dst_sha:
                unreadable_items.append(f"{dst_file} (existing-target hash failed: {dst_hash_err})")
        write_dst = conflict_safe_path(dst_file, src_sha)

    existing = hash_exists_elsewhere(conn, src_sha, src_stat.st_size)
    if existing:
        return "skipped_duplicate_hash"

    copy_err = copy_file_resilient(src_file, write_dst, cfg, dry_run=dry_run)
    if copy_err:
        unreadable_items.append(f"{src_file} (copy failed: {copy_err})")
        return "unreadable_skipped"
    if not dry_run:
        index_file(conn, write_dst, sha=src_sha)
    if write_dst != dst_file:
        return "copied_conflict_renamed"
    return "copied"


def rebuild_index(conn: sqlite3.Connection, roots: Iterable[Path]) -> None:
    conn.execute("DELETE FROM files")
    conn.commit()
    for root in roots:
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if p.is_file():
                index_file(conn, p)
    conn.commit()


def detect_mount_candidates() -> list[Path]:
    volumes = Path("/Volumes")
    if not volumes.exists():
        return []
    ignore = {"Macintosh HD", "Macintosh HD - Data"}
    return [p for p in volumes.iterdir() if p.is_dir() and p.name not in ignore]


def list_volume_paths() -> list[Path]:
    return sorted(detect_mount_candidates(), key=lambda p: p.name)


def has_media_present() -> bool:
    drutil = shutil.which("drutil")
    if not drutil:
        return True
    try:
        out = run([drutil, "status"], check=True, capture=True, timeout=5).stdout.lower()
    except Exception:
        return True
    return "no media" not in out


def wait_for_media_present(poll_sec: int) -> None:
    while not has_media_present():
        time.sleep(max(1, poll_sec))


def detect_new_mount_path(baseline: list[Path]) -> Optional[Path]:
    baseline_set = {str(p) for p in baseline}
    current = list_volume_paths()
    for vol in current:
        if str(vol) not in baseline_set:
            return vol
    return None


def wait_for_mount_path(baseline: list[Path], poll_sec: int, wait_sec: int) -> Optional[Path]:
    deadline = time.time() + max(0, wait_sec)
    while time.time() < deadline:
        found = detect_new_mount_path(baseline)
        if found:
            return found
        time.sleep(max(1, poll_sec))
    return None


def detect_disc_type_ioreg() -> tuple[str, str]:
    try:
        cd_out = run(["ioreg", "-r", "-c", "IOCDMedia", "-l"], check=True, capture=True, timeout=10).stdout
    except Exception:
        cd_out = ""
    lowered_cd = cd_out.lower()
    if '"content" = "cd_da"' in lowered_cd or '"content hint" = "cd_da"' in lowered_cd:
        return DISC_AUDIO, "ioreg reports CD_DA tracks (audio CD)"
    if "iocdmedia" in lowered_cd and '"whole" = yes' in lowered_cd and '"ejectable" = yes' in lowered_cd:
        return DISC_DATA, "ioreg reports mounted optical CD media"

    try:
        dvd_out = run(["ioreg", "-r", "-c", "IODVDMedia", "-l"], check=True, capture=True, timeout=10).stdout
    except Exception:
        dvd_out = ""
    if "iodvdmedia" in dvd_out.lower():
        return DISC_DVD_VIDEO, "ioreg reports dvd media"

    return DISC_NONE, "No optical media signature found via ioreg"


def detect_disc_type(mount_path: Optional[Path]) -> tuple[str, str]:
    if mount_path and mount_path.exists():
        if (mount_path / "VIDEO_TS").is_dir():
            return DISC_DVD_VIDEO, f"Found VIDEO_TS in {mount_path}"
        return DISC_DATA, f"Mounted filesystem disc at {mount_path}"

    candidates = detect_mount_candidates()
    if len(candidates) == 1:
        cand = candidates[0]
        if (cand / "VIDEO_TS").is_dir():
            return DISC_DVD_VIDEO, f"Found VIDEO_TS in {cand}"
        return DISC_DATA, f"Single mounted volume candidate {cand}"

    try:
        out = run(["drutil", "status"], timeout=5).stdout
    except Exception:
        out = ""

    lowered = out.lower()
    if "no media" in lowered:
        return DISC_NONE, "No disc detected in optical drive"
    if "cd-da" in lowered or "audio" in lowered:
        return DISC_AUDIO, "drutil reports audio disc"
    if "dvd" in lowered:
        return DISC_DVD_VIDEO, "drutil reports dvd media (no mount detected)"

    # Some systems return empty or incomplete drutil status; fall back to ioreg.
    disc_type, reason = detect_disc_type_ioreg()
    if disc_type != DISC_NONE:
        return disc_type, reason

    return DISC_NONE, "Disc present but could not classify; pass --disc-type explicitly"


def copy_with_dedupe(cfg: Config, conn: sqlite3.Connection, src: Path, dst_root: Path, dry_run: bool = False) -> dict:
    ensure_dir(dst_root)
    copied = 0
    copied_conflict_renamed = 0
    skipped_same_path = 0
    skipped_duplicate_hash = 0
    unreadable_skipped = 0
    unreadable_items: list[str] = []
    errors = 0
    bytes_copied = 0

    for p in src.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        dst = dst_root / rel
        ensure_dir(dst.parent)

        try:
            src_stat = p.stat()
            src_sha, src_hash_err = file_sha256_resilient(p, cfg)
            if not src_sha:
                unreadable_items.append(f"{rel} (hash failed: {src_hash_err})")
                unreadable_skipped += 1
                continue
            write_dst = dst

            if dst.exists() and dst.is_file():
                dst_stat = dst.stat()
                if dst_stat.st_size == src_stat.st_size:
                    dst_sha, dst_hash_err = file_sha256_resilient(dst, cfg)
                    if dst_sha and dst_sha == src_sha:
                        skipped_same_path += 1
                        continue
                    if not dst_sha:
                        unreadable_items.append(f"{dst} (existing-target hash failed: {dst_hash_err})")
                write_dst = conflict_safe_path(dst, src_sha)

            existing = hash_exists_elsewhere(conn, src_sha, src_stat.st_size)
            if existing:
                skipped_duplicate_hash += 1
                continue

            copy_err = copy_file_resilient(p, write_dst, cfg, dry_run=dry_run)
            if copy_err:
                unreadable_items.append(f"{rel} (copy failed: {copy_err})")
                unreadable_skipped += 1
                continue
            if not dry_run:
                index_file(conn, write_dst, sha=src_sha)
            copied += 1
            if write_dst != dst:
                copied_conflict_renamed += 1
            bytes_copied += src_stat.st_size
        except Exception:
            errors += 1

    if not dry_run:
        conn.commit()

    return {
        "copied_files": copied,
        "copied_conflict_renamed": copied_conflict_renamed,
        "copied_bytes": bytes_copied,
        "skipped_same_path": skipped_same_path,
        "skipped_duplicate_hash": skipped_duplicate_hash,
        "unreadable_skipped": unreadable_skipped,
        "unreadable_items": unreadable_items,
        "errors": errors,
    }


def extract_failed_audio_tracks(output_text: str) -> list[str]:
    patterns = [
        r"(?:track|trk)\s*#?\s*0*([0-9]{1,2}).{0,80}(?:error|failed|unreadable|cannot|could not|bad)",
        r"(?:error|failed).{0,80}(?:track|trk)\s*#?\s*0*([0-9]{1,2})",
    ]
    tracks: set[str] = set()
    lowered = output_text.lower()
    for pat in patterns:
        for m in re.finditer(pat, lowered, flags=re.IGNORECASE):
            tracks.add(f"Track {int(m.group(1)):02d}")
    return sorted(tracks)


def run_audio_rip(cfg: Config, disc_label: str, dry_run: bool = False) -> tuple[Path, list[str], list[str]]:
    backend = cfg.audio_backend.strip().lower()
    if backend in {"paranoia", "cdparanoia"}:
        return run_audio_rip_paranoia(cfg, disc_label, dry_run=dry_run)

    rip_root = cfg.staging / "audio" / f"{now_stamp()}-{slugify(disc_label)}"
    if not dry_run:
        ensure_dir(rip_root)
        ensure_dir(cfg.staging / "audio-wav")
    notes: list[str] = [f"legacy backend in use: {backend}"]
    failed_tracks: list[str] = []

    if backend == "raw":
        if dry_run:
            print(f"[dry-run] raw backend would rip from {cfg.audio_device} using dd+ffmpeg")
            return rip_root, [], []
        missing = direct_audio_fallback_rip(cfg, rip_root, notes)
        return rip_root, missing, notes

    conf_output = "flac" if cfg.audio_flac_only else "flac,mp3"
    conf = f"""
OUTPUTDIR={rip_root}
WAVOUTPUTDIR={cfg.staging / "audio-wav"}
OUTPUTTYPE={conf_output}
CDDBMETHOD={cfg.audio_lookup_methods}
ACTIONS=cddb,read,encode,tag,move,clean
CDROMREADERSYNTAX=cdda2wav
CDROMREADER=cdda2wav
PADTRACKS=y
MAXPROCS=2
"""
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".abcde.conf") as tf:
        tf.write(conf)
        conf_path = tf.name

    abcde = shutil.which("abcde")
    if not abcde:
        raise ArchiveError("abcde is required for audio CDs. Install with: brew install abcde")
    if not shutil.which("cd-discid"):
        raise ArchiveError("cd-discid is required by abcde. Install with: brew install cd-discid")

    metadata_cmd = [abcde, "-N", "-d", cfg.audio_device, "-c", conf_path, "-a", "cddb"]
    rip_cmd = [abcde, "-N", "-d", cfg.audio_device, "-c", conf_path, "-a", "read,encode,tag,move,clean"]
    if dry_run:
        print("[dry-run] " + " ".join(metadata_cmd))
        print("[dry-run] " + " ".join(rip_cmd))
        return rip_root, [], []

    abcde_env = build_abcde_env(cfg, notes)
    try:
        # Stage 1: quick metadata attempt, isolated from ripping.
        metadata_ok = False
        try:
            meta = run(
                metadata_cmd,
                check=False,
                capture=True,
                timeout=cfg.audio_metadata_timeout_sec,
                env=abcde_env,
            )
            meta_combined = f"{meta.stdout}\n{meta.stderr}"
            metadata_ok = meta.returncode == 0
            if not metadata_ok:
                notes.append(f"metadata lookup exited with code {meta.returncode}; proceeding")
        except subprocess.TimeoutExpired:
            meta_combined = f"metadata lookup timed out after {cfg.audio_metadata_timeout_sec}s"
            notes.append(meta_combined)

        # Stage 2: actual rip/encode, optionally forcing no lookup for resilience.
        rip_cmd_effective = list(rip_cmd)
        if not metadata_ok and cfg.audio_fallback_no_lookup:
            rip_cmd_effective.insert(2, "-n")
            notes.append("running rip with --no-lookup fallback")

        proc = run(
            rip_cmd_effective,
            check=False,
            capture=True,
            timeout=cfg.audio_rip_timeout_sec,
            env=abcde_env,
        )
        combined = f"{meta_combined}\n\n----- RIP -----\n{proc.stdout}\n{proc.stderr}"
        ensure_dir(rip_root)
        (rip_root / "abcde.log").write_text(combined, encoding="utf-8")
        failed_tracks = extract_failed_audio_tracks(combined)
        if proc.returncode != 0:
            if cfg.audio_direct_fallback and backend == "auto":
                notes.append(f"abcde exited with code {proc.returncode}; trying direct fallback")
                try:
                    failed_tracks = direct_audio_fallback_rip(cfg, rip_root, notes)
                    return rip_root, failed_tracks, notes
                except Exception as fallback_err:
                    notes.append(f"direct fallback failed: {fallback_err}")
            if failed_tracks:
                notes.append(f"abcde exited with code {proc.returncode}; partial rip detected")
            else:
                notes.append(f"abcde exited with code {proc.returncode}; inspect logs")
    except subprocess.TimeoutExpired:
        notes.append(f"abcde timed out after {cfg.audio_rip_timeout_sec}s")
        failed_tracks.append("Unknown track(s): rip process timeout")
        if cfg.audio_direct_fallback and backend == "auto":
            notes.append("trying direct fallback after abcde timeout")
            try:
                failed_tracks = direct_audio_fallback_rip(cfg, rip_root, notes)
                return rip_root, failed_tracks, notes
            except Exception as fallback_err:
                notes.append(f"direct fallback failed: {fallback_err}")
    return rip_root, sorted(set(failed_tracks)), notes


def classify_mounted_content(path: Path) -> str:
    if (path / "VIDEO_TS").is_dir():
        return DISC_DVD_VIDEO
    return DISC_DATA


def rip_dvd(cfg: Config, mount_path: Optional[Path], disc_label: str, dry_run: bool = False) -> Path:
    out_dir = cfg.dvd_video / f"{now_stamp()}-{slugify(disc_label)}"
    ensure_dir(out_dir)

    makemkv = shutil.which("makemkvcon")
    if makemkv:
        cmd = [makemkv, "mkv", "disc:0", "all", str(out_dir)]
        if dry_run:
            print("[dry-run] " + " ".join(cmd))
            return out_dir
        run(cmd, check=True, capture=True, timeout=cfg.dvd_rip_timeout_sec)
        return out_dir

    iso_name = f"{now_stamp()}-{slugify(disc_label)}.iso"
    iso_path = out_dir / iso_name
    cmd = ["dd", f"if={cfg.dvd_device}", f"of={iso_path}", "bs=4m", "status=progress"]
    if dry_run:
        print("[dry-run] " + " ".join(cmd))
        return out_dir
    run(cmd, check=True, capture=False, timeout=cfg.dvd_rip_timeout_sec)

    if mount_path and mount_path.exists():
        sidecar = {
            "disc_label": disc_label,
            "source_mount": str(mount_path),
            "note": "makemkvcon not available, stored ISO image",
            "timestamp": dt.datetime.now().isoformat(),
        }
        (out_dir / "disc_info.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    return out_dir


def infer_disc_label(mount_path: Optional[Path]) -> str:
    if mount_path and mount_path.exists():
        return mount_path.name
    candidates = list_volume_paths()
    if len(candidates) == 1:
        return candidates[0].name
    return "optical-disc"


def archive_data_disc(
    cfg: Config,
    conn: sqlite3.Connection,
    mount_path: Path,
    target_root: Path,
    disc_label: str,
    dry_run: bool = False,
) -> dict:
    dest = target_root / f"{now_stamp()}-{slugify(disc_label)}"
    ensure_dir(dest)
    result = copy_with_dedupe(cfg, conn, mount_path, dest, dry_run=dry_run)

    sidecar = {
        "disc_label": disc_label,
        "source_mount": str(mount_path),
        "timestamp": dt.datetime.now().isoformat(),
    }
    if not dry_run:
        (dest / "disc_info.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
        write_missing_report(dest / "missing-files.md", "Unreadable Files", result.get("unreadable_items", []))
    return {"destination": str(dest), **result}


def copy_audio_to_library(conn: sqlite3.Connection, rip_root: Path, cfg: Config, dry_run: bool = False) -> dict:
    stats = {
        "copied": 0,
        "copied_conflict_renamed": 0,
        "skipped_same_path": 0,
        "skipped_duplicate_hash": 0,
        "unreadable_skipped": 0,
        "unreadable_items": [],
        "mp3_seen": 0,
        "flac_seen": 0,
        "other_seen": 0,
        "touched_dirs": [],
    }
    touched_dirs: set[str] = set()
    for p in rip_root.rglob("*"):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        rel = p.relative_to(rip_root)
        if p.name in {"abcde.log", "abcde-retry.log", "missing-tracks.md"}:
            continue
        if p.name.startswith("."):
            continue
        if ext == ".mp3":
            stats["mp3_seen"] += 1
            if cfg.audio_flac_only:
                continue
            target_root = cfg.music_mp3
        elif ext == ".flac":
            target_root = cfg.music_flac
            stats["flac_seen"] += 1
        elif p.name.lower().startswith("cover.") and ext in {".jpg", ".jpeg", ".png", ".webp"}:
            target_root = cfg.music_flac
        else:
            target_root = cfg.staging / "audio-unknown"
            stats["other_seen"] += 1

        dst = target_root / rel
        result = copy_file_with_dedupe(cfg, conn, p, dst, stats["unreadable_items"], dry_run=dry_run)
        if result not in stats:
            raise ArchiveError(f"Unexpected copy result for {p}: {result}")
        stats[result] += 1
        if result in {"copied", "copied_conflict_renamed"}:
            touched_dirs.add(str(dst.parent))

    if not dry_run:
        conn.commit()
    stats["touched_dirs"] = sorted(touched_dirs)
    return stats


def print_json(obj: object) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=True))


def cmd_detect(args: argparse.Namespace) -> int:
    mount = Path(args.mount).expanduser() if args.mount else None
    disc_type, reason = detect_disc_type(mount)
    print_json({"disc_type": disc_type, "reason": reason, "mount": str(mount) if mount else None})
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config).expanduser())
    conn = init_db(cfg.index_db)
    roots = [cfg.music_mp3, cfg.music_flac, cfg.dvd_video, cfg.data]
    rebuild_index(conn, roots)
    conn.commit()
    conn.close()
    print_json({"status": "ok", "indexed_roots": [str(r) for r in roots]})
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config).expanduser())
    dry_run = bool(args.dry_run)
    if not dry_run:
        for p in [cfg.music_mp3, cfg.music_flac, cfg.dvd_video, cfg.data, cfg.staging]:
            ensure_dir(p)

    conn = init_db(cfg.index_db)
    try:
        wait_for_media = cfg.wait_for_media if args.wait_for_media is None else bool(args.wait_for_media)
        baseline_volumes = list_volume_paths()
        mount = Path(args.mount).expanduser() if args.mount else None

        if not mount and wait_for_media:
            wait_for_media_present(cfg.media_poll_sec)
            mount = wait_for_mount_path(baseline_volumes, cfg.media_poll_sec, cfg.mount_wait_sec)

        if not mount:
            candidates = list_volume_paths()
            if len(candidates) == 1:
                mount = candidates[0]

        disc_type = args.disc_type
        if not disc_type:
            disc_type, _ = detect_disc_type(mount)

        if disc_type == DISC_NONE:
            print_json({"status": "no_disc"})
            return 1

        label = args.label or infer_disc_label(mount)
        eject_requested = cfg.auto_eject if args.eject is None else bool(args.eject)

        if disc_type == DISC_AUDIO:
            rip_root, failed_tracks, audio_notes = run_audio_rip(cfg, label, dry_run=dry_run)
            copy_summary = copy_audio_to_library(conn, rip_root, cfg, dry_run=dry_run)
            if audio_notes:
                copy_summary["rip_notes"] = audio_notes
            if failed_tracks:
                copy_summary["failed_tracks"] = failed_tracks
            if not dry_run:
                missing_items = list(failed_tracks)
                missing_items.extend(copy_summary.get("unreadable_items", []))
                missing_items.extend(audio_notes)
                write_missing_report(rip_root / "missing-tracks.md", "Unreadable Audio Tracks", missing_items)
                if copy_summary.get("mp3_seen", 0) == 0 and copy_summary.get("flac_seen", 0) == 0:
                    backend_name = cfg.audio_backend.strip().lower()
                    diag = rip_root / "missing-tracks.md"
                    if backend_name in {"abcde", "auto"}:
                        diag = rip_root / "abcde.log"
                    raise ArchiveError(f"Audio rip produced no tracks. Inspect {diag}")
                if cfg.audio_cleanup_staging:
                    cleanup_ok = (
                        not failed_tracks
                        and copy_summary.get("unreadable_skipped", 0) == 0
                        and copy_summary.get("flac_seen", 0) > 0
                    )
                    if cleanup_ok:
                        shutil.rmtree(rip_root, ignore_errors=True)
                        prune_empty_dirs(cfg.staging / "audio")
                        prune_empty_dirs(cfg.staging / "audio-wav")
                        copy_summary["staging_cleanup"] = "removed"
                    else:
                        copy_summary["staging_cleanup"] = "kept_for_diagnostics"
            result = {
                "status": "ok",
                "mode": DISC_AUDIO,
                "rip_root": str(rip_root),
                "copy_summary": copy_summary,
            }
        elif disc_type == DISC_DVD_VIDEO:
            if mount and mount.exists() and classify_mounted_content(mount) == DISC_DATA:
                summary = archive_data_disc(cfg, conn, mount, cfg.data, label, dry_run=dry_run)
                result = {"status": "ok", "mode": DISC_DATA, **summary}
            else:
                dvd_dir = rip_dvd(cfg, mount, label, dry_run=dry_run)
                result = {"status": "ok", "mode": DISC_DVD_VIDEO, "destination": str(dvd_dir)}
        elif disc_type == DISC_DATA:
            if not mount or not mount.exists():
                raise ArchiveError("Data disc mode needs --mount /Volumes/<DiscName>")
            summary = archive_data_disc(cfg, conn, mount, cfg.data, label, dry_run=dry_run)
            result = {"status": "ok", "mode": DISC_DATA, **summary}
        else:
            raise ArchiveError(f"Unsupported disc_type: {disc_type}")

        if not dry_run:
            uid, gid, chown_spec = resolve_chown_target(cfg)
            if uid is not None or gid is not None:
                ownership_errors: list[str] = []
                if disc_type == DISC_AUDIO:
                    for d in result.get("copy_summary", {}).get("touched_dirs", []):
                        err = apply_ownership(Path(d), uid, gid, recursive=True)
                        if err:
                            ownership_errors.append(f"{d}: {err}")
                else:
                    dest = result.get("destination")
                    if dest:
                        err = apply_ownership(Path(dest), uid, gid, recursive=True)
                        if err:
                            ownership_errors.append(f"{dest}: {err}")
                if ownership_errors:
                    result["ownership"] = {
                        "attempted": True,
                        "target": chown_spec,
                        "success": False,
                        "errors": ownership_errors,
                    }
                else:
                    result["ownership"] = {
                        "attempted": True,
                        "target": chown_spec,
                        "success": True,
                    }
            else:
                result["ownership"] = {"attempted": False, "reason": "no target configured"}

        if dry_run:
            result["eject"] = {"requested": eject_requested, "attempted": False, "success": False, "message": "dry-run"}
        elif eject_requested:
            success, message = eject_optical_tray()
            result["eject"] = {"requested": True, "attempted": True, "success": success, "message": message}
        else:
            result["eject"] = {"requested": False, "attempted": False, "success": False, "message": "disabled"}

        print_json(result)
        return 0
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Optical disc archive helper")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_detect = sub.add_parser("detect", help="Detect disc type")
    p_detect.add_argument("--mount", help="Mounted disc path, e.g. /Volumes/MY_DISC")
    p_detect.set_defaults(func=cmd_detect)

    p_index = sub.add_parser("index", help="Rebuild hash index from target dirs")
    p_index.add_argument("--config", default="config.toml", help="Path to config.toml")
    p_index.set_defaults(func=cmd_index)

    p_archive = sub.add_parser("archive", help="Archive current disc")
    p_archive.add_argument("--config", default="config.toml", help="Path to config.toml")
    p_archive.add_argument(
        "--disc-type",
        choices=[DISC_AUDIO, DISC_DVD_VIDEO, DISC_DATA],
        help="Force disc type instead of auto detection",
    )
    p_archive.add_argument("--mount", help="Mounted disc path for data/DVD, e.g. /Volumes/DISC")
    p_archive.add_argument("--label", help="Optional label override for output naming")
    p_archive.add_argument("--dry-run", action="store_true", help="Log actions without writing")
    p_archive.add_argument(
        "--wait-for-media",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Wait for inserted disc and auto-detect mount when --mount is omitted (default from config)",
    )
    p_archive.add_argument(
        "--eject",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Eject tray after successful archive (default from config [tools].auto_eject)",
    )
    p_archive.set_defaults(func=cmd_archive)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except ArchiveError as e:
        print_json({"status": "error", "error": str(e)})
        return 2
    except subprocess.CalledProcessError as e:
        print_json(
            {
                "status": "error",
                "error": "External command failed",
                "cmd": e.cmd,
                "returncode": e.returncode,
                "stdout": e.stdout,
                "stderr": e.stderr,
            }
        )
        return 3
    except subprocess.TimeoutExpired as e:
        print_json(
            {
                "status": "error",
                "error": "Command timed out",
                "cmd": e.cmd,
                "timeout_sec": e.timeout,
            }
        )
        return 4
    except Exception as e:
        print_json({"status": "error", "error": str(e), "type": type(e).__name__})
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
