#!/usr/bin/env python3
"""
Post-rip metadata fixer for FLAC album directories.

Normal workflow:
  1. Ripper rips the CD, you enter artist/album/year manually, ripper copies
     the files to the library directory with generic track names.
  2. Run this script on that library directory to apply proper track titles,
     cover art, and rename files.

Usage:
  # Interactive Discogs search (query inferred from directory name):
  python3 scripts/fix_audio_metadata.py "/Volumes/.../Miles Davis - Kind of Blue (1959)"

  # Direct Discogs URL — no search needed:
  python3 scripts/fix_audio_metadata.py "/Volumes/.../Miles Davis - Kind of Blue (1959)" \\
      --discogs https://www.discogs.com/release/368061-Miles-Davis-Kind-Of-Blue

  # Also accepts a plain release ID:
  python3 scripts/fix_audio_metadata.py "/Volumes/.../..." --discogs 368061

Imports helpers from ripper.py (must be in the same directory).
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

# ── Bootstrap: pull shared helpers from ripper.py ─────────────────────────────

sys.path.insert(0, str(Path(__file__).parent))
from ripper import (  # noqa: E402
    DISCOGS_RATE_DELAY,
    AlbumMeta,
    Config,
    _parse_discogs_ref,
    discogs_fetch_detail,
    discogs_search,
    download_cover,
    embed_cover_in_flac,
    extract_discogs_meta,
    load_config,
    safe_name,
    tag_flac,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def read_flac_tag(flac: Path, tag: str) -> str:
    """Read a single tag value from a FLAC file via metaflac."""
    metaflac = shutil.which("metaflac")
    if not metaflac:
        return ""
    try:
        r = subprocess.run(
            [metaflac, f"--show-tag={tag}", str(flac)],
            capture_output=True, text=True, timeout=10,
        )
        for line in r.stdout.splitlines():
            if "=" in line:
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def track_number_from_flac(flac: Path) -> Optional[int]:
    """Return the TRACKNUMBER tag value, or infer from filename."""
    val = read_flac_tag(flac, "TRACKNUMBER")
    if val:
        try:
            return int(val.split("/")[0])
        except ValueError:
            pass
    m = re.match(r"^(\d{1,2})", flac.name)
    return int(m.group(1)) if m else None


def count_tracks(album_dir: Path) -> int:
    """Infer track count from FLAC files in directory."""
    flacs = sorted(album_dir.glob("*.flac"))
    if not flacs:
        return 0
    max_n = 0
    for f in flacs:
        n = track_number_from_flac(f)
        if n:
            max_n = max(max_n, n)
    return max_n or len(flacs)


# ── Interactive Discogs picker ─────────────────────────────────────────────────

def interactive_pick_discogs(cfg: Config, initial_query: str, expected_tracks: int) -> Optional[AlbumMeta]:
    """
    Interactive loop: paste a Discogs URL/ID to fetch directly, or enter a
    text query to search.  Returns AlbumMeta or None (user skipped).
    """
    query = initial_query

    print()
    print("=" * 60)
    print("  Discogs metadata lookup")
    print(f"  Expected tracks: {expected_tracks}")
    print("  Tip: paste a Discogs URL or release ID to fetch directly")
    print("=" * 60)

    while True:
        print()
        if query:
            entered = input(f"  Search / Discogs URL or ID [{query}]: ").strip()
            if not entered:
                entered = query
        else:
            entered = input("  Search / Discogs URL or ID (q to skip): ").strip()
            if entered.lower() == "q":
                return None

        if not entered:
            return None

        query = entered

        # ── Direct URL or release ID ──────────────────────────────────────────
        parsed = _parse_discogs_ref(query)
        if parsed:
            rid, rtype = parsed
            print(f"  Fetching Discogs {rtype} {rid}…")
            detail = discogs_fetch_detail(rid, rtype, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
            if not detail:
                print("  ERROR: could not fetch that release. Check the URL/ID.")
                query = ""
                continue

            fake_result = {
                "type": rtype, "id": rid,
                "title": detail.get("title", ""),
                "year": detail.get("year", ""),
            }
            meta = extract_discogs_meta(fake_result, detail)
            print()
            print(f"  {meta.artist} — {meta.album} ({meta.year})")
            print(f"  {len(meta.tracks)} tracks  (expected {expected_tracks})")
            for tn, tt in sorted(meta.tracks.items()):
                print(f"    {tn:02d}. {tt}")
            confirm = input("  Use this release? [Y/n]: ").strip().lower()
            if confirm not in ("n", "no"):
                return meta
            query = ""
            continue

        # ── Text search ───────────────────────────────────────────────────────
        print(f"  Searching: {query}")
        results = discogs_search(query, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
        if not results:
            print("  No results. Try a different query.")
            query = ""
            continue

        fetch_n = min(len(results), cfg.discogs_prefetch)
        print(f"  Fetching details for top {fetch_n} results…")
        enriched: list[dict] = []
        for r in results[:fetch_n]:
            rtype = r.get("type", "release")
            rid = int(r.get("id", 0))
            detail = discogs_fetch_detail(rid, rtype, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
            if detail:
                m = extract_discogs_meta(r, detail)
                r["_meta"] = m
                r["_tc"] = len(m.tracks)
            else:
                r["_meta"] = None
                r["_tc"] = 0
            enriched.append(r)
            time.sleep(DISCOGS_RATE_DELAY)

        # Sort: exact track count match first
        enriched.sort(key=lambda x: (
            0 if x["_tc"] == expected_tracks else 1,
            abs(x["_tc"] - expected_tracks),
            -x["_tc"],
        ))

        print()
        for i, r in enumerate(enriched, 1):
            tc = r["_tc"]
            marker = " ✓" if tc == expected_tracks else ""
            print(f"  {i:2d}. {r.get('title', '')} ({r.get('year', '')})  tracks={tc}{marker}")
        print("   s. search again")
        print("   v N. view tracklist for result N")
        print("   q. skip")

        while True:
            pick = input(f"  Select [1-{len(enriched)}/s/v N/q]: ").strip().lower()
            if pick == "q":
                return None
            if pick == "s":
                query = ""
                break
            if pick.startswith("v "):
                try:
                    idx = int(pick[2:].strip()) - 1
                    if 0 <= idx < len(enriched):
                        m = enriched[idx].get("_meta")
                        if m:
                            print(f"\n  {m.artist} — {m.album} ({m.year})")
                            for tn, tt in sorted(m.tracks.items()):
                                print(f"    {tn:02d}. {tt}")
                            print()
                except (ValueError, IndexError):
                    pass
                continue
            try:
                idx = int(pick) - 1
                if 0 <= idx < len(enriched):
                    meta = enriched[idx].get("_meta")
                    if meta:
                        return meta
                    print("  Could not load details for that entry.")
                else:
                    print(f"  Enter a number between 1 and {len(enriched)}")
            except ValueError:
                print("  Invalid input.")


# ── Applying metadata ──────────────────────────────────────────────────────────

def apply_metadata(album_dir: Path, meta: AlbumMeta, cfg: Config) -> Path:
    """
    Tag FLAC files, embed cover art, rename files.
    Returns the (possibly renamed) album directory path.
    """
    # Cover art
    cover_data: Optional[bytes] = None
    if meta.cover_url:
        print(f"  Downloading cover art…")
        cover_data = download_cover(meta.cover_url, cfg.discogs_ua, cfg.discogs_timeout)
        if cover_data:
            cover_file = album_dir / "cover.jpg"
            cover_file.write_bytes(cover_data)
            print(f"  Cover art saved ({len(cover_data) // 1024} KB)")
        else:
            print("  Cover art download failed")

    # Tag and rename each FLAC
    for flac in sorted(album_dir.glob("*.flac")):
        n = track_number_from_flac(flac)
        if n is None:
            print(f"  SKIP (can't determine track number): {flac.name}")
            continue

        title = meta.tracks.get(n, f"Track {n:02d}")
        tag_flac(flac, meta.artist, meta.album, title, n, meta.year)
        if cover_data:
            embed_cover_in_flac(flac, cover_data)

        new_name = f"{n:02d} - {safe_name(title)}.flac"
        new_path = album_dir / new_name
        if new_path != flac:
            if not new_path.exists():
                flac.rename(new_path)
                print(f"  {flac.name} → {new_name}")
            else:
                print(f"  Skipped rename (exists): {new_name}")
        else:
            print(f"  Tagged: {new_name}")

    # Rename directory
    new_dir_name = f"{safe_name(meta.artist)} - {safe_name(meta.album)}"
    if meta.year:
        new_dir_name += f" ({meta.year})"
    new_dir = album_dir.parent / new_dir_name
    if new_dir != album_dir:
        if not new_dir.exists():
            album_dir.rename(new_dir)
            print(f"  Directory renamed → {new_dir.name}")
            return new_dir
        else:
            print(f"  Directory rename skipped (target exists): {new_dir_name}")
    return album_dir


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fix metadata for an already-ripped FLAC album directory",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("album_dir", help="Path to directory containing FLAC files")
    parser.add_argument("--config", default="config.toml", help="Path to config.toml")
    parser.add_argument(
        "--discogs", metavar="URL_OR_ID",
        help="Discogs release URL or ID — skips interactive search",
    )
    parser.add_argument(
        "--move-to-library", action="store_true",
        help="After tagging, copy files to music_flac from config and remove staging dir",
    )
    parser.add_argument(
        "--copy-to-library", action="store_true",
        help=(
            "Copy already-tagged files from staging to the music library without "
            "re-applying Discogs metadata. Use this to recover a staging directory "
            "when the drive disconnected during the ripper's copy step."
        ),
    )
    args = parser.parse_args()

    album_dir = Path(args.album_dir).expanduser().resolve()
    if not album_dir.is_dir():
        print(f"ERROR: not a directory: {album_dir}", file=sys.stderr)
        return 2

    flacs = sorted(album_dir.glob("*.flac"))
    if not flacs:
        print(f"ERROR: no FLAC files in: {album_dir}", file=sys.stderr)
        return 2

    cfg = load_config(Path(args.config).expanduser())

    print(f"Album dir : {album_dir}")
    print(f"FLAC files: {len(flacs)}")

    # ── Copy-only mode: read existing tags, copy to library, done ─────────────
    if args.copy_to_library:
        artist = read_flac_tag(flacs[0], "ARTIST") or "Unknown Artist"
        album  = read_flac_tag(flacs[0], "ALBUM")  or "Unknown Album"
        year   = read_flac_tag(flacs[0], "DATE")   or ""
        print(f"Tags read : {artist} — {album} ({year})")

        dest_name = f"{safe_name(artist)} - {safe_name(album)}"
        if year:
            dest_name += f" ({year})"
        dest = cfg.music_flac / dest_name
        if dest.exists():
            dest = cfg.music_flac / f"{dest_name} [retry]"
        dest.mkdir(parents=True, exist_ok=True)
        print(f"Copying to: {dest}")
        for f in sorted(album_dir.iterdir()):
            if f.suffix in {".flac", ".jpg", ".png"}:
                shutil.copy2(f, dest / f.name)
                print(f"  {f.name}")
        print()
        ans = input("Remove staging directory? [y/N]: ").strip().lower()
        if ans == "y":
            shutil.rmtree(album_dir)
            print(f"Staging removed: {album_dir}")
        print(f"\nDone. Library: {dest}")
        return 0

    track_count = count_tracks(album_dir)
    print(f"Track count: {track_count}")

    # ── Get metadata ──────────────────────────────────────────────────────────
    if args.discogs:
        parsed = _parse_discogs_ref(args.discogs)
        if not parsed:
            print(f"ERROR: could not parse Discogs reference: {args.discogs!r}", file=sys.stderr)
            return 2
        rid, rtype = parsed
        print(f"Fetching Discogs {rtype} {rid}…")
        detail = discogs_fetch_detail(rid, rtype, cfg.discogs_token, cfg.discogs_ua, cfg.discogs_timeout)
        if not detail:
            print("ERROR: could not fetch that release.", file=sys.stderr)
            return 1
        fake_result = {
            "type": rtype, "id": rid,
            "title": detail.get("title", ""),
            "year": detail.get("year", ""),
        }
        meta = extract_discogs_meta(fake_result, detail)
        print(f"Found: {meta.artist} — {meta.album} ({meta.year})  {len(meta.tracks)} tracks")
    else:
        name = album_dir.name
        name = re.sub(r"\s*\[.*?\]\s*", " ", name)
        name = name.replace("_", " ")
        initial_query = re.sub(r"\s+", " ", name).strip()

        meta = interactive_pick_discogs(cfg, initial_query, track_count)
        if not meta:
            print("No metadata selected. Aborting.")
            return 1

    # ── Apply ─────────────────────────────────────────────────────────────────
    print()
    print(f"Applying: {meta.artist} — {meta.album} ({meta.year})")
    final_dir = apply_metadata(album_dir, meta, cfg)

    # ── Optional: move to music library ───────────────────────────────────────
    if args.move_to_library:
        dest_name = f"{safe_name(meta.artist)} - {safe_name(meta.album)}"
        if meta.year:
            dest_name += f" ({meta.year})"
        dest = cfg.music_flac / dest_name
        if dest.exists():
            dest = cfg.music_flac / f"{dest_name} [fixed]"
        dest.mkdir(parents=True, exist_ok=True)
        for f in sorted(final_dir.iterdir()):
            if f.suffix in {".flac", ".jpg", ".png"}:
                shutil.copy2(f, dest / f.name)
        print(f"  Copied to library: {dest}")
        shutil.rmtree(final_dir, ignore_errors=True)
        print(f"  Staging removed: {final_dir}")
        final_dir = dest

    print()
    print(f"Done. Final directory: {final_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
