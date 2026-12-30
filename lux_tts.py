"""Render local LuxTTS audio and apply pitch-preserving playback speed."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import wave

import runtime


VOICE_CODES = ("zh-CN-XiaoyiNeural", "zh-CN-XiaoxiaoNeural")
RUN_LOCK = threading.Lock()
PART_FILE = re.compile(r"p(\d{5,})-[0-9a-f]{12}\.json")
PART_VERSION = "novel-lux-pcm-v1"


class LuxYield(Exception):
    """The queue requested a pause at a successfully persisted boundary."""


def validate_speed(value):
    try:
        speed = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError("LuxTTS 语速需要是 0.5 到 2.0 的数字。") from error
    if not math.isfinite(speed) or not 0.5 <= speed <= 2.0:
        raise ValueError("LuxTTS 语速需要是 0.5 到 2.0 的数字。")
    return speed


def digest(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _runtime_paths_at(root):
    if root.name.casefold() == "app" and (root.parent / "runtime").is_dir():
        root = root.parent
    workers = (root / "app/voice/lux_worker.py", root / "voice/lux_worker.py")
    worker = next((path for path in workers if path.is_file()), None)
    python = root / "runtime/game-ocr/py312/python.exe"
    engine = root / "runtime/lux-tts"
    if worker is None or not python.is_file() or not engine.is_dir():
        raise ValueError("LuxTTS 运行目录缺少 Python、工作进程或模型。")
    return root, python, worker, engine


def runtime_paths(directory=None):
    """Resolve portable assets on each use; an empty setting means bundled runtime."""
    base = Path(runtime.BASE_DIR).resolve()
    if directory is None or isinstance(directory, str) and not directory.strip():
        for candidate in (base / "lux-runtime", base.parent / "lux-runtime"):
            try:
                return _runtime_paths_at(candidate.resolve(strict=True))
            except (OSError, ValueError):
                continue
        raise ValueError("未找到随包 LuxTTS 运行环境，请完整解压测试包并保留 lux-runtime 目录，或选择完整运行环境目录。")
    root = Path(directory).expanduser()
    if not root.is_absolute():
        root = base / root
    try:
        return _runtime_paths_at(root.resolve(strict=True))
    except OSError as error:
        raise ValueError("所选 LuxTTS 运行环境目录不存在或不可访问。") from error


def reference_profile(config):
    voice = config.get("voice")
    if config.get("use_random_voice", True):
        choices = [item for item in config.get("random_voices", VOICE_CODES) if item in VOICE_CODES]
        voice = secrets.choice(choices or VOICE_CODES)
    voice = voice or VOICE_CODES[0]
    if config.get("lux_reference_path"):
        path = Path(config["lux_reference_path"]).expanduser().resolve(strict=True)
        expected = config.get("lux_reference_sha256")
    else:
        if voice not in VOICE_CODES:
            raise ValueError("请给选中的 LuxTTS 音色配置参考音频。")
        assets = Path(config.get("lux_assets_dir") or Path(__file__).with_name("lux-voices"))
        manifest = json.loads((assets / "profiles.json").read_text(encoding="utf-8-sig"))
        profile = manifest["profiles"][voice]
        path = (assets / profile["reference"]).resolve(strict=True)
        expected = profile.get("sha256")
    if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("LuxTTS 参考音频不存在或超过 32 MB。")
    with wave.open(str(path), "rb") as wav:
        if (wav.getsampwidth() != 2 or wav.getnchannels() not in (1, 2)
                or not 8000 <= wav.getframerate() <= 192000 or wav.getnframes() <= 0):
            raise ValueError("LuxTTS 参考音频需要是有效的 PCM16 WAV。")
    actual = digest(path)
    if expected and actual.casefold() != str(expected).casefold():
        raise ValueError("LuxTTS 参考音频的指纹已变化。")
    return voice, path, actual


def split_text(text, maximum=115):
    """Prefer punctuation, but balance the final two parts by *spoken* length."""
    if not isinstance(text, str) or not text.strip() or "\0" in text or maximum < 1:
        raise ValueError("LuxTTS 待合成文本为空或包含无效字符。")
    remaining = sum(ch.isalnum() for ch in text)
    if not remaining:
        raise ValueError("LuxTTS 没有可朗读的文字。")
    minimum = max(1, min(12, maximum // 4))
    if len(text) > maximum:
        # Extremely long pause marks can force the worker to speak a single word
        # or even a punctuation-only segment. Compact only that kind of run in
        # the model input. The original text remains in the plan fingerprint.
        pause_limit = 8 if remaining < minimum * 2 else max(8, maximum // 2)
        pauses = re.compile(r"[\s。！？；，、：…—.!?,~～·\-]{" + str(pause_limit) + r",}")
        text = pauses.sub(lambda m: "".join(dict.fromkeys(m[0][:-1])) + m[0][-1], text)
    start, result = 0, []
    while len(text) - start > maximum:
        # A one-character tail followed by quotes or newlines can look long
        # enough yet produce too few decoder frames. Never pad with spoken words.
        words = 0
        options = []
        for end in range(start + 1, start + maximum + 1):
            char = text[end - 1]
            words += char.isalnum()
            if words and words < remaining:
                options.append((end, words, char in "。！？；，、：\n"))
        if not options:
            # A run of blank lines may extend beyond the worker limit.
            compact = re.sub(r"\s+", " ", text[start:]).strip()
            if len(compact) >= len(text) - start:
                raise ValueError("LuxTTS 分段中连续符号过长，已保留文本。")
            result.extend(split_text(compact, maximum))
            break
        if remaining - words < minimum:
            # Split near the middle instead of leaving an unusable final part.
            cut, count, _ = min(options, key=lambda p: (abs(remaining - 2 * p[1]), not p[2]))
        else:
            cut, count, _ = max(options, key=lambda p: (
                p[1] >= minimum and p[0] - start >= maximum // 3 and p[2], p[0]))
        result.append(text[start:cut])
        start = cut
        remaining -= count
    else:
        result.append(text[start:])
    if re.sub(r"\s", "", "".join(result)) != re.sub(r"\s", "", text):
        raise RuntimeError("LuxTTS 分段完整性校验失败。")
    return result


class Worker:
    def __init__(self, paths, job, backend, stderr):
        _, python, worker, engine = paths
        cache = job / "cache"
        cache.mkdir()
        profile = job / "profile"
        profile.mkdir()
        windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        environment = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "SystemDrive") if key in os.environ}
        environment.update({key: str(profile) for key in ("TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")})
        environment.update(PATH=os.pathsep.join((str(python.parent), str(windows / "System32"))),
                           HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        if backend == "cpu":
            environment["CUDA_VISIBLE_DEVICES"] = "-1"
        elif os.environ.get("CUDA_VISIBLE_DEVICES"):
            environment["CUDA_VISIBLE_DEVICES"] = os.environ["CUDA_VISIBLE_DEVICES"]
        self.lines = queue.Queue()
        self.process = subprocess.Popen(
            [str(python), "-I", "-B", "-S", "-X", "utf8", str(worker), "--engine-root", str(engine),
             "--job-root", str(job), "--compute-cache", str(cache), "--backend", backend, "--threads", "4"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, encoding="utf-8",
            cwd=job, env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def request(self, payload, timeout):
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError("LuxTTS 本地合成超时，已保留文本。") from error
        if line is None:
            raise RuntimeError("LuxTTS 工作进程提前退出。")
        response = json.loads(line)
        if response.get("id") != payload["id"] or response.get("ok") is not True:
            raise RuntimeError(str(response.get("error") or "LuxTTS 本地合成失败。"))

    def close(self):
        try:
            self.process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        self.process.stdout.close()


def _ordinary(path, folder=False):
    info = path.lstat()
    ok = stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not ok or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise ValueError("LuxTTS 断点文件或目录不安全。")
    return info


def _safe_folder(path, create=False):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("LuxTTS 断点目录必须是绝对路径。")
    for item in (*reversed(path.parents), path):
        try:
            _ordinary(item, folder=True)
        except FileNotFoundError:
            if not create:
                raise
            item.mkdir(exist_ok=True)
            _ordinary(item, folder=True)


def _checked_wave(path, expected=None):
    """Validate the exact bytes that will be cached or merged, including the PCM body."""
    try:
        if _ordinary(path).st_size > 64 * 1024 * 1024:
            raise RuntimeError("LuxTTS 音频段过大。")
        raw = path.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        if expected is not None and checksum != expected:
            raise RuntimeError("LuxTTS 音频段校验失败。")
        with wave.open(io.BytesIO(raw), "rb") as source:
            if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, 48000):
                raise RuntimeError("LuxTTS 音频段格式异常。")
            frames = source.getnframes()
            pcm = source.readframes(frames)
            if not frames or len(pcm) != frames * 2:
                raise RuntimeError("LuxTTS 音频段数据不完整。")
            if not any(abs(value) >= 32 for value in memoryview(pcm).cast("h")):
                raise RuntimeError("LuxTTS 返回了静音音频段。")
    except (EOFError, wave.Error, FileNotFoundError) as error:
        raise RuntimeError("LuxTTS 返回了无效音频段。") from error
    return raw, pcm, checksum


def _matching_parts(folder, plan=None):
    """Ignore orphaned, redirected, damaged and unrelated files without deleting them."""
    _safe_folder(folder)
    for marker in folder.iterdir():
        match = PART_FILE.fullmatch(marker.name)
        if not match:
            continue
        audio = marker.with_suffix(".wav")
        try:
            marker_info = _ordinary(marker)
            if marker_info.st_size > 1024:
                continue
            meta = json.loads(marker.read_text(encoding="ascii"))
            if not isinstance(meta, dict) or set(meta) != {"format", "index", "plan", "audio_sha256"}:
                continue
            index = meta["index"]
            if (meta["format"] != PART_VERSION or type(index) is not int or index != int(match[1])
                    or not re.fullmatch("[a-f0-9]{64}", meta["plan"])
                    or not re.fullmatch("[a-f0-9]{64}", meta["audio_sha256"])
                    or (plan is not None and plan != meta["plan"])):
                continue
            audio_info = _ordinary(audio)
            _checked_wave(audio, meta["audio_sha256"])
        except (ValueError, TypeError, RuntimeError, OSError):
            continue
        yield index, audio, meta["audio_sha256"], audio_info, marker_info


def clear_checkpoints(folder):
    """Called only after final delivery. Never remove directories recursively."""
    if not folder:
        return
    root = Path(folder)
    try:
        removed = False
        for _, audio, _, audio_info, marker_info in _matching_parts(root):
            marker = audio.with_suffix(".json")
            _safe_folder(root)
            for file, prior in ((audio, audio_info), (marker, marker_info)):
                current = _ordinary(file)
                if (not os.path.samestat(prior, current) or prior.st_mtime_ns != current.st_mtime_ns
                        or prior.st_size != current.st_size):
                    break
            else:
                audio.unlink()
                marker.unlink()
                removed = True
        if removed:
            root.rmdir()  # Only if empty. Other engines and unrecognised files stay in place.
    except (ValueError, OSError):
        pass  # Never turn a completed book into a retry because of cleanup.


class _Parts:
    def __init__(self, text, voice, reference_hash, config):
        self.chunks = split_text(text)
        self.plan = hashlib.sha256(json.dumps(
            [PART_VERSION, voice, reference_hash, text, self.chunks], ensure_ascii=False,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        self.done = {}
        self.folder = Path(config["_checkpoint_dir"]) if config.get("_checkpoint_dir") else None
        if self.folder:
            _safe_folder(self.folder, create=True)
            for index, path, checksum, _, _ in _matching_parts(self.folder, self.plan):
                if index < len(self.chunks):
                    self.done[index] = (path, checksum)

    def save(self, index, clip):
        raw, _, checksum = _checked_wave(clip)
        if self.folder:
            _safe_folder(self.folder)
            clip = self.folder / f"p{index:05d}-{secrets.token_hex(6)}.wav"
            marker = clip.with_suffix(".json")
            meta = {"format": PART_VERSION, "index": index, "plan": self.plan, "audio_sha256": checksum}
            # A marker is usable only once its WAV is durable and its entire JSON validates.
            # Exclusive creation leaves earlier progress untouched, even after a crash.
            for target, data in ((clip, raw), (marker, json.dumps(meta).encode("ascii"))):
                with target.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
        self.done[index] = (clip, checksum)

    def first_missing(self):
        return next((i for i in range(len(self.chunks)) if i not in self.done), len(self.chunks))

    def merge(self, output):
        if len(self.done) != len(self.chunks):
            raise RuntimeError("LuxTTS 仍有未完成的音频段。")
        if self.folder:
            _safe_folder(self.folder)
        ordered = [self.done[i] for i in range(len(self.chunks))]
        merge_wave([p for p, _ in ordered], output, [h for _, h in ordered])


def merge_wave(parts, output, checksums=None):
    with wave.open(str(output), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(48000)
        for index, path in enumerate(parts):
            _, pcm, _ = _checked_wave(Path(path), checksums[index] if checksums else None)
            if index:
                target.writeframes(b"\0\0" * 4800)
            target.writeframes(pcm)


def encode_mp3(source_wav, destination, speed, ffmpeg=None):
    speed = validate_speed(speed)
    if ffmpeg is None:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-n", "-i", str(source_wav),
                    "-af", f"atempo={speed:.8g}", "-c:a", "libmp3lame", "-b:a", "96k",
                    "-ar", "48000", "-ac", "1", "-f", "mp3", str(destination)],
                   check=True, capture_output=True, timeout=180)
    subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-i", str(destination),
                    "-f", "null", "-"], check=True, capture_output=True, timeout=180)
    if Path(destination).stat().st_size < 128:
        raise RuntimeError("LuxTTS MP3 输出为空。")


def _progress(config, backend, current, total, message):
    report = config.get("_voice_progress")
    if report:
        report("LuxTTS GPU" if backend == "cuda" else "LuxTTS CPU", current, total, message)


def _yield_if_due(config):
    check = config.get("_voice_yield")
    if check and check():
        raise LuxYield("已在分段边界暂停配音。")


def _failure_note(error, job):
    """Only pass known categories to the page, never raw traceback or book text."""
    if isinstance(error, TimeoutError):
        return "超时"
    if isinstance(error, BrokenPipeError) or "提前退出" in str(error):
        return "失败（工作进程退出）"
    if isinstance(error, json.JSONDecodeError):
        return "失败（工作进程响应异常）"
    if "音频段" in str(error):
        return "失败（音频段无效）"
    # The worker may return just “生成语音失败” while stderr has the precise cause.
    diagnostic = str(error).lower().encode("utf-8", errors="ignore")
    try:
        path = job / "worker-stderr.txt"
        size = _ordinary(path).st_size
        with path.open("rb") as stream:
            stream.seek(max(0, size - 8192))
            diagnostic += stream.read(8192).lower()
    except (OSError, ValueError):
        pass
    if (b"kernel size can't be greater than actual input size" in diagnostic
            or (b"calculated padded input size" in diagnostic and b"kernel size" in diagnostic)):
        return "失败（模型解码输入过短）"
    if b"out of memory" in diagnostic:
        return "失败（内存或显存不足）"
    return "失败（模型未完成合成）"


def render_backend(paths, reference, parts, job, backend, reference_hash, config):
    job.mkdir()
    total = len(parts.chunks)
    first = parts.first_missing()
    combined = job / "combined.wav"
    if first == total:
        _progress(config, backend, total, total, "所有音频段已校验，直接合并")
        parts.merge(combined)
        return combined
    _yield_if_due(config)
    _progress(config, backend, first + 1, total, f"正在加载模型，已有 {len(parts.done)} 段通过校验")
    copied = job / "reference.wav"
    shutil.copyfile(reference, copied)
    if digest(copied) != reference_hash:
        raise ValueError("LuxTTS 参考音频发生变化，请核对后重试。")
    with (job / "worker-stderr.txt").open("wb") as stderr:
        worker = Worker(paths, job, backend, stderr)
        try:
            worker.request({"id": "warm", "op": "warm"}, 360)
            if callable(config.get("_model_ready")):
                config["_model_ready"]()
            for index, chunk in enumerate(parts.chunks):
                if index in parts.done:
                    continue
                _yield_if_due(config)
                _progress(config, backend, index + 1, total, f"正在合成，已完成 {len(parts.done)} 段")
                clip = job / f"{index:05d}.wav"
                worker.request({"id": str(index), "text": chunk, "reference": str(copied), "output": str(clip)}, 210)
                parts.save(index, clip)
        finally:
            worker.close()
    _progress(config, backend, total, total, "分段已完成，正在校验并合并")
    parts.merge(combined)
    return combined


def synthesize(text, output_path, config):
    """Write a new MP3 using one fixed profile, local inference and atempo speed."""
    speed = validate_speed(config.get("lux_speed", 1.0))
    voice, reference, reference_hash = reference_profile(config)
    paths = runtime_paths(config.get("lux_runtime_dir"))
    backend = config.get("lux_backend", "auto")
    if backend not in ("auto", "cuda", "cpu"):
        raise ValueError("LuxTTS 后端需要是 auto、cuda 或 cpu。")
    output = Path(output_path).resolve()
    if not output.parent.is_dir():
        raise FileNotFoundError("LuxTTS 输出目录不存在。")
    if output.exists():
        raise FileExistsError("LuxTTS 输出文件已存在。")
    # Selecting one voice here keeps every part of a complete book consistent.
    has_cuda = (paths[3] / "gpu-deps").is_dir() and (paths[3] / "weights/luxtts/model.pt").is_file()
    backends = ("cuda", "cpu") if backend == "auto" and has_cuda else ("cpu",) if backend == "auto" else (backend,)
    with RUN_LOCK, tempfile.TemporaryDirectory(prefix="lux-render-", dir=output.parent) as temporary:
        root = Path(temporary)
        parts = _Parts(text, voice, reference_hash, config)
        total = len(parts.chunks)
        last_error = None
        for candidate in backends:
            try:
                combined = render_backend(paths, reference, parts, root / candidate, candidate,
                                          reference_hash, config)
            except (RuntimeError, TimeoutError, BrokenPipeError, json.JSONDecodeError) as error:
                last_error = error
                current = min(total, parts.first_missing() + 1)
                reason = _failure_note(error, root / candidate)
                device = "GPU" if candidate == "cuda" else "CPU"
                _progress(config, candidate, current, total,
                          f"{device} 第 {current} 段{reason}，已完成 {len(parts.done)} 段")
                if candidate == "cuda" and "cpu" in backends:
                    before_cpu = config.get("_before_cpu")
                    if before_cpu:
                        before_cpu()
                    _yield_if_due(config)
                continue
            _progress(config, candidate, total, total, "正在编码 MP3")
            encoded = root / "encoded.mp3"
            encode_mp3(combined, encoded, speed, config.get("lux_ffmpeg_path"))
            # Link a complete new file into place, refusing a concurrently occupied name.
            os.link(encoded, output)
            return voice
        raise RuntimeError("LuxTTS 本地配音失败，已保留待配音文本。") from last_error
