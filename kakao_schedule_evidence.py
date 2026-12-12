"""Manage only the native screenshots created for one submission attempt."""
from __future__ import annotations

from pathlib import Path
import re
import stat
import time
import uuid

from kakao_app_paths import LOG_DIR


_CAPTURE = re.compile(r"[0-9]{5,}-[\w.-]+\.png")
_ATTEMPT = re.compile(r"registration-[0-9a-f]{32}")
_MARKER = ".kakaosender-reservation"
_RETENTION = 7 * 24 * 60 * 60


def _ordinary(path: Path) -> bool:
    info = path.lstat()
    return not stat.S_ISLNK(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def begin_evidence(output: Path) -> Path:
    folder = output / f"registration-{uuid.uuid4().hex}"
    folder.mkdir(parents=True, exist_ok=False)
    (folder / _MARKER).write_text(folder.name, encoding="ascii")
    return folder


def clear_evidence(folder: Path, *, expired_before: float | None = None) -> None:
    """Leave unknown files, links, receipt journals and unmarked folders alone."""
    try:
        if not _ATTEMPT.fullmatch(folder.name) or not _ordinary(folder):
            return
        marker = folder / _MARKER
        if not _ordinary(marker) or marker.stat().st_size > 128:
            return
        if marker.read_text(encoding="ascii") != folder.name:
            return
        if expired_before is not None and marker.stat().st_mtime > expired_before:
            return
        for path in folder.iterdir():
            if path.name == "events.jsonl" or _CAPTURE.fullmatch(path.name):
                if _ordinary(path) and path.is_file():
                    path.unlink()
        marker.unlink()
        folder.rmdir()
    except (OSError, UnicodeError):
        # A locked image must never turn a confirmed submission into a failure.
        return


def expire_evidence(output: Path) -> None:
    """Expire failed attempts on the next run, including interrupted attempts."""
    cutoff = time.time() - _RETENTION
    try:
        root = LOG_DIR / "reservations"
        if output.parent == root and re.fullmatch(r"[0-9a-f]{32}", output.name):
            if not _ordinary(root):
                return
            runs = (p for p in root.iterdir() if re.fullmatch(r"[0-9a-f]{32}", p.name))
        else:
            # A CLI output directory may be shared with unrelated files.
            runs = (output,)
        for run in runs:
            if _ordinary(run) and run.is_dir():
                for folder in run.glob("registration-*"):
                    clear_evidence(folder, expired_before=cutoff)
    except OSError:
        return
