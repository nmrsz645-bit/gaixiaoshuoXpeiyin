"""Remove only disposable scratch files left behind by interrupted work."""

from __future__ import annotations

import logging
import os
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path

import lux_tts
from .file_utils import EXPIRED_OUTPUT_DIR
from .processor import voice_handoff_exists


RETENTION_SECONDS = 72 * 60 * 60
SCAN_INTERVAL_SECONDS = 60 * 60
_PUBLISH_COPY = re.compile(r"\.([0-9a-f]{32})\.publishing")
_AUDIO_TEMP = re.compile(r"[0-9a-f]{32}\.mp3\.tmp|\.[0-9a-f]{32}\.[0-9a-f]{32}\.trim\.mp3")
_RENDER_DIR = re.compile(r"lux-render-[a-z0-9_]{8}")
_RENDER_SUBDIR = re.compile(
    r"(?:cpu|cuda)(?:/(?:cache(?:/[a-zA-Z0-9_.-]+)?|profile|lux-worker-[a-z0-9_]{8}(?:/cache|/profile)?))?"
)
_RENDER_FILE = re.compile(
    r"encoded\.mp3|(?:cpu|cuda)/(?:[0-9]{5,}\.wav|combined\.wav|reference\.wav|"
    r"worker-stderr\.txt|lux-out-[a-z0-9_]{8}\.part|cache/.+\.nb[ci])"
)
_PROTECTED = {
    EXPIRED_OUTPUT_DIR, ".rewrite-processing", ".voice-processing", ".rewrite-work",
    ".voice-receipts", ".voice-handoffs", ".rewrite-queue-names", "lux-custom-voices", "原文备份",
}


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _plain_directory(path: Path) -> bool:
    # A user-selected output path may itself traverse a Windows junction.
    for parent in reversed((path, *path.parents)):
        if parent.name.casefold() in _PROTECTED or parent.name == "..":
            return False
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link(info):
            return False
    return True


def _old(info: os.stat_result, cutoff: float) -> bool:
    return max(info.st_mtime, getattr(info, "st_birthtime", info.st_mtime)) < cutoff


def _handed_off(queue: Path, job_id: str) -> bool:
    receipt = queue / ".voice-handoffs" / f"{job_id}.json"
    if _is_link(receipt.parent.lstat()):
        return False
    info = receipt.lstat()
    return stat.S_ISREG(info.st_mode) and not _is_link(info) and voice_handoff_exists(queue, job_id)


def _unlink_unchanged(path: Path, original: os.stat_result) -> int:
    if not _plain_directory(path.parent):
        return 0
    current = path.lstat()
    if (
        not stat.S_ISREG(current.st_mode) or _is_link(current) or current.st_nlink != 1
        or not os.path.samestat(original, current)
        or original.st_mtime_ns != current.st_mtime_ns
        or original.st_ctime_ns != current.st_ctime_ns
        or original.st_size != current.st_size
    ):
        return 0
    path.unlink()
    return 1


def _clean_render(root: Path, cutoff: float, stopped: Callable[[], bool]) -> int:
    # A render can reuse early segments until its last segment has finished.
    # Require the entire job to be idle, including the worker's private cache.
    if lux_tts.RUN_LOCK.locked() or not _plain_directory(root) or not _old(root.lstat(), cutoff):
        return 0
    folders = [root]
    files = {}
    for folder in folders:
        for path in folder.iterdir():
            if stopped():
                return 0
            info = path.lstat()
            if _is_link(info) or not _old(info, cutoff):
                return 0
            relative = path.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                if not _RENDER_SUBDIR.fullmatch(relative):
                    return 0
                folders.append(path)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _RENDER_FILE.fullmatch(relative):
                files[path] = info
            else:
                return 0
    if not any(
        root / backend / "reference.wav" in files and root / backend / "worker-stderr.txt" in files
        for backend in ("cpu", "cuda")
    ):
        return 0
    # Leave the identifying pair in place if a segment is busy or cleanup stops.
    markers = {"worker-stderr.txt", "reference.wav"}
    removed = 0
    try:
        for path in sorted(files, key=lambda item: item.name in markers):
            if stopped() or lux_tts.RUN_LOCK.locked() or not _unlink_unchanged(path, files[path]):
                return removed
            removed += 1
        for folder in reversed(folders):
            if _plain_directory(folder):
                folder.rmdir()  # Only empty scratch directories, never a recursive delete.
    except OSError:
        logging.debug("暂时无法清理 LuxTTS 临时目录：%s", root, exc_info=True)
    return removed


def cleanup_stale_temps(queue: Path, output: Path, preview: Path, stopped: Callable[[], bool]) -> int:
    cutoff = time.time() - RETENTION_SECONDS
    staging = output / ".voice-staging"
    removed = 0
    for folder in (queue, staging, preview):
        try:
            if stopped() or not _plain_directory(folder):
                continue
            for path in folder.iterdir():
                if stopped():
                    return removed
                try:
                    if folder == queue:
                        match = _PUBLISH_COPY.fullmatch(path.name)
                        if not match or not _handed_off(queue, match.group(1)):
                            continue
                    elif _RENDER_DIR.fullmatch(path.name):
                        removed += _clean_render(path, cutoff, stopped)
                        continue
                    elif folder != staging or not _AUDIO_TEMP.fullmatch(path.name):
                        continue
                    info = path.lstat()
                    if _old(info, cutoff) and not stopped():
                        removed += _unlink_unchanged(path, info)
                except (OSError, ValueError):
                    logging.debug("跳过无法确认或正在使用的临时文件：%s", path, exc_info=True)
        except FileNotFoundError:
            continue
        except OSError:
            logging.debug("临时目录暂时无法检查：%s", folder, exc_info=True)
    return removed
