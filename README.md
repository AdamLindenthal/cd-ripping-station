# Disc Archive Toolkit (macOS)

A practical CLI toolkit to archive optical discs (audio CD, DVD, data) from an external optical drive on macOS into a local archive with hash-based deduplication.

## Quick Start

### Audio CDs (Recommended: New Tool)

For audio CDs, use the modern focused ripper with Rich terminal UI:

```bash
python3 scripts/ripper.py
```

This tool handles audio CD ripping with:
- Secure extraction via `cd-paranoia`
- FLAC encoding with optional metadata embedding
- Automatic metadata lookup (MusicBrainz → CDDB → Discogs → interactive)
- Cover art download and embedding
- Interactive loop mode for batch processing

See `RIPPER_PLAN.md` for detailed implementation notes.

### DVD & Data Discs (Original Tool)

For DVD-Video and data discs, use the archive tool:

```bash
python3 scripts/disc_archive.py archive
```

## Features

### `ripper.py` — Audio CD Ripping

- **Secure extraction**: `cd-paranoia` with per-track retry on errors
- **FLAC encoding** (lossless, default-only)
- **Metadata lookup chain**:
  - CD-Text (on-disc, instant)
  - MusicBrainz disc ID (TOC-based SHA-1, highly reliable for commercial CDs)
  - CDDB/GnuDB fallback
  - Interactive Discogs search (always available as override)
- **Cover art**: Downloaded from Cover Art Archive or Discogs and embedded in FLAC
- **Tagging**: Full metadata embedding with `metaflac` + track renaming
- **Batch processing**: Interactive loop mode for multiple discs
- **Auto-eject**: When enabled in config
- **Resilience**: Per-track retry + configurable timeouts for damaged media

### `disc_archive.py` — DVD & Data Disc Archival

- **Disc type detection**: audio CD, DVD-Video, or data disc
- **DVD-Video**: `makemkvcon` (preferred) or `dd` ISO fallback
- **Data disc**: Recursive file copy with missing-item reporting
- **Deduplication**: SHA-256 + size index in SQLite
  - Skips exact duplicate files (regardless of path/name)
  - Safe conflict handling: `*.conflict-<hash>.*` suffix for collisions
- **Resilience**:
  - Per-file timeout + retry for damaged media
  - Overall rip timeout for stuck operations
  - Device auto-discovery via ioreg fallback
- **Error tracking**: `missing-files.md` / `missing-tracks.md` for unreadable items

## Requirements

- macOS with external optical drive
- Python 3.11+

### For Audio CD Ripping (`ripper.py`)

- `libcdio-paranoia` (provides `cd-paranoia` binary)
- `flac` + `metaflac` (encoding and tagging)
- Optional: `cd-discid` (CDDB fallback)

```bash
brew install libcdio-paranoia
brew install flac
```

### For DVD & Data (`disc_archive.py`)

- Optional: `makemkvcon` (for DVD-Video; falls back to `dd` ISO if not installed)
- Optional: `cd-discid` (CDDB fallback)
- Optional: `ffmpeg` (legacy audio backend)

```bash
brew install makemkvcon  # if available in Homebrew
brew install ffmpeg
```

### Optional Enhancements

- `beets` for post-rip fingerprint enrichment
- Discogs API token for authenticated metadata lookups (higher rate limits)

## Configuration

1. Copy the config template:

```bash
cp config.example.toml config.toml
```

2. Edit `config.toml` for your setup:

   **Essential:**
   - `[target].music_flac` — output path for FLAC files (audio CD)
   - `[target].staging` — temporary working directory on external drive
   - `[target].dvd_video` — output path for DVD rips
   - `[target].data` — output path for data disc copies
   - `[tools].audio_device` — optical device path (e.g., `/dev/rdisk2`)

   **Optional:**
   - `[tools].auto_eject = true` — auto-eject after successful runs
   - `[tools].audio_discogs_token` — Discogs API token (higher rate limits)
   - Tune `io_timeout_sec`, `io_retries`, `audio_track_rip_timeout_sec` for damaged media

3. For DVD/data archival with deduplication, build the index:

```bash
python3 scripts/disc_archive.py index
```

## Usage

### Audio CD Ripping (`ripper.py`)

**Simple one-disc rip:**

```bash
python3 scripts/ripper.py
```

Waits for disc, then:
1. Reads table of contents
2. Extracts tracks with `cd-paranoia` (secure, per-track retry)
3. Encodes to FLAC
4. Looks up metadata (MusicBrainz → CDDB → Discogs → interactive)
5. Tags with `metaflac` (embeds cover art, track info)
6. Copies to library
7. Auto-ejects (if enabled)

**With explicit config/device:**

```bash
python3 scripts/ripper.py --config config.toml
python3 scripts/ripper.py --device /dev/rdisk2
```

**Batch processing (loop mode):**

The tool prompts after each disc:
```
Next disc ready? (yes/no) [yes]:
```

Simply say "yes" to process another disc, or "no" to exit.

### DVD & Data Disc Archival (`disc_archive.py`)

**Detect disc type:**

```bash
python3 scripts/disc_archive.py detect
python3 scripts/disc_archive.py detect --mount /Volumes/MY_DISC
```

**Archive one disc (auto-detect type):**

```bash
python3 scripts/disc_archive.py archive
```

**Archive with explicit options:**

```bash
python3 scripts/disc_archive.py archive --disc-type dvd_video --mount /Volumes/MY_DVD
python3 scripts/disc_archive.py archive --disc-type data_disc --mount /Volumes/MY_DATA
```

**Override eject behavior:**

```bash
python3 scripts/disc_archive.py archive --eject
python3 scripts/disc_archive.py archive --no-eject
```

**Dry-run (no actual copy):**

```bash
python3 scripts/disc_archive.py archive --dry-run --mount /Volumes/MY_DISC
```

### Batch Loop (Semi-Automatic)

```bash
chmod +x scripts/archive_loop.sh
./scripts/archive_loop.sh
```

Workflow:
1. Insert disc
2. Press Enter
3. Script auto-detects type and mounts
4. Archive runs
5. Auto-ejects (if enabled)
6. Repeats

### TUI Dashboard (Interactive)

```bash
python3 scripts/archive_tui.py --config config.toml
```

Shows:
- Detected disc type
- Live rip/copy progress
- Session summary stats
- Streams full tool output

### Fix Existing Album Metadata

For already-ripped albums with incorrect/missing metadata:

```bash
python3 scripts/fix_audio_metadata.py "/path/to/Album Directory"
```

Behavior:
- Prompts for Discogs search query
- Downloads new cover art
- Re-tags all FLAC files
- Renames album directory and tracks

## Notes & Limitations

### Audio CD Ripper (`ripper.py`)

- **CD-Text** not present on older discs; metadata lookup chain handles this
- **MusicBrainz disc ID** is highly reliable for commercial CDs but fails for rare/self-pressed discs
- **Interactive prompts** only shown when in loop mode; dry-runs use automatic lookups only
- **No deduplication** — always copies even if same album is already in library (use `disc_archive.py` for dedup)
- **No parallel rip+encode** — currently sequential (could be optimized)

### DVD & Data Archival (`disc_archive.py`)

- **DVD copy-protection**: `dd` ISO fallback may include artifacts on commercial discs (use `makemkvcon` for clean extraction)
- **Deduplication**: Content-based (SHA-256), not filename-based — identical files in different folders are skipped
- **Index rebuild**: First-time indexing on large archives can be slow (expected)
- **Best-effort USB resilience**: Hard device stalls may still require reconnect

### Metadata & Cover Art

- MusicBrainz cover art fetched from Cover Art Archive (archive.org) or Discogs
- Only one cover image per album (highest resolution available)
- For authenticated Discogs access, set `audio_discogs_token` in config

## Documentation

- **`RIPPER_PLAN.md`** — Detailed implementation notes for the new audio ripper tool
- **`PROJECT_STATUS.md`** — Project overview, current status, and validation results
- **`AUDIO_BACKEND_NOTES.md`** — Audio backend investigation and testing notes
- **`BEETS_SETUP.md`** — Optional post-rip fingerprint enrichment with beets
- **`AGENTS.md`** — Contributor workflow and handoff notes

## License

This project is provided as-is. See individual script headers for details.
