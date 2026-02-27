# Audio Backend Notes

## Current Situation
- Default backend has been switched to `paranoia` (`cd-paranoia`/`cdparanoia`) + `flac`.
- Legacy `raw`/`abcde` paths are still present but no longer preferred.
- Data/DVD flows remain usable.

## What Was Tried
1. `abcde` backend
   - Initially failed due missing `cd-discid` and metadata toolchain mismatch.
   - Additional host-specific failures around reader backend (`icedax`/`cdda2wav` behavior).
2. Direct raw backend (`dd + cd-discid + ffmpeg`)
   - Pipeline technically runs and outputs files.
   - Produced output files with heavy distortion/noise (audio quality unacceptable).
3. XLD wrapper (`/Users/adam/scripts/xld`)
   - Wrapper exists and calls `XLD --cmdline`.
   - XLD process repeatedly crashed (`Abort trap: 6`) during raw conversion tests.

## Implemented To Address Requirements
1. FLAC-only default for audio CDs (`audio_flac_only = true`).
2. Metadata chain: CD-Text (`drutil cdtext`) with CDDB/GnuDB and Discogs API fallbacks.
3. Interactive prompt for unresolved artist/album metadata.
4. Staging cleanup after successful audio runs.
5. Interactive one-by-one retry pass for tracks that failed in first rip pass.

## Open Technical Questions
1. Real-world reliability of `cd-paranoia` on this exact USB optical drive model.
2. Whether CD-Text parsing should be expanded for more vendor-specific output formats.
3. Whether optional beets post-import should be integrated directly into archive flow.

## Next Validation Steps
1. Rip one known-good audio CD and verify waveform/audio quality.
2. Confirm CD-Text tagging on a disc with known metadata.
3. Confirm unknown-metadata prompt behavior in interactive mode and fallback behavior in loop mode.
