# Beets Setup (Safe Starter)

This project can optionally run beets after an audio rip for better metadata/fingerprint matching.

## 1. Install

```bash
brew install beets
```

## 2. Find your beets config path

```bash
beet config -p
```

On macOS this is usually `~/.config/beets/config.yaml`.

## 3. Use a safe starter config

This avoids moving/copying files unexpectedly (beets edits tags in place only):

```yaml
directory: /Volumes/ExternalSSD/archivace_cd/audio/music/flac
library: /Volumes/ExternalSSD/archivace_cd/.staging/disc-archive/beets/library.db

import:
  write: yes
  move: no
  copy: no
  link: no
  hardlink: no
  resume: yes
  incremental: no

plugins: chroma fetchart
chroma:
  auto: yes
fetchart:
  auto: yes
```

Notes:
- `chroma` uses audio fingerprinting (AcoustID/MusicBrainz workflow).
- `fetchart` downloads cover art.

## 4. Test beets manually first

Run this on a rip folder before enabling automation:

```bash
beet import /path/to/rip_root
```

If results look good, enable script integration in `config.toml`:

```toml
[tools]
audio_beets_import = true
audio_beets_cmd = "beet import -A {rip_root}"
```

If you want interactive beets matching, remove `-A` in `audio_beets_cmd`.
