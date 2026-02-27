#!/usr/bin/env bash
set -euo pipefail

CONFIG_PATH="${1:-config.toml}"
MEDIA_POLL_SEC="${MEDIA_POLL_SEC:-2}"
MOUNT_WAIT_SEC="${MOUNT_WAIT_SEC:-25}"

if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "Config not found: $CONFIG_PATH" >&2
  exit 1
fi

list_volumes() {
  find /Volumes -mindepth 1 -maxdepth 1 -type d -print 2>/dev/null | sort
}

has_media() {
  if ! command -v drutil >/dev/null 2>&1; then
    return 0
  fi
  if drutil status 2>/dev/null | grep -qi "No Media"; then
    return 1
  fi
  return 0
}

wait_for_media() {
  if ! command -v drutil >/dev/null 2>&1; then
    echo "drutil not found; skipping media-presence wait."
    return 0
  fi
  until has_media; do
    sleep "$MEDIA_POLL_SEC"
  done
}

detect_new_mount() {
  local baseline="$1"
  local current vol
  current="$(list_volumes)"
  while IFS= read -r vol; do
    [[ -z "$vol" ]] && continue
    if ! grep -Fqx "$vol" <<<"$baseline"; then
      echo "$vol"
      return 0
    fi
  done <<<"$current"
  return 1
}

wait_for_mount() {
  local baseline="$1"
  local elapsed=0
  local found
  while (( elapsed < MOUNT_WAIT_SEC )); do
    if found="$(detect_new_mount "$baseline")"; then
      echo "$found"
      return 0
    fi
    sleep "$MEDIA_POLL_SEC"
    elapsed=$((elapsed + MEDIA_POLL_SEC))
  done
  return 1
}

while true; do
  baseline_volumes="$(list_volumes)"
  echo
  echo "Insert disc, then press Enter (or type q to quit):"
  read -r answer
  if [[ "${answer}" == "q" ]]; then
    break
  fi

  echo "Waiting for media..."
  wait_for_media

  mount_path=""
  if mount_path="$(wait_for_mount "$baseline_volumes")"; then
    echo "Detected mounted disc path: $mount_path"
  else
    echo "No new mount path detected within ${MOUNT_WAIT_SEC}s; continuing (audio CD is likely)."
  fi

  echo "Detecting disc type..."
  detect_json="$(python3 scripts/disc_archive.py detect || true)"
  echo "$detect_json"
  disc_type="$(python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("disc_type",""))
except Exception:
    print("")
' <<<"$detect_json")"

  case "$disc_type" in
    audio_cd)
      # Important: do NOT pass --mount for audio CDs; mounted "Audio CD" can be copied as data otherwise.
      python3 scripts/disc_archive.py archive --config "$CONFIG_PATH" --disc-type audio_cd
      ;;
    dvd_video|data_disc)
      if [[ -n "$mount_path" ]]; then
        python3 scripts/disc_archive.py archive --config "$CONFIG_PATH" --disc-type "$disc_type" --mount "$mount_path"
      else
        python3 scripts/disc_archive.py archive --config "$CONFIG_PATH" --disc-type "$disc_type"
      fi
      ;;
    *)
      # Fallback to default behavior when detection is unclear.
      if [[ -n "$mount_path" ]]; then
        python3 scripts/disc_archive.py archive --config "$CONFIG_PATH" --mount "$mount_path"
      else
        python3 scripts/disc_archive.py archive --config "$CONFIG_PATH"
      fi
      ;;
  esac

  echo "Done. Auto-eject may have run (depending on config/flags)."
done
