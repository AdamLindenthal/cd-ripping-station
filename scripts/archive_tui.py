#!/usr/bin/env python3
"""
Simple TUI wrapper for disc archive workflow.

Features:
- Enter-to-process loop (insert disc -> Enter)
- media wait + mount detection
- disc type detection
- safe archive invocation (force audio_cd mode when detected)
- live output streaming
- per-session summary
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


IGNORE_VOLUMES = {"Macintosh HD", "Macintosh HD - Data"}


@dataclass
class RunRecord:
    started_at: str
    disc_type: str
    status: str
    mode: str = ""
    destination: str = ""
    message: str = ""


@dataclass
class SessionState:
    runs: list[RunRecord] = field(default_factory=list)
    ok_count: int = 0
    err_count: int = 0
    audio_count: int = 0
    data_count: int = 0
    dvd_count: int = 0

    def add(self, rec: RunRecord) -> None:
        self.runs.append(rec)
        if rec.status == "ok":
            self.ok_count += 1
        else:
            self.err_count += 1
        if rec.mode == "audio_cd":
            self.audio_count += 1
        elif rec.mode == "data_disc":
            self.data_count += 1
        elif rec.mode == "dvd_video":
            self.dvd_count += 1


def now_hms() -> str:
    return time.strftime("%H:%M:%S")


def list_volumes() -> list[Path]:
    root = Path("/Volumes")
    if not root.exists():
        return []
    items = []
    for p in root.iterdir():
        if p.is_dir() and p.name not in IGNORE_VOLUMES:
            items.append(p)
    return sorted(items, key=lambda x: x.name.lower())


def has_media() -> bool:
    drutil = shutil_which("drutil")
    if not drutil:
        return True
    try:
        proc = subprocess.run([drutil, "status"], text=True, capture_output=True, timeout=5, check=False)
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return "No Media" not in out
    except Exception:
        return True


def wait_for_media(poll_sec: int) -> None:
    while not has_media():
        time.sleep(max(1, poll_sec))


def wait_for_new_mount(baseline: list[Path], poll_sec: int, wait_sec: int) -> Optional[Path]:
    baseline_set = {str(p) for p in baseline}
    deadline = time.time() + max(0, wait_sec)
    while time.time() < deadline:
        for p in list_volumes():
            if str(p) not in baseline_set:
                return p
        time.sleep(max(1, poll_sec))
    return None


def shutil_which(cmd: str) -> Optional[str]:
    from shutil import which

    return which(cmd)


def run_json_command(cmd: list[str]) -> tuple[int, Optional[dict], str]:
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    text = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    parsed = parse_last_json(text)
    return proc.returncode, parsed, text


def parse_last_json(text: str) -> Optional[dict]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].lstrip().startswith("{"):
            candidate = "\n".join(lines[i:])
            try:
                return json.loads(candidate)
            except Exception:
                continue
    return None


def stream_command(cmd: list[str]) -> tuple[int, Optional[dict], list[str]]:
    proc = subprocess.Popen(
        cmd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=1,
        universal_newlines=True,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        lines.append(line)
        print(line, flush=True)
    rc = proc.wait()
    parsed = parse_last_json("\n".join(lines))
    return rc, parsed, lines


def print_header(state: SessionState, config: Path) -> None:
    print("")
    print("=== Disc Archive TUI ===")
    print(f"Config: {config}")
    print(
        f"Runs: {len(state.runs)} | ok={state.ok_count} err={state.err_count} | "
        f"audio={state.audio_count} data={state.data_count} dvd={state.dvd_count}"
    )
    if state.runs:
        print("Recent:")
        for rec in state.runs[-5:]:
            extra = f" -> {rec.destination}" if rec.destination else ""
            msg = f" ({rec.message})" if rec.message else ""
            print(f"- [{rec.started_at}] {rec.disc_type} => {rec.status}/{rec.mode}{extra}{msg}")
    print("")


def build_archive_cmd(config: Path, disc_type: str, mount_path: Optional[Path]) -> list[str]:
    cmd = ["python3", "scripts/disc_archive.py", "archive", "--config", str(config)]
    if disc_type == "audio_cd":
        # Never pass --mount for audio CDs; mounted "Audio CD" paths can be copied as data.
        cmd += ["--disc-type", "audio_cd"]
        return cmd
    if disc_type in {"data_disc", "dvd_video"}:
        cmd += ["--disc-type", disc_type]
        if mount_path:
            cmd += ["--mount", str(mount_path)]
        return cmd
    return cmd


def main() -> int:
    p = argparse.ArgumentParser(description="Terminal UI for disc archive workflow")
    p.add_argument("--config", default="config.toml", help="Path to config.toml")
    p.add_argument("--media-poll-sec", type=int, default=2, help="Polling interval for media presence")
    p.add_argument("--mount-wait-sec", type=int, default=25, help="Wait for new mount path")
    args = p.parse_args()

    config = Path(args.config).expanduser()
    if not config.exists():
        print(f"Config not found: {config}", file=sys.stderr)
        return 2

    state = SessionState()
    while True:
        baseline = list_volumes()
        print_header(state, config)
        ans = input("Insert disc, then press Enter (q to quit): ").strip().lower()
        if ans == "q":
            break

        print("Waiting for media...")
        wait_for_media(args.media_poll_sec)
        mount_path = wait_for_new_mount(baseline, args.media_poll_sec, args.mount_wait_sec)
        if mount_path:
            print(f"Detected mounted disc path: {mount_path}")
        else:
            print(f"No new mount path detected within {args.mount_wait_sec}s; continuing (audio CD is likely).")

        print("Detecting disc type...")
        det_cmd = ["python3", "scripts/disc_archive.py", "detect"]
        rc_det, det_json, det_text = run_json_command(det_cmd)
        if det_json:
            print(json.dumps(det_json, indent=2, ensure_ascii=True))
            disc_type = str(det_json.get("disc_type", ""))
        else:
            print(det_text.strip() or "(no detect output)")
            disc_type = ""

        archive_cmd = build_archive_cmd(config, disc_type, mount_path)
        print("Running archive:")
        print(" ".join(archive_cmd))
        rc, parsed, _ = stream_command(archive_cmd)
        status = "ok"
        mode = ""
        destination = ""
        message = ""
        if parsed:
            status = str(parsed.get("status", "error"))
            mode = str(parsed.get("mode", ""))
            destination = str(parsed.get("destination", ""))
            if status != "ok":
                message = str(parsed.get("error", "archive failed"))
        else:
            status = "ok" if rc == 0 else "error"
            message = f"archive exit={rc}"

        state.add(
            RunRecord(
                started_at=now_hms(),
                disc_type=disc_type or "unknown",
                status=status,
                mode=mode,
                destination=destination,
                message=message,
            )
        )
        print("Done.")

    print("Exiting TUI.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

