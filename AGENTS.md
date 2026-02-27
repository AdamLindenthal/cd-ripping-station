# Repository Guidelines

## Project Structure & Module Organization
- `scripts/disc_archive.py`: primary CLI for disc detection, ripping/copying, and dedupe indexing.
- `scripts/archive_loop.sh`: interactive loop for processing many discs with minimal manual input.
- `config.example.toml`: template for archive destinations, staging paths, and device settings.
- `README.md`: setup and usage instructions for operators.

Keep new runtime code in `scripts/`. Keep user-facing documentation at repository root unless it is tool-specific.

## Build, Test, and Development Commands
- `python3 -m py_compile scripts/disc_archive.py`: syntax check for the main CLI.
- `python3 scripts/disc_archive.py --help`: inspect global CLI options.
- `python3 scripts/disc_archive.py detect --help`: inspect detection options.
- `python3 scripts/disc_archive.py index --config config.toml`: rebuild SHA-256 index from archive roots.
- `python3 scripts/disc_archive.py archive --config config.toml --dry-run --mount /Volumes/MY_DISC`: validate flow without writing.
- `./scripts/archive_loop.sh config.toml`: semi-automatic multi-disc processing.

## Coding Style & Naming Conventions
- Language: Python 3.11+ and Bash.
- Python: 4-space indentation, type hints for new/changed functions, small focused functions, explicit error handling (`ArchiveError`).
- Naming: `snake_case` for variables/functions, `UPPER_CASE` for constants, descriptive CLI subcommands (`detect`, `index`, `archive`).
- Bash: `set -euo pipefail` for scripts; prefer clear prompts and explicit argument handling.

## Testing Guidelines
- No formal test suite yet; use command-based validation.
- Minimum checks before merging:
  - `python3 -m py_compile scripts/disc_archive.py`
  - `python3 scripts/disc_archive.py archive --help`
  - one `--dry-run` archive command against a mounted volume path.
- If adding testable logic, prefer `pytest` with files under `tests/` named `test_*.py`.

## Commit & Pull Request Guidelines
- This repository currently has no enforced commit history convention; use imperative, scoped messages.
- Recommended format: `area: short action` (example: `archive: fix audio copy dedupe path handling`).
- PRs should include:
  - what changed and why,
  - commands run for validation,
  - config/path assumptions (for example `/Volumes/ARCHIVE`, `/dev/rdisk2`).

## Security & Configuration Tips
- Do not commit `config.toml` with personal volume names or host-specific paths.
- Keep large outputs and generated archives outside the repository.
- Treat mounted media as untrusted input; avoid adding automatic execution of disc contents.
