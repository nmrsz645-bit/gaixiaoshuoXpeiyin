"""Bound Edge requests and cache *complete* independently verifiable MP3 segments."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path


# 7.3.1 splits SSML-escaped UTF-8 at 4096 bytes. Keep each call below that
# limit so one failed websocket never invalidates other requests in the book.
REQUEST_BYTES = 3072
MAX_AUDIO_BYTES = 32 * 1024 * 1024  # A single segment would last over 90 min.
_BREAKS = "。！？；，、：\n.!?;,"
_XML_COST = {"&": 5, "<": 4, ">": 4}


def _cut(text, start, end, preferred):
    # Stay close to the target without creating a fragment of a few characters.
    for pos in range(preferred, start + (preferred - start) * 2 // 3, -1):
        if text[pos - 1] in _BREAKS:
            return pos
    return min(preferred, end)


def split_text(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Edge 待配音文本为空。")
    parts = []
    start = 0
    while start < len(text):
        end = start
        size = 0
        while end < len(text):
            char = text[end]
            size += _XML_COST.get(char) or len(char.encode("utf-8"))
            if size > REQUEST_BYTES:
                break
            end += 1
        if end < len(text):
            target = (start + end) // 2 if len(text) - end < 50 else end
            end = _cut(text, start, end, target)
        # Long separators (blank lines, rows of dashes, chapter ornaments)
        # can fill a request on their own. Edge cannot return speech for one.
        # Keep punctuation/spacing in every fragment containing readable text.
        fragment = text[start:end]
        if any(c.isalnum() for c in fragment):
            parts.append(fragment)
        start = end
    if not parts:
        raise ValueError("Edge 待配音文本没有可朗读的文字或数字。")
    return parts


def smaller(part):
    """Subdivide at most once on a failed request, never drop a piece."""
    if len(part) < 120:
        return ()
    mid = _cut(part, 0, len(part), len(part) // 2)
    pieces = part[:mid], part[mid:]
    return pieces if all(any(c.isalnum() for c in p) for p in pieces) else ()


class BadAudio(RuntimeError):
    def __init__(self):
        super().__init__("Edge 未返回有效音频数据，响应为空或音频不完整。")


def verify_audio(data, frame_info):
    """All streams use Edge's raw mono MPEG-2 Layer III, 24 kHz, 48 kbps.

    A valid prefix alone is insufficient: a truncated last frame would break
    the following segment when concatenated. No container headers in the join.
    """
    if not 1024 <= len(data) <= MAX_AUDIO_BYTES or len(data) % 144:
        raise BadAudio()
    for index in range(0, len(data), 144):
        header = data[index:index + 4]
        if frame_info(header) != (144, 2, 24000) or header[3] & 0xC0 != 0xC0:
            raise BadAudio()


@contextmanager
def scratch(destination):
    """Use independent names. Never remove an existing temp file from a prior run."""
    path = Path(destination).parent / (uuid.uuid4().hex + ".mp3.tmp")
    with path.open("xb") as stream:
        try:
            yield stream
        finally:
            stream.close()
            path.unlink(missing_ok=True)


def publish(stream, destination):
    stream.close()
    if os.name == "nt":
        os.rename(stream.name, destination)  # refuses an occupied name on Windows
    else:
        os.link(stream.name, destination)


# An immutable cache file contains magic, the request digest, the MP3 digest
# and raw MP3 bytes. No source text, voice identifiers or filenames are stored.
_MAGIC = b"NovelEdge1\n"
_NAME = re.compile(r"([0-9a-f]{24})-[0-9a-f]{8}\.edge1")


def _folder(root, *, create):
    folder = Path(root).absolute() / "edge"
    for path in (*reversed(folder.parents), folder):
        if create and not path.exists():
            path.mkdir(exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise ValueError("Edge 断点路径不能经过链接。")
    return folder


def _verified(path, key=None):
    name = _NAME.fullmatch(path.name)
    if not name:
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 1024 or info.st_size > MAX_AUDIO_BYTES + len(_MAGIC) + 64):
        return None
    with path.open("rb") as f:
        if f.read(len(_MAGIC)) != _MAGIC:
            return None
        recorded, digest = f.read(32), f.read(32)
        if recorded.hex()[:24] != name[1] or (key is not None and key != recorded):
            return None
        audio = f.read()
    if len(audio) < 1024 or hashlib.sha256(audio).digest() != digest:
        return None
    return audio


class Cache:
    def __init__(self, text, config, frame_info):
        self.folder = _folder(config["_checkpoint_dir"], create=True) if config.get("_checkpoint_dir") else None
        self.frame_info = frame_info
        self.book = hashlib.sha256(json.dumps(
            [text, *[config.get(k) for k in ("voice", "rate", "volume", "pitch")]],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")).digest()

    def key(self, index, text):
        return hashlib.sha256(self.book + index.to_bytes(8, "big") + text.encode("utf-8")).digest()

    def get(self, index, text):
        if not self.folder:
            return None
        key = self.key(index, text)
        for path in self.folder.glob(key.hex()[:24] + "-*.edge1"):
            with suppress(OSError, BadAudio):
                audio = _verified(path, key)
                if audio:
                    verify_audio(audio, self.frame_info)
                    return audio
        return None

    def put(self, index, text, audio):
        if not self.folder:
            return
        key = self.key(index, text)
        path = self.folder / (key.hex()[:24] + "-" + uuid.uuid4().hex[:8] + ".edge1")
        # Incomplete writes cannot pass the digest check, even after a power loss.
        with path.open("xb") as f:
            f.write(_MAGIC + key + hashlib.sha256(audio).digest() + audio)
            f.flush()
            os.fsync(f.fileno())


def cleanup(root):
    """Only after successful delivery. Leave unknown, redirected and damaged files alone."""
    if not root:
        return
    with suppress(OSError, ValueError):
        folder = _folder(root, create=False)
        for path in folder.iterdir():
            with suppress(OSError):
                before = path.lstat()
                if _verified(path):
                    after = path.lstat()
                    if (os.path.samestat(before, after) and before.st_size == after.st_size
                            and before.st_mtime_ns == after.st_mtime_ns):
                        path.unlink()
        folder.rmdir()
