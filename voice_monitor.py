import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import runtime
from edge_request_policy import EDGE_GATE, EdgeRequestDeferred, throttle_delay
from novel_monitor.logging_setup import retained_file_handler
from novel_monitor.temp_cleanup import SCAN_INTERVAL_SECONDS, cleanup_stale_temps
from novel_monitor.file_utils import internal_queue_original_name, move_to_directory, recycle_expired_completed_file, same_title
from novel_monitor.banned_rules_guard import banned_rules_guard
from novel_monitor.deepseek_client import BannedRuleConfigError, find_banned_terms, load_banned_rules

BASE_DIR = runtime.BASE_DIR
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "voice_monitor.log"
STOP_PATH = BASE_DIR / "停止监控.flag"
RETRY_FAILED_PATH = BASE_DIR / "retry_failed.flag"
FAILED_ITEMS_PATH = BASE_DIR / "data" / "failed_items.json"
PID_PATH = BASE_DIR / "voice_monitor.pid"
START_TIME_PATH = BASE_DIR / "monitor_start_time.txt"
CURRENT_TASK_PATH = BASE_DIR / "current_task.txt"
RETRY_STATE = {}


class VoiceBannedTermError(ValueError):
    """A queued TXT cannot be voiced under the current banned-term rules."""


class VoiceNameOccupiedError(RuntimeError):
    """The original TXT title is still present in the completed output."""


class VoiceDeferred(Exception):
    """A safe stop between segments, not a failed delivery or a retry attempt."""

    def __init__(self, reason="turn"):
        self.reason = reason
        super().__init__(voice_error_message(self))


def voice_error_message(error):
    """The status panel and logs must never include the service URL or book text."""
    if isinstance(error, VoiceDeferred):
        return {
            "stop": "已停止，保留配音进度",
            "cpu": "显卡未完成，先处理其他书，稍后从断点转 CPU",
        }.get(error.reason, "已保存分段进度，先处理其他书")
    if isinstance(error, VoiceNameOccupiedError):
        return "同名成品仍在，本轮跳过这本书"
    if isinstance(error, (VoiceBannedTermError, BannedRuleConfigError)):
        return "请核对本地词表或违禁词设置"
    if isinstance(error, EdgeRequestDeferred):
        return f"Edge 暂缓请求，约 {error.seconds} 秒后再试"
    if throttle_delay(error) is not None:
        return "Edge 请求受限（429），等待服务恢复"
    if type(error).__name__ == "NoAudioReceived" or "Edge 未返回有效音频" in str(error):
        return "Edge 没有返回有效音频"
    if isinstance(error, TimeoutError):
        return "配音超时，已保留文本"
    if "Edge 与本地 LuxTTS" in str(error):
        return "Edge、LuxTTS 均未完成，已保留文本和有效分段"
    if "LuxTTS" in str(error):
        return "LuxTTS 合成未完成，请检查本地运行环境和音色"
    if isinstance(error, ValueError):
        return "请检查配音参数或文本格式"
    if isinstance(error, OSError):
        return "文件或网络读写异常，请检查目录、空间和连接"
    return "配音未完成，已保留文本"


def _show_progress(config, engine, message):
    notify = config.get("_voice_progress")
    if callable(notify):
        notify(engine, 0, 0, message)


def ensure_voice_text_allowed(text, config):
    rules_dir = Path(config.get("banned_rules_dir") or BASE_DIR / "改写")
    banned_terms, _replacements = load_banned_rules(rules_dir)
    remaining = find_banned_terms(text, banned_terms)
    if remaining:
        raise VoiceBannedTermError(f"待配音文本仍含指定违禁词，未生成音频：{'、'.join(remaining)}")


def voice_rules_dir(config):
    return Path(config.get("banned_rules_dir") or BASE_DIR / "改写")


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def audio_sha256(path):
    return file_sha256(path)
MIN_MP3_BYTES = 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000 if os.name == "nt" else 0)
MAX_COMPLETED_AUDIO_SECONDS = 59 * 60
TRIMMED_AUDIO_SECONDS = 35 * 60
TRIM_DURATION_TOLERANCE_SECONDS = 1.0
ALL_CHINESE_VOICES = [
    "zh-CN-XiaoxiaoNeural",
    "zh-CN-XiaoyiNeural",
    "zh-CN-YunjianNeural",
    "zh-CN-YunxiNeural",
    "zh-CN-YunxiaNeural",
    "zh-CN-YunyangNeural",
    "zh-CN-liaoning-XiaobeiNeural",
    "zh-CN-shaanxi-XiaoniNeural",
    "zh-HK-HiuGaaiNeural",
    "zh-HK-HiuMaanNeural",
    "zh-HK-WanLungNeural",
    "zh-TW-HsiaoChenNeural",
    "zh-TW-HsiaoYuNeural",
    "zh-TW-YunJheNeural",
]


def default_config():
    return {
        "input_dir": str(BASE_DIR / "文本档"),
        "output_dir": str(BASE_DIR / "完成"),
        "voice": "zh-CN-XiaoxiaoNeural",
        "engine": "edge",
        "use_random_voice": True,
        "random_voice_dir": str(BASE_DIR / "随机音色"),
        "preview_dir": str(BASE_DIR / "试听"),
        "random_voices": ["zh-CN-XiaoyiNeural", "zh-CN-XiaoxiaoNeural"],
        "rate": "+0%",
        "pitch": "+0Hz",
        "volume": "+0%",
        "edge_retry_count": 3,
        "edge_idle_timeout_seconds": 120,
        "poll_seconds": 5,
        "stable_seconds": 15,
        "max_terminal_failures": 3,
        "source_after_success": "move_to_output",
        "keep_text_after_voice": True,
        "delete_source": True,
        "extensions": [".txt"],
        "lux_runtime_dir": "",
        "lux_speed": 1.0,
        "lux_backend": "auto",
        "lux_voice": "zh-CN-XiaoxiaoNeural",
        "lux_use_random_voice": True,
        "lux_random_voices": ["zh-CN-XiaoyiNeural", "zh-CN-XiaoxiaoNeural"],
    }


def load_config(path=CONFIG_PATH):
    config = default_config()
    if path.exists():
        config.update(json.loads(path.read_text(encoding="utf-8-sig")))
    else:
        save_config(config, path)
    if config.get("engine") in {"aliyun", "edge_then_aliyun"}:
        config["engine"] = "edge"
    # The rewrite monitor and the voice worker must inspect the same directory.
    # Relative voice paths are anchored to the application config, not the process cwd.
    for key in ("input_dir", "output_dir"):
        configured = Path(config[key])
        if not configured.is_absolute():
            config[key] = str((Path(path).resolve().parent / configured).resolve())
    return config


def save_config(config, path=CONFIG_PATH):
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


def setup_logging():
    handlers = [retained_file_handler(LOG_PATH)]
    if not runtime.FROZEN:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


def ensure_dirs(config):
    Path(config["input_dir"]).mkdir(parents=True, exist_ok=True)
    Path(config["output_dir"]).mkdir(parents=True, exist_ok=True)
    Path(config.get("random_voice_dir", BASE_DIR / "随机音色")).mkdir(parents=True, exist_ok=True)
    Path(config.get("preview_dir", BASE_DIR / "试听")).mkdir(parents=True, exist_ok=True)
    voice_processing_dir(config).mkdir(parents=True, exist_ok=True)
    voice_failed_dir(config).mkdir(parents=True, exist_ok=True)
    voice_receipt_dir(config).mkdir(parents=True, exist_ok=True)
    voice_handoff_dir(config).mkdir(parents=True, exist_ok=True)


def voice_processing_dir(config):
    return Path(config["input_dir"]) / ".voice-processing"


def voice_failed_dir(config):
    return Path(config.get("voice_failed_dir") or Path(config["input_dir"]).parent / "配音失败")


def voice_receipt_dir(config):
    return Path(config["input_dir"]).parent / ".voice-receipts"


def voice_handoff_dir(config):
    return Path(config["input_dir"]) / ".voice-handoffs"


def _atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _cleanup_claim_dir(path):
    metadata = Path(path).parent / "claim.json"
    metadata.unlink(missing_ok=True)
    try:
        Path(path).parent.rmdir()
    except OSError:
        pass


def _claim_job_id(path):
    return rewrite_job_id(path)


def _cleanup_claim(path, config):
    # 改写端依靠 handoff 判断内部队列文件已经被配音端接管；该小回执必须持久保留。
    _cleanup_claim_dir(path)


def claim_text_file(path, config):
    path = Path(path)
    lock_path = path.with_name(path.name + ".claim.lock")
    lock_handle = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    task_dir = voice_processing_dir(config) / uuid.uuid4().hex
    try:
        task_dir.mkdir(parents=True, exist_ok=False)
        claimed = task_dir / path.name
        try:
            path.rename(claimed)
        except Exception:
            task_dir.rmdir()
            raise
        claim_metadata = task_dir / "claim.json"
        rewrite_id = rewrite_job_id(path) if internal_queue_original_name(path, Path(config["input_dir"])) else None
        handoff_path = voice_handoff_dir(config) / f"{rewrite_id}.json" if rewrite_id else None
        try:
            _atomic_write_json(
                claim_metadata,
                {
                    "owner_pid": os.getpid(),
                    "owner_image": Path(sys.executable).name.lower(),
                    "voice_claim_id": task_dir.name,
                    "claimed_path": str(claimed),
                    "created_at": datetime.now().isoformat(),
                },
            )
            if handoff_path:
                _atomic_write_json(
                    handoff_path,
                    {
                        "job_id": rewrite_id,
                        "voice_claim_id": task_dir.name,
                        "owner_pid": os.getpid(),
                        "owner_image": Path(sys.executable).name.lower(),
                        "original_path": str(path),
                        "claimed_path": str(claimed),
                        "created_at": datetime.now().isoformat(),
                    },
                )
        except Exception:
            try:
                move_to_directory(claimed, Path(config["input_dir"]))
            finally:
                if handoff_path:
                    handoff_path.unlink(missing_ok=True)
                _cleanup_claim_dir(claimed)
            raise
        return claimed
    finally:
        os.close(lock_handle)
        lock_path.unlink(missing_ok=True)


def release_claim(path, config):
    path = Path(path)
    input_dir = Path(config["input_dir"])
    target = input_dir / path.name
    if target.exists():
        logging.info("同名配音队列文件仍在，保留已领取任务等待：%s", target)
        return path
    try:
        released = path.rename(target)
    except FileExistsError:
        logging.info("同名配音队列文件刚被占用，保留已领取任务等待：%s", target)
        return path
    _cleanup_claim(path, config)
    return released


def recover_claimed_files(config):
    recovered = []
    processing = voice_processing_dir(config)
    handoffs = voice_handoff_dir(config)
    if not processing.exists():
        processing.mkdir(parents=True, exist_ok=True)
    handoffs.mkdir(parents=True, exist_ok=True)
    for lock_path in Path(config["input_dir"]).glob("*.claim.lock"):
        try:
            if lock_path.stat().st_mtime < time.time() - 60:
                lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    # handoff 是跨进程的持久幂等回执，不能因 claimed 文件已完成而删除。
    for path in processing.glob("*/*.txt"):
        metadata_path = path.parent / "claim.json"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
            owner_pid = int(metadata.get("owner_pid", 0))
            owner_image = str(metadata.get("owner_image", "")).lower()
            created_at = datetime.fromisoformat(metadata["created_at"])
            claim_age_seconds = max(0.0, (datetime.now() - created_at).total_seconds())
        except (FileNotFoundError, OSError, ValueError, TypeError, json.JSONDecodeError):
            owner_pid = 0
            owner_image = ""
            claim_age_seconds = float("inf")
        if (
            owner_pid
            and owner_pid != os.getpid()
            and claim_age_seconds < 24 * 60 * 60
            and is_process_running(owner_pid, owner_image or None)
        ):
            continue
        recovered.append(release_claim(path, config))
    for task_dir in processing.iterdir():
        if task_dir.is_dir():
            try:
                task_dir.rmdir()
            except OSError:
                pass
    return recovered


def request_stop(path=STOP_PATH):
    Path(path).write_text("stop", encoding="utf-8")


def clear_stop(path=STOP_PATH):
    Path(path).unlink(missing_ok=True)


def should_stop(path=STOP_PATH):
    return Path(path).exists()


def request_retry_failed(path=None):
    Path(path or RETRY_FAILED_PATH).write_text("retry", encoding="utf-8")


def consume_retry_failed(path=None):
    path = Path(path or RETRY_FAILED_PATH)
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True


def load_failed_items(path=None):
    path = Path(path or FAILED_ITEMS_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_failed_items(items, path=None):
    _atomic_write_json(path or FAILED_ITEMS_PATH, items)


def record_failed_item(text_path, path=None, attempts=None, terminal=None):
    items = load_failed_items(path)
    key = str(Path(text_path))
    item = items.get(key, {}) if isinstance(items.get(key), dict) else {}
    item["last_failed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if attempts is not None:
        item["attempts"] = max(0, int(attempts))
    if terminal is not None:
        item["terminal"] = bool(terminal)
    items[key] = item
    save_failed_items(items, path)


def failed_attempts(text_path, path=None):
    item = load_failed_items(path).get(str(Path(text_path)), {})
    try:
        return max(0, int(item.get("attempts", 0))) if isinstance(item, dict) else 0
    except (TypeError, ValueError):
        return 0


def clear_failed_item(text_path, path=None):
    items = load_failed_items(path)
    if str(Path(text_path)) in items:
        items.pop(str(Path(text_path)))
        save_failed_items(items, path)


def failed_item_count(config=None, path=None):
    items = load_failed_items(path)
    if not config:
        return len(items)
    input_dir = Path(config["input_dir"])
    return sum(Path(item).parent == input_dir and Path(item).exists() for item in items)


def write_monitor_pid(path=PID_PATH, pid=None):
    Path(path).write_text(str(pid or os.getpid()), encoding="utf-8")


def clear_monitor_pid(path=PID_PATH):
    Path(path).unlink(missing_ok=True)


def write_monitor_start_time(path=START_TIME_PATH, now=datetime.now):
    Path(path).write_text(now().strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")


def is_process_running(pid, expected_image=None):
    try:
        pid = int(pid)
    except ValueError:
        return False
    result = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="ignore",
        creationflags=NO_WINDOW,
    )
    if f'"{pid}"' not in result.stdout:
        return False
    return not expected_image or f'"{str(expected_image).lower()}"' in result.stdout.lower()


def is_monitor_running(path=PID_PATH):
    path = Path(path)
    if not path.exists():
        return False
    if is_process_running(path.read_text(encoding="utf-8").strip()):
        return True
    clear_monitor_pid(path)
    return False


def stop_monitor_process(path=PID_PATH, runner=subprocess.run):
    path = Path(path)
    if not path.exists():
        return False
    pid = path.read_text(encoding="utf-8").strip()
    if not pid:
        clear_monitor_pid(path)
        return False
    runner(
        ["taskkill", "/PID", pid, "/T", "/F"],
        capture_output=True,
        text=True,
        errors="ignore",
        creationflags=NO_WINDOW,
    )
    clear_monitor_pid(path)
    return True


def output_path_for(text_path, config):
    return completion_paths_for(text_path, config)[0]


def completed_text_path_for(text_path, config):
    return completion_paths_for(text_path, config)[1]


def rewrite_job_id(text_path):
    match = re.search(r"\.__rw_([0-9a-fA-F]{32})$", Path(text_path).stem)
    return match.group(1).lower() if match else None


def public_queue_name(text_path, config=None):
    path = Path(text_path)
    if config:
        original = internal_queue_original_name(path, Path(config["input_dir"]))
        if original:
            return original
    return path.name


def completion_paths_for(text_path, config):
    text_path = Path(public_queue_name(text_path, config))
    output_dir = Path(config["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / f"{text_path.stem}.mp3", output_dir / text_path.name


def existing_output_for(text_path, config, *, recycle_expired=False):
    text_path = Path(text_path)
    stem = Path(public_queue_name(text_path, config)).stem
    output_dir = Path(config["output_dir"])
    if not output_dir.exists():
        return None
    candidates = [
        path for path in output_dir.iterdir()
        if path.is_file() and path.suffix.lower() in {".mp3", ".txt"} and same_title(stem, path)
    ]
    if not candidates:
        return None
    receipt = _load_receipt(_receipt_path(text_path, read_text(text_path), config))
    owned_audio = Path(receipt["output_path"]) if receipt else None
    expected_audio = output_dir / f"{stem}.mp3"
    expected_text = output_dir / f"{stem}{text_path.suffix}"
    protected_dirs = None
    for path in candidates:
        if (path == expected_audio or (owned_audio and _same_path(path, owned_audio))) and receipt_owns_audio(path, receipt):
            continue
        if path == expected_text and receipt_owns_completed_text(path, receipt):
            continue
        if recycle_expired:
            if protected_dirs is None:
                rewrite_dir = voice_rules_dir(config)
                protected_dirs = (Path(config["input_dir"]), rewrite_dir, voice_failed_dir(config))
                try:
                    rewrite_input = (rewrite_dir / "检测.txt").read_text(encoding="utf-8-sig").strip()
                except FileNotFoundError:
                    rewrite_input = ""
                except (OSError, ValueError):
                    return path
                if rewrite_input:
                    protected_dirs += (Path(rewrite_input),)
            if recycle_expired_completed_file(path, protected_dirs, logging.getLogger(__name__)):
                continue
        return path
    return None


def _receipt_path(text_path, text, config):
    digest = hashlib.sha256((Path(text_path).name + "\0" + text).encode("utf-8")).hexdigest()
    return voice_receipt_dir(config) / f"{digest}.json"


def _save_receipt(path, data):
    _atomic_write_json(path, data)


def _load_receipt(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        required = {"output_path", "completed_text_path", "audio_ready"}
        return data if isinstance(data, dict) and required.issubset(data) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _mpeg_layer3_frame(header):
    if len(header) != 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
        return None
    version = (header[1] >> 3) & 0x03
    layer = (header[1] >> 1) & 0x03
    bitrate_index = (header[2] >> 4) & 0x0F
    sample_rate_index = (header[2] >> 2) & 0x03
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or sample_rate_index == 3:
        return None
    if version == 3:
        bitrates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
        sample_rates = (44100, 48000, 32000)
        coefficient = 144000
    else:
        bitrates = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
        sample_rates = (22050, 24000, 16000) if version == 2 else (11025, 12000, 8000)
        coefficient = 72000
    sample_rate = sample_rates[sample_rate_index]
    frame_length = coefficient * bitrates[bitrate_index] // sample_rate + ((header[2] >> 1) & 1)
    return frame_length, version, sample_rate


def _valid_mp3(path):
    path = Path(path)
    if not path.is_file():
        return False
    try:
        file_size = path.stat().st_size
        if file_size < MIN_MP3_BYTES:
            return False
        with path.open("rb") as audio:
            first_bytes = audio.read(10)
            start = 0
            if len(first_bytes) == 10 and first_bytes[:3] == b"ID3":
                tag_size = sum((first_bytes[index] & 0x7F) << shift for index, shift in zip(range(6, 10), (21, 14, 7, 0)))
                start = 10 + tag_size + (10 if first_bytes[5] & 0x10 else 0)
            audio.seek(start)
            probe = audio.read(64 * 1024)
            for offset in range(max(0, len(probe) - 3)):
                first = _mpeg_layer3_frame(probe[offset : offset + 4])
                if not first:
                    continue
                second_offset = start + offset + first[0]
                audio.seek(second_offset)
                second = _mpeg_layer3_frame(audio.read(4))
                if second and second[1:] == first[1:] and second_offset + second[0] <= file_size:
                    return True
    except OSError:
        return False
    return False


def _ffmpeg_executable():
    try:
        import imageio_ffmpeg

        executable = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if executable.is_file():
            return str(executable)
    except Exception:
        pass
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    raise RuntimeError("缺少 MP3 裁剪组件，已保留原始音频和 TXT。")


def mp3_duration_seconds(path, runner=subprocess.run, ffmpeg_exe=None):
    executable = ffmpeg_exe or _ffmpeg_executable()
    result = runner(
        [executable, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        errors="ignore",
        creationflags=NO_WINDOW,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", f"{result.stdout}\n{result.stderr}")
    if not match:
        raise RuntimeError(f"无法读取 MP3 时长，已保留原始音频和 TXT：{Path(path).name}")
    hours, minutes, seconds = match.groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if duration <= 0:
        raise RuntimeError(f"MP3 时长无效，已保留原始音频和 TXT：{Path(path).name}")
    return duration


def receipt_owns_audio(path, receipt):
    if not receipt or not _valid_mp3(path):
        return False
    expected_hashes = {receipt.get("audio_sha256"), receipt.get("publish_audio_sha256")}
    expected_hashes.discard(None)
    return bool(expected_hashes and audio_sha256(path) in expected_hashes)


def _same_path(left, right):
    return Path(left).resolve() == Path(right).resolve()


def _file_identity(path):
    try:
        info = Path(path).stat()
        return [info.st_dev, info.st_ino] if info.st_ino else None
    except OSError:
        return None


def _publish_audio_without_overwrite(staged, output):
    try:
        os.link(staged, output)
        return
    except FileExistsError as exc:
        raise VoiceNameOccupiedError(f"同名 MP3 仍在，等待文件移走：{output}") from exc
    except OSError:
        if os.name != "nt":
            raise
    # Windows rename is atomic and fails if the target already exists. It also
    # works on file systems that do not support hard links.
    try:
        os.rename(staged, output)
    except FileExistsError as exc:
        raise VoiceNameOccupiedError(f"同名 MP3 仍在，等待文件移走：{output}") from exc


def receipt_owns_completed_text(path, receipt):
    staged = Path(receipt.get("staged_text_path") or "")
    expected_hash = receipt.get("staged_text_sha256")
    if not expected_hash or staged.parent != path.parent / ".voice-staging" or not path.is_file():
        return False
    if staged.is_file() and os.path.samefile(staged, path):
        return file_sha256(path) == expected_hash
    identity = receipt.get("staged_text_file_id")
    return bool(identity and identity == _file_identity(path) and file_sha256(path) == expected_hash)


def limit_completed_mp3_duration(path, runner=subprocess.run, ffmpeg_exe=None):
    path = Path(path)
    executable = ffmpeg_exe or _ffmpeg_executable()
    original_duration = mp3_duration_seconds(path, runner=runner, ffmpeg_exe=executable)
    if original_duration <= MAX_COMPLETED_AUDIO_SECONDS:
        return original_duration, False

    temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.trim{path.suffix}")
    try:
        result = runner(
            [executable, "-y", "-hide_banner", "-loglevel", "error", "-i", str(path), "-t", str(TRIMMED_AUDIO_SECONDS), "-c", "copy", str(temporary)],
            capture_output=True,
            text=True,
            errors="ignore",
            creationflags=NO_WINDOW,
        )
        if result.returncode != 0 or not _valid_mp3(temporary):
            raise RuntimeError(f"MP3 裁剪失败，已保留原始音频和 TXT：{path.name}")
        trimmed_duration = mp3_duration_seconds(temporary, runner=runner, ffmpeg_exe=executable)
        if not TRIMMED_AUDIO_SECONDS - TRIM_DURATION_TOLERANCE_SECONDS <= trimmed_duration <= TRIMMED_AUDIO_SECONDS + TRIM_DURATION_TOLERANCE_SECONDS:
            raise RuntimeError(f"MP3 裁剪时长校验失败，已保留原始音频和 TXT：{path.name}")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    logging.info("配音时长超过 59 分钟，已裁剪为前 35 分钟：%s（原 %.1f 秒，现 %.1f 秒）", path.name, original_duration, trimmed_duration)
    return trimmed_duration, True


def _receipt_for_current_output(receipt_path, receipt, text_path, config):
    current_output = Path(config["output_dir"]).resolve()
    old_audio = Path(receipt["output_path"])
    old_text = Path(receipt["completed_text_path"])
    new_audio, new_text = completion_paths_for(text_path, config)
    try:
        current_paths = (
            old_audio.parent.resolve() == current_output
            and old_text.parent.resolve() == current_output
            and _same_path(old_audio, new_audio)
            and _same_path(old_text, new_text)
        )
    except OSError:
        current_paths = False
    if current_paths:
        if old_audio != new_audio or old_text != new_text:
            receipt = dict(receipt)
            receipt.update({"output_path": str(new_audio), "completed_text_path": str(new_text)})
            _save_receipt(receipt_path, receipt)
        return receipt, new_audio, new_text

    if new_text.exists() and not _same_path(old_text, new_text):
        raise VoiceNameOccupiedError(f"同名 TXT 仍在，等待文件移走：{new_text}")
    if receipt.get("audio_ready") and old_audio.exists() and not receipt_owns_audio(old_audio, receipt):
        raise VoiceNameOccupiedError(f"旧路径 MP3 已被其他文件占用，等待文件移走：{old_audio}")
    audio_ready = bool(receipt.get("audio_ready") and receipt_owns_audio(old_audio, receipt))
    if new_audio.exists() and not receipt_owns_audio(new_audio, receipt):
        raise VoiceNameOccupiedError(f"同名 MP3 仍在，等待文件移走：{new_audio}")
    if audio_ready and not _same_path(old_audio, new_audio) and not new_audio.exists():
        temporary = new_audio.with_name(f".{new_audio.stem}.{uuid.uuid4().hex}.moving.mp3")
        try:
            shutil.copyfile(old_audio, temporary)
            if not receipt_owns_audio(temporary, receipt):
                raise RuntimeError("迁移后的 MP3 校验失败。")
            _publish_audio_without_overwrite(temporary, new_audio)
        finally:
            temporary.unlink(missing_ok=True)
    updated = dict(receipt)
    migrated_stages = []
    new_stage_dir = new_audio.parent / ".voice-staging"
    for path_key, hash_key in (("staged_audio_path", "staged_audio_sha256"), ("publish_audio_path", "publish_audio_sha256")):
        original = Path(receipt.get(path_key) or "")
        expected = receipt.get(hash_key)
        if not expected or original.parent != old_audio.parent / ".voice-staging" or not original.is_file():
            continue
        if not _valid_mp3(original) or audio_sha256(original) != expected:
            continue
        if original.parent == new_stage_dir:
            continue
        new_stage_dir.mkdir(parents=True, exist_ok=True)
        moved_stage = new_stage_dir / f"{uuid.uuid4().hex}.mp3"
        shutil.copyfile(original, moved_stage)
        if audio_sha256(moved_stage) != expected:
            moved_stage.unlink(missing_ok=True)
            raise RuntimeError("迁移后的配音暂存校验失败。")
        updated[path_key] = str(moved_stage)
        migrated_stages.append((original, moved_stage, expected))
    updated.update(
        {
            "output_path": str(new_audio),
            "completed_text_path": str(new_text),
            "audio_ready": audio_ready,
        }
    )
    try:
        _save_receipt(receipt_path, updated)
    except Exception:
        for _original, moved_stage, _expected in migrated_stages:
            moved_stage.unlink(missing_ok=True)
        raise
    for original, _moved_stage, expected in migrated_stages:
        if original.is_file() and audio_sha256(original) == expected:
            original.unlink(missing_ok=True)
    if audio_ready and not _same_path(old_audio, new_audio) and receipt_owns_audio(old_audio, receipt):
        try:
            old_audio.unlink(missing_ok=True)
        except OSError:
            logging.warning("旧输出 MP3 无法删除，已保留副本: %s", old_audio)
    return updated, new_audio, new_text


def select_voice(config, chooser=random.choice):
    if not config.get("use_random_voice"):
        return config["voice"]

    voices = [voice for voice in config.get("random_voices") or [] if voice in ALL_CHINESE_VOICES]
    if voices:
        return chooser(voices)
    numbered_voices = voices_from_number_files(config)
    if numbered_voices:
        return chooser(numbered_voices)
    return config["voice"]


def select_lux_voice(config, chooser=random.choice):
    voices = config.get("lux_random_voices") or []
    if config.get("lux_use_random_voice", True) and voices:
        return chooser(voices)
    return config.get("lux_voice", "zh-CN-XiaoxiaoNeural")


def validate_voice_config(config):
    engine = config.get("engine", "edge")
    if engine not in {"edge", "lux_tts", "edge_then_lux"}:
        raise ValueError("请选择 Edge、本地 LuxTTS 或 Edge 失败后本地 LuxTTS。")
    if engine == "edge":
        return
    import lux_tts
    from lux_voice_store import resolve_profile

    lux_tts.validate_speed(config.get("lux_speed", 1.0))
    lux_tts.runtime_paths(config.get("lux_runtime_dir"))
    voices = config.get("lux_random_voices") if config.get("lux_use_random_voice", True) else None
    for voice in voices or [config.get("lux_voice", "zh-CN-XiaoxiaoNeural")]:
        resolve_profile(config, voice)


def voices_from_number_files(config):
    random_dir = Path(config.get("random_voice_dir", BASE_DIR / "随机音色"))
    if not random_dir.is_dir():
        return []

    numbers = []
    managed_file = random_dir / "管理界面随机编号.txt"
    text_files = [managed_file] if managed_file.exists() else sorted(random_dir.glob("*.txt"))
    for text_file in text_files:
        text = read_text(text_file)
        numbers.extend(int(item) for item in re.findall(r"\d+", text))

    voices = []
    for number in numbers:
        if 1 <= number <= len(ALL_CHINESE_VOICES):
            voices.append(ALL_CHINESE_VOICES[number - 1])
    return voices


async def edge_synthesize(text, output_path, config):
    """Write one complete stream or leave the destination untouched."""
    import edge_segments
    try:
        runtime.configure_certifi()
        import edge_tts
    except ImportError as exc:
        raise RuntimeError("缺少 edge-tts，请先运行 安装依赖.bat") from exc

    voice = select_voice(config)
    logging.info("Using voice: %s", voice if voice in ALL_CHINESE_VOICES else "custom")
    communicate = edge_tts.Communicate(
        text, voice, rate=config["rate"], volume=config["volume"], pitch=config["pitch"],
    )
    idle_timeout = max(10, int(config.get("edge_idle_timeout_seconds", 120)))
    stream = communicate.stream().__aiter__()
    audio = bytearray()
    deadline = time.monotonic() + idle_timeout
    try:
        while True:
            # Sentence markers and empty packets are not signs of audio progress.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Edge 等待音频超时。")
            try:
                message = await asyncio.wait_for(anext(stream), timeout=remaining)
            except StopAsyncIteration:
                break
            if message.get("type") == "audio" and message.get("data"):
                if len(audio) + len(message["data"]) > edge_segments.MAX_AUDIO_BYTES:
                    raise edge_segments.BadAudio()
                audio.extend(message["data"])
                deadline = time.monotonic() + idle_timeout
    finally:
        if hasattr(stream, "aclose"):
            await stream.aclose()
    # edge-tts 7.3.1 consumes turn.end internally and resets its chunk counter.
    # A dropped socket can otherwise appear to finish cleanly after a valid prefix.
    state = getattr(communicate, "state", None)
    if isinstance(state, dict) and state.get("chunk_audio_bytes", 0):
        raise edge_segments.BadAudio()
    edge_segments.verify_audio(audio, _mpeg_layer3_frame)
    with edge_segments.scratch(output_path) as tmp:
        tmp.write(audio)
        edge_segments.publish(tmp, output_path)


async def edge_synthesize_with_retry(text, output_path, config, synthesize_func=None, sleeper=asyncio.sleep):
    """Keep the selected voice and retry just the interrupted part of a book."""
    import edge_segments

    send = synthesize_func or edge_synthesize
    retries = min(3, max(0, int(config.get("edge_retry_count", 3))))
    fixed = dict(config, voice=select_voice(config), use_random_voice=False)
    parts = edge_segments.split_text(text)
    notify = config.get("_voice_progress")
    should_yield = config.get("_voice_yield")
    stopped = config.get("_stop_voice")
    sent = False

    def check_turn():
        if callable(stopped) and stopped():
            raise VoiceDeferred("stop")
        if callable(should_yield) and should_yield():
            raise VoiceDeferred(config.get("_yield_reason") or "turn")

    async def backoff(delay):
        # Real workers may stop during a long backoff. The injected clock
        # in diagnostics/tests advances the whole interval at once.
        if callable(stopped) and sleeper is asyncio.sleep:
            for _ in range(delay):
                if stopped():
                    raise VoiceDeferred("stop")
                await sleeper(1)
        else:
            await sleeper(delay)

    def report(message):
        if callable(notify):
            notify("Edge", index + 1, len(parts), message)

    async def download(part, direct):
        # Only short, uncached calls (e.g. the desktop interface test) can go
        # straight to the destination. All book audio stays private until joined.
        if direct:
            await send(part, output_path, fixed)
            return
        tmp = Path(output_path).parent / (uuid.uuid4().hex + ".mp3.tmp")
        try:
            await send(part, tmp, fixed)
            data = tmp.read_bytes()
            edge_segments.verify_audio(data, _mpeg_layer3_frame)
            return data
        finally:
            tmp.unlink(missing_ok=True)

    async def render(part, combined, cache):
        nonlocal sent
        halves = edge_segments.smaller(part)
        pieces = (part,)
        # The two halves can contain identical text. Bind checkpoints to their
        # position as well as their content so both performances stay distinct.
        slot = 3 * index
        cached = cache.get(slot, part)
        if not cached and halves:
            cached = cache.get(slot + 1, halves[0])
            if cached or cache.get(slot + 2, halves[1]):
                pieces = halves
        failures = 0
        cursor = 0
        backed_off = False
        while cursor < len(pieces):
            check_turn()
            piece = pieces[cursor]
            position = slot if len(pieces) == 1 else slot + cursor + 1
            audio = cached or cache.get(position, piece)
            cached = None
            if audio:
                report("已复用校验通过的音频")
            else:
                if sent and not backed_off:
                    await sleeper(0.5)
                sent = True
                backed_off = False
                report("正在接收音频" if len(pieces) == 1 else f"正在接收短段 {cursor + 1}/2")
                check_turn()
                try:
                    audio = await download(piece, combined is None)
                except Exception as error:
                    cooldown = throttle_delay(error)
                    if cooldown is not None:
                        EDGE_GATE.pause(cooldown)
                        report(f"服务限流（429），暂停 {cooldown} 秒")
                        logging.warning("Edge 服务限流，暂停 Edge 请求约 %s 秒，保留待配音文本。", cooldown)
                        raise EdgeRequestDeferred(cooldown, "Edge 返回 429，已暂停请求") from None
                    if isinstance(error, (ValueError, VoiceDeferred, EdgeRequestDeferred, FileExistsError, PermissionError)):
                        raise
                    if isinstance(error, OSError) and error.filename is not None:
                        # A local file failure cannot be fixed by repeating a network request.
                        raise
                    error_type = type(error).__name__
                    if error_type == "NoAudioReceived":
                        reason = "未收到音频"
                    elif isinstance(error, edge_segments.BadAudio):
                        reason = "音频不完整"
                    elif isinstance(error, TimeoutError):
                        reason = "请求超时"
                    elif isinstance(error, ConnectionError) or error_type == "WebSocketError":
                        reason = "连接中断"
                    else:
                        reason = "请求未完成"
                    transient = is_transient_voice_error(error) or error_type in {
                        "WebSocketError", "UnexpectedResponse", "UnknownResponse", "ClientPayloadError",
                    }
                    if failures >= retries:
                        report(f"{reason}，本段暂未完成")
                        if transient:
                            EDGE_GATE.pause(30)
                        # Keep exception types for injected adapters and safe, fixed
                        # NoAudioReceived text. Network exceptions may contain URLs.
                        if synthesize_func or error_type == "NoAudioReceived" or isinstance(error, edge_segments.BadAudio):
                            raise
                        if transient:
                            raise RuntimeError(f"Edge 未返回有效音频数据，{reason}。") from None
                        raise RuntimeError("Edge 请求未完成，请检查服务和连接。") from None
                    split = transient and len(pieces) == 1 and bool(halves)
                    if split:
                        pieces = halves
                    delay = 5 * (2 ** failures)
                    failures += 1
                    retry = "改用短段重试" if split else "重试"
                    message = f"{reason}，{delay} 秒后{retry}（{failures}/{retries}）"
                    report(message)
                    logging.warning("Edge 第 %s/%s 段%s", index + 1, len(parts), message)
                    await backoff(delay)
                    backed_off = True
                    continue
                if combined is not None:
                    cache.put(position, piece, audio)
            if combined is not None:
                combined.write(audio)
            cursor += 1
        report("本段已完成")

    check_turn()
    EDGE_GATE.acquire()
    try:
        cache = edge_segments.Cache(text, fixed, _mpeg_layer3_frame)
        if len(parts) == 1 and not edge_segments.smaller(parts[0]) and not cache.folder:
            index = 0
            await render(parts[0], None, cache)
        else:
            with edge_segments.scratch(output_path) as combined:
                for index, part in enumerate(parts):
                    await render(part, combined, cache)
                check_turn()
                edge_segments.publish(combined, output_path)
    finally:
        EDGE_GATE.release()


async def synthesize(text, output_path, config):
    async def use_lux():
        import lux_tts
        from lux_voice_store import resolve_profile

        voice = select_lux_voice(config)
        profile = resolve_profile(config, voice)
        local_config = dict(config, voice=voice, use_random_voice=False,
                            lux_reference_path=str(profile["reference"]),
                            lux_reference_sha256=profile["sha256"])
        if callable(config.get("_begin_lux")):
            config["_begin_lux"]()
        logging.info("本地 LuxTTS 配音，音色：%s，语速：%s", profile["name"], config.get("lux_speed", 1.0))
        try:
            await asyncio.to_thread(lux_tts.synthesize, text, output_path, local_config)
        except lux_tts.LuxYield:
            raise VoiceDeferred(config.get("_yield_reason") or "turn") from None

    engine = config.get("engine", "edge")
    if engine == "lux_tts":
        await use_lux()
        return "lux_tts"
    if engine == "edge_then_lux":
        if config.get("_resume_lux"):
            _show_progress(config, "LuxTTS", "从本地分段断点继续")
        else:
            try:
                await edge_synthesize_with_retry(text, output_path, config)
                return "edge"
            except (VoiceDeferred, ValueError):
                raise
            except Exception as exc:
                if config.get("_voice_yield", lambda: False)():
                    raise VoiceDeferred(config.get("_yield_reason") or "turn") from None
                _show_progress(config, "LuxTTS", voice_error_message(exc) + "，转本地配音")
                logging.warning("Edge 配音暂时失败，切换本地 LuxTTS。错误类型：%s", type(exc).__name__)
        try:
            await use_lux()
            return "lux_tts"
        except VoiceDeferred:
            raise
        except Exception as local_error:
            raise RuntimeError("Edge 与本地 LuxTTS 暂时未完成，已保留文本等待重试。") from local_error
    if engine != "edge":
        raise ValueError("请选择 Edge、本地 LuxTTS 或 Edge 失败后本地 LuxTTS。")
    await edge_synthesize_with_retry(text, output_path, config)
    return "edge"


def read_text(path):
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=encoding).strip()
        except UnicodeDecodeError:
            continue
    return path.read_text().strip()


def write_current_task(message, path=CURRENT_TASK_PATH):
    Path(path).write_text(message, encoding="utf-8")


def clear_current_task(path=CURRENT_TASK_PATH):
    Path(path).unlink(missing_ok=True)


def is_file_stable(path, stable_seconds, sleeper=time.sleep):
    path = Path(path)
    try:
        first = path.stat()
        sleeper(max(0, int(stable_seconds)))
        second = path.stat()
    except FileNotFoundError:
        return False
    return first.st_size == second.st_size and first.st_mtime_ns == second.st_mtime_ns


def publish_completed_text(text_path, completed_text_path, receipt_path, receipt, config, text):
    source_hash = file_sha256(text_path)
    stage_dir = completed_text_path.parent / ".voice-staging"
    staged = Path(receipt.get("staged_text_path") or "")
    if (
        staged.parent != stage_dir or not staged.is_file()
        or receipt.get("staged_text_sha256") != source_hash
        or file_sha256(staged) != source_hash
    ):
        if completed_text_path.exists():
            raise VoiceNameOccupiedError(f"同名 TXT 仍在，等待文件移走：{completed_text_path}")
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged = stage_dir / f"{uuid.uuid4().hex}.txt"
        shutil.copyfile(text_path, staged)
        if file_sha256(staged) != source_hash:
            raise RuntimeError("配音 TXT 暂存校验失败，已保留源文本")
        receipt.update({
            "staged_text_path": str(staged), "staged_text_sha256": source_hash,
            "staged_text_file_id": _file_identity(staged),
        })
        _save_receipt(receipt_path, receipt)
    owned_text = receipt_owns_completed_text(completed_text_path, receipt)
    if completed_text_path.exists() and not owned_text:
        raise VoiceNameOccupiedError(f"同名 TXT 仍在，等待文件移走：{completed_text_path}")
    if not owned_text:
        try:
            os.link(staged, completed_text_path)
        except FileExistsError as exc:
            raise VoiceNameOccupiedError(f"同名 TXT 仍在，等待文件移走：{completed_text_path}") from exc
        except OSError:
            if os.name != "nt":
                raise
            try:
                os.rename(staged, completed_text_path)
            except FileExistsError as exc:
                raise VoiceNameOccupiedError(f"同名 TXT 仍在，等待文件移走：{completed_text_path}") from exc
    try:
        ensure_voice_text_allowed(text, config)
    except (VoiceBannedTermError, BannedRuleConfigError):
        if receipt_owns_completed_text(completed_text_path, receipt):
            completed_text_path.unlink()
        staged.unlink(missing_ok=True)
        try:
            stage_dir.rmdir()
        except OSError:
            pass
        raise
    text_path.unlink()
    staged.unlink(missing_ok=True)
    try:
        stage_dir.rmdir()
    except OSError:
        pass


def _segment_folder(receipt_path, receipt):
    # A path supplied by a receipt/config must never be a cleanup target.
    token = receipt.get("segment_id")
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        return None
    key = hashlib.sha256((receipt_path.stem + ":" + token).encode("ascii")).hexdigest()
    return receipt_path.parent / key[:32]


def _finish_segments(receipt_path, receipt):
    folder = _segment_folder(receipt_path, receipt)
    if folder is None:
        return
    try:
        if not folder.is_dir() or folder.is_symlink() or os.path.isjunction(folder):
            return
        import edge_segments
        import lux_tts
        edge_segments.cleanup(folder)
        lux_tts.clear_checkpoints(folder)
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    except Exception as exc:
        # The delivered audio is already authoritative. Never submit it twice.
        logging.warning("成品已交付，保留未清理的分段文件（%s）", type(exc).__name__)


def _book_config(config, receipt_path, receipt):
    """Scope random voices and continuation state to one original queue item."""
    run = dict(config)
    if _segment_folder(receipt_path, receipt) is None:
        receipt["segment_id"] = uuid.uuid4().hex
    run["_checkpoint_dir"] = _segment_folder(receipt_path, receipt)
    engine = run.get("engine", "edge")
    choices = {key: config.get(key) for key in (
        "engine", "voice", "use_random_voice", "random_voices", "rate", "volume", "pitch",
        "lux_voice", "lux_use_random_voice", "lux_random_voices", "lux_backend", "lux_speed",
    )}
    preferences = hashlib.sha256(json.dumps(choices, sort_keys=True).encode()).hexdigest()
    plan = receipt.get("voice_plan")
    if not isinstance(plan, dict) or plan.get("preferences") != preferences:
        plan = {"preferences": preferences}
        receipt["voice_plan"] = plan
    if engine in ("edge", "edge_then_lux") and run.get("voice"):
        if not isinstance(plan.get("edge"), str) or not plan["edge"]:
            plan["edge"] = select_voice(run)
        run.update(voice=plan["edge"], use_random_voice=False)
    if engine in ("lux_tts", "edge_then_lux"):
        if not isinstance(plan.get("lux"), str) or not plan["lux"]:
            plan["lux"] = select_lux_voice(run)
        run.update(lux_voice=plan["lux"], lux_use_random_voice=False)
    run["_resume_lux"] = plan.get("resume_lux") is True
    if plan.get("resume_cpu") is True and run.get("lux_backend", "auto") == "auto":
        run["lux_backend"] = "cpu"
    run["_yield_reason"] = ""
    previous_yield = config.get("_voice_yield")

    def begin_lux():
        # Persist the selected backend before work, including unexpected exits.
        if engine == "edge_then_lux" and not plan.get("resume_lux"):
            plan["resume_lux"] = True
            _save_receipt(receipt_path, receipt)

    def before_cpu():
        plan["resume_cpu"] = True
        _save_receipt(receipt_path, receipt)
        if config.get("_other_books", lambda: False)():
            run["_yield_reason"] = "cpu"

    def should_yield():
        if config.get("_stop_voice", lambda: False)():
            run["_yield_reason"] = "stop"
        if not run["_yield_reason"] and plan.get("resume_cpu") and config.get("_turn_expired", lambda: False)():
            run["_yield_reason"] = "turn"
        return bool(run["_yield_reason"] or (previous_yield and previous_yield()))

    run.update(_begin_lux=begin_lux, _before_cpu=before_cpu, _voice_yield=should_yield)
    return run


def process_file(text_path, config, synthesize=synthesize, on_success=None):
    text_path = Path(text_path)
    conflict = existing_output_for(text_path, config)
    if conflict:
        raise VoiceNameOccupiedError(f"同名配音成品仍在，等待文件移走：{conflict}")
    text = read_text(text_path)
    if not text:
        raise ValueError(f"待配音文本为空：{text_path.name}")
    ensure_voice_text_allowed(text, config)

    receipt_path = _receipt_path(text_path, text, config)
    receipt = _load_receipt(receipt_path)
    if receipt:
        receipt, output_path, completed_text_path = _receipt_for_current_output(
            receipt_path, receipt, text_path, config
        )
    else:
        output_path, completed_text_path = completion_paths_for(text_path, config)
        receipt = {
            "output_path": str(output_path),
            "completed_text_path": str(completed_text_path),
            "audio_ready": False,
        }
        _save_receipt(receipt_path, receipt)

    write_current_task(f"正在配音：{public_queue_name(text_path, config)}")
    try:
        if output_path.exists():
            if not receipt_owns_audio(output_path, receipt):
                raise VoiceNameOccupiedError(f"同名 MP3 仍在，等待文件移走：{output_path}")
            actual_engine = receipt.get("engine", "edge")
        else:
            stage_dir = output_path.parent / ".voice-staging"
            stage_dir.mkdir(parents=True, exist_ok=True)
            staged = Path(receipt.get("staged_audio_path") or "")
            stage_hash = receipt.get("staged_audio_sha256")
            staged_valid = bool(
                stage_hash and staged.parent == stage_dir and _valid_mp3(staged)
                and audio_sha256(staged) == stage_hash
            )
            if not staged_valid:
                if staged.parent == stage_dir:
                    staged.unlink(missing_ok=True)
                staged = stage_dir / f"{uuid.uuid4().hex}.mp3"
                receipt.update({
                    "staged_audio_path": str(staged), "staged_audio_sha256": None,
                    "publish_audio_path": None, "publish_audio_sha256": None,
                })
                run = _book_config(config, receipt_path, receipt)
                _save_receipt(receipt_path, receipt)
                try:
                    actual_engine = asyncio.run(synthesize(text, staged, run))
                except VoiceDeferred as exc:
                    if run["_yield_reason"] and run["_yield_reason"] != exc.reason:
                        raise VoiceDeferred(run["_yield_reason"]) from None
                    raise
                except Exception:
                    # A real local failure may try Edge again later. Retain all valid
                    # chunks but never splice a half Edge book to a LuxTTS recording.
                    plan = receipt["voice_plan"]
                    if plan.get("resume_lux") or plan.get("resume_cpu"):
                        plan.pop("resume_lux", None)
                        plan.pop("resume_cpu", None)
                        _save_receipt(receipt_path, receipt)
                    raise
                if not _valid_mp3(staged):
                    staged.unlink(missing_ok=True)
                    try:
                        stage_dir.rmdir()
                    except OSError:
                        pass
                    raise RuntimeError("配音接口未生成有效 MP3，已保留源 TXT。")
                stage_hash = audio_sha256(staged)
                receipt.update({"staged_audio_sha256": stage_hash, "engine": actual_engine})
                _save_receipt(receipt_path, receipt)
            else:
                actual_engine = receipt.get("engine", "edge")
            publish_stage = Path(receipt.get("publish_audio_path") or "")
            publish_hash = receipt.get("publish_audio_sha256")
            publish_valid = bool(
                publish_hash and publish_stage.parent == stage_dir and _valid_mp3(publish_stage)
                and audio_sha256(publish_stage) == publish_hash
            )
            if not publish_valid:
                if publish_stage.parent == stage_dir:
                    publish_stage.unlink(missing_ok=True)
                publish_stage = stage_dir / f"{uuid.uuid4().hex}.mp3"
                receipt.update({"publish_audio_path": str(publish_stage), "publish_audio_sha256": None})
                _save_receipt(receipt_path, receipt)
                shutil.copyfile(staged, publish_stage)
                final_duration, was_trimmed = limit_completed_mp3_duration(publish_stage)
                if not _valid_mp3(publish_stage):
                    raise RuntimeError("配音裁剪暂存无效，已保留合成音频和 TXT。")
                publish_hash = audio_sha256(publish_stage)
                receipt.update({
                    "publish_audio_sha256": publish_hash,
                    "duration_seconds": round(final_duration, 3),
                    "trimmed_to_seconds": TRIMMED_AUDIO_SECONDS if was_trimmed else None,
                })
                _save_receipt(receipt_path, receipt)
            if not output_path.exists():
                try:
                    _publish_audio_without_overwrite(publish_stage, output_path)
                except VoiceNameOccupiedError:
                    if not receipt_owns_audio(output_path, receipt):
                        raise
            if not receipt_owns_audio(output_path, receipt):
                raise VoiceNameOccupiedError(f"同名 MP3 仍在，等待文件移走：{output_path}")
            receipt.update({"audio_ready": True, "engine": actual_engine, "audio_sha256": publish_hash})
            _save_receipt(receipt_path, receipt)
            staged.unlink(missing_ok=True)
            publish_stage.unlink(missing_ok=True)
            try:
                stage_dir.rmdir()
            except OSError:
                pass
    finally:
        clear_current_task()

    with banned_rules_guard(voice_rules_dir(config)):
        ensure_voice_text_allowed(text, config)
        if config.get("keep_text_after_voice", True) and config.get("source_after_success", "move_to_output") == "move_to_output":
            publish_completed_text(text_path, completed_text_path, receipt_path, receipt, config, text)
        elif not config.get("keep_text_after_voice", True) or config.get("delete_source", True):
            text_path.unlink()
    receipt_path.unlink(missing_ok=True)
    _finish_segments(receipt_path, receipt)
    engine_label = {"edge": "Edge", "lux_tts": "本地 LuxTTS"}.get(actual_engine, "历史配音")
    logging.info("已生成: [%s] %s", engine_label, output_path)
    if on_success:
        try:
            on_success(actual_engine)
        except Exception:
            logging.exception("配音成功统计回调失败，不影响已完成文件")
    return output_path


def quarantine_banned_voice_audio(text_path, config):
    """Move only the audio tied to this claimed TXT and current output directory."""
    text = read_text(text_path)
    receipt_path = _receipt_path(text_path, text, config)
    receipt = _load_receipt(receipt_path)
    if not receipt or not receipt.get("audio_ready"):
        return None
    output_dir = Path(config["output_dir"]).resolve()
    audio = Path(receipt["output_path"])
    completed_text = Path(receipt["completed_text_path"])
    if (audio.parent.resolve() != output_dir or completed_text.parent.resolve() != output_dir
            or audio.stem != completed_text.stem or completed_text.exists()):
        raise RuntimeError("配音回执的音频路径无法安全确认，已保留 TXT 和 MP3 等待人工检查")
    expected_hash = receipt.get("audio_sha256")
    if audio.exists() and (not expected_hash or audio_sha256(audio) != expected_hash):
        raise RuntimeError("配音回执缺少音频指纹或音频已变化，已保留 TXT 和 MP3 等待人工检查")
    moved = move_to_directory(audio, voice_failed_dir(config)) if audio.exists() else None
    receipt_path.unlink(missing_ok=True)
    if moved:
        logging.warning("违禁词文本对应的已有 MP3 已保留在配音失败：%s", moved)
    return moved


def find_text_files(config):
    input_dir = Path(config["input_dir"])
    extensions = {ext.lower() for ext in config.get("extensions", [".txt"])}
    return sorted(path for path in input_dir.iterdir() if path.is_file() and path.suffix.lower() in extensions)


def retry_delay_seconds(failures):
    return min(300, 5 * (2 ** min(6, max(0, failures - 1))))


def is_transient_voice_error(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if _is_direct_transient_voice_error(error):
            return True
        if isinstance(error, (VoiceBannedTermError, BannedRuleConfigError)):
            return False
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return False


def _is_direct_transient_voice_error(error):
    if isinstance(error, (VoiceBannedTermError, BannedRuleConfigError)):
        return False
    if isinstance(error, EdgeRequestDeferred) or type(error).__name__ == "NoAudioReceived":
        return True
    transient_type_names = {"TimeoutError", "ConnectionError", "gaierror"}
    if any(base.__name__ in transient_type_names for base in type(error).__mro__):
        return True
    if isinstance(error, OSError):
        if getattr(error, "winerror", None) in {64, 121, 10053, 10054, 10060, 10061, 10065, 11001, 11002, 11004}:
            return True
        if getattr(error, "errno", None) in {101, 104, 110, 111, 113}:
            return True
    text = str(error).lower()
    return any(marker in text for marker in (
        "timed out", "timeout", "connection", "temporarily unavailable", "too many requests", "429",
        "network", "remote host", "websocket", "service unavailable", "503",
        "no audio was received", "edge 未返回有效音频数据",
        "edge 与本地 luxtts 暂时未完成",
    ))


def _turn_config(path, config, clock, stop_checker, retries):
    """No global time limit for healthy books. Yield at complete segment boundaries."""
    started = clock()

    def other_books():
        for other in find_text_files(config):
            if other == path or RETRY_STATE.get(str(other), (0, 0))[1] > clock():
                continue
            try:
                if not existing_output_for(other, config, recycle_expired=False):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def turn_expired():
        return clock() - started >= 180 and other_books()

    def model_ready():
        # Even a cold CPU load can take longer than the time slice. Give it
        # a chance to save at least one new part before yielding to peers.
        nonlocal started
        started = clock()

    return dict(config, _other_books=other_books, _stop_voice=stop_checker,
                _model_ready=model_ready, _turn_expired=turn_expired,
                _voice_yield=lambda: bool(retries and turn_expired()))


def process_once(
    config,
    processor=process_file,
    stable_checker=is_file_stable,
    clock=time.monotonic,
    on_failure=None,
    stop_checker=lambda: False,
):
    ensure_dirs(config)
    force_retry = consume_retry_failed()
    if force_retry:
        RETRY_STATE.clear()
        logging.info("Received request to retry all failed files immediately.")
    count = 0
    stable_seconds = config.get("stable_seconds", 15)
    failed_items_path = config.get("failed_items_path")
    # In Edge-only mode one transient failure can cool down the whole service.
    # Rotate that book behind the others instead of trying the first title forever.
    failed_items = load_failed_items(failed_items_path)
    def priority(path):
        key = str(path)
        item = failed_items.get(key)
        previous = str(item.get("last_failed_at", "")) if isinstance(item, dict) else ""
        return bool(previous or key in RETRY_STATE), previous, RETRY_STATE.get(key, (0, 0))[1]

    for text_path in sorted(find_text_files(config), key=priority):
        if stop_checker():
            break
        if config.get("engine") == "edge" and EDGE_GATE.remaining():
            # Wait without claiming or moving any queued book during the cooldown.
            _show_progress(config, "Edge", f"服务冷却中，约 {int(EDGE_GATE.remaining()) + 1} 秒后再试")
            break
        key = str(text_path)
        claimed = None
        memory_failures, retry_after = RETRY_STATE.get(key, (0, 0))
        terminal_failures = failed_attempts(text_path, failed_items_path)
        if clock() < retry_after:
            delay = max(1, int(retry_after - clock() + 0.99))
            _show_progress(config, "队列", f"暂缓，约 {delay} 秒后可继续 · {public_queue_name(text_path, config)}")
            logging.info("Failed file is waiting to retry: %s", text_path)
            continue
        try:
            conflict = existing_output_for(text_path, config, recycle_expired=True)
            if not conflict:
                if not stable_checker(text_path, stable_seconds):
                    logging.info("File is still changing, skip this round: %s", text_path)
                    continue
                conflict = existing_output_for(text_path, config, recycle_expired=True)
            if conflict:
                _show_progress(config, "队列", f"同名成品仍在，跳过本书 · {public_queue_name(text_path, config)}")
                logging.info("同名配音成品仍在，跳过本书并继续处理其他书籍：%s（占用：%s）", text_path.name, conflict)
                continue
            if stop_checker():
                break
            with banned_rules_guard(voice_rules_dir(config)):
                claimed = claim_text_file(text_path, config)
            if stop_checker():
                release_claim(claimed, config)
                break
            turn = _turn_config(text_path, config, clock, stop_checker, memory_failures or key in failed_items)
            if processor(claimed, turn):
                count += 1
                RETRY_STATE.pop(key, None)
                clear_failed_item(text_path, failed_items_path)
                _cleanup_claim(claimed, config)
        except Exception as exc:
            if claimed is None:
                logging.exception("配音文件领取失败，将在下一轮重试: %s", text_path)
                continue
            if isinstance(exc, VoiceDeferred):
                if Path(claimed).exists():
                    released = release_claim(claimed, config)
                    if exc.reason != "stop":
                        RETRY_STATE[str(released)] = (memory_failures, clock() + 5)
                logging.info("配音暂停：%s（%s）", public_queue_name(text_path, config), voice_error_message(exc))
                if stop_checker():
                    break
                continue
            if isinstance(exc, VoiceNameOccupiedError):
                if Path(claimed).exists():
                    release_claim(claimed, config)
                logging.info("同名配音成品仍在，跳过本书并继续处理其他书籍：%s（%s）", text_path.name, exc)
                continue
            if isinstance(exc, BannedRuleConfigError):
                if Path(claimed).exists():
                    released = release_claim(claimed, config)
                    key = str(released)
                RETRY_STATE[key] = (memory_failures, clock() + 60)
                logging.error("指定违禁词配置有误，暂停配音，未消耗重试次数：%s", exc)
                continue
            retry_failures = memory_failures + 1
            transient = is_transient_voice_error(exc)
            if isinstance(exc, VoiceBannedTermError):
                try:
                    quarantine_banned_voice_audio(Path(claimed), config)
                except Exception:
                    logging.exception("已有音频未能安全归档，保留 TXT 等待下次处理：%s", claimed)
                    released = release_claim(claimed, config)
                    RETRY_STATE[str(released)] = (memory_failures, clock() + 60)
                    continue
                terminal_failures = int(config.get("max_terminal_failures", 3))
            if not transient:
                terminal_failures += 0 if isinstance(exc, VoiceBannedTermError) else 1
            record_failed_item(Path(key), failed_items_path, attempts=terminal_failures, terminal=False)
            if claimed and Path(claimed).exists():
                if not transient and terminal_failures >= int(config.get("max_terminal_failures", 3)):
                    failed_path = move_to_directory(Path(claimed), voice_failed_dir(config))
                    _cleanup_claim(claimed, config)
                    RETRY_STATE.pop(key, None)
                    if str(failed_path) != key:
                        clear_failed_item(Path(key), failed_items_path)
                    record_failed_item(failed_path, failed_items_path, attempts=terminal_failures, terminal=True)
                    if on_failure:
                        try:
                            on_failure()
                        except Exception:
                            logging.exception("配音最终失败统计回调异常")
                    logging.exception("配音达到最终失败次数，TXT 已移入配音失败: %s", failed_path)
                    continue
                released = release_claim(claimed, config)
                if str(released) != key:
                    clear_failed_item(Path(key), failed_items_path)
                key = str(released)
            delay = retry_delay_seconds(retry_failures)
            RETRY_STATE[key] = (retry_failures, clock() + delay)
            record_failed_item(Path(key), failed_items_path, attempts=terminal_failures, terminal=False)
            logging.error("处理失败，已保留源文本: %s（%s，%s，%s 秒后可重试）",
                          key, voice_error_message(exc), type(exc).__name__, delay)
    return count


def cleanup_if_due(config, next_scan, stop_checker):
    if time.monotonic() < next_scan or stop_checker():
        return next_scan
    try:
        removed = cleanup_stale_temps(
            Path(config["input_dir"]), Path(config["output_dir"]), BASE_DIR / "试听", stop_checker,
        )
        if removed:
            logging.info("已自动清理超过 72 小时的临时文件 %d 个。", removed)
    except Exception:
        logging.exception("临时文件清理未完成，稍后再试，继续处理当前队列。")
    return time.monotonic() + SCAN_INTERVAL_SECONDS


def watch_forever(config=None, config_loader=load_config, processor=process_once, sleeper=time.sleep, stop_checker=should_stop):
    write_monitor_pid()
    write_monitor_start_time()
    try:
        recover_claimed_files(config or config_loader())
        next_scan = 0
        while not stop_checker():
            poll_seconds = 5
            try:
                current_config = config_loader()
                ensure_dirs(current_config)
                recover_claimed_files(current_config)
                next_scan = cleanup_if_due(current_config, next_scan, stop_checker)
                logging.info("开始监控: %s", current_config["input_dir"])
                logging.info("输出目录: %s", current_config["output_dir"])
                processor(current_config, stop_checker=stop_checker)
                poll_seconds = int(current_config.get("poll_seconds", 5))
            except Exception:
                logging.exception("监控循环异常，将在下一轮重试")
            sleeper(poll_seconds)
        logging.info("收到停止标记，监控退出。")
    finally:
        clear_monitor_pid()


def main():
    parser = argparse.ArgumentParser(description="监控文本档文件夹并自动合成 MP3")
    parser.add_argument("--once", action="store_true", help="只处理一次后退出")
    args = parser.parse_args()

    setup_logging()
    config = load_config()
    if args.once:
        process_once(config)
    else:
        watch_forever(config)


if __name__ == "__main__":
    main()
