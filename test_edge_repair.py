"""Offline Edge recovery tests. All websocket events and audio frames are synthetic."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

import aiohttp
import edge_tts
from edge_tts.exceptions import NoAudioReceived

import edge_segments
from edge_request_policy import EdgeRequestDeferred, EdgeRequestGate
import voice_monitor as voice


def frames(label):
    # MPEG-2 Layer III, mono, 24 kHz, 48 kbps. Eight full synthetic frames.
    return (b"\xff\xf3\x64\xc4" + bytes([label]) * 140) * 8


class EdgeRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "result.mp3"
        self.cache = self.root / "job"
        self.now = 1000
        self.gate = EdgeRequestGate(lambda: self.now)
        self.delays, self.progress = [], []
        self.config = dict(voice.default_config(), use_random_voice=False, _checkpoint_dir=self.cache,
                           _voice_progress=lambda *event: self.progress.append(event))
        self.book = "甲" * 1000 + "。" + "乙" * 1000 + "！" + "丙" * 700
        for ctx in (patch.object(voice, "EDGE_GATE", self.gate),
                    patch.object(voice.runtime, "configure_certifi"),
                    patch("aiohttp.ClientSession", side_effect=AssertionError("No live network"))):
            ctx.start()
            self.addCleanup(ctx.stop)

    def render(self, text, send=None):
        async def sleep(delay):
            self.delays.append(delay)

        asyncio.run(voice.edge_synthesize_with_retry(text, self.output, self.config, send, sleep))

    def test_bounded_real_client_requests_preserve_text_and_entities(self):
        for text in (self.book, "他问：「A&B<兄弟>？」\n" * 950, "不" * 8200, "A" * 3073):
            parts = edge_segments.split_text(text)
            self.assertEqual("".join(parts), text)
            for part in parts:
                self.assertLessEqual(len(escape(part).encode()), edge_segments.REQUEST_BYTES)
                # Check actual installed edge-tts chunking, without calling the service.
                self.assertEqual(list(edge_tts.Communicate(part).texts), [escape(part).encode().strip()])

    def test_one_missing_segment_retries_only_that_segment_in_order(self):
        heard = []
        def stream(client):
            async def events():
                part = next(client.texts).decode()
                heard.append((part, client.tts_config.voice))
                if len(heard) == 2:
                    raise NoAudioReceived("No audio was received.")
                yield {"type": "audio", "data": frames(len(heard))}
            return events()

        self.config.update(use_random_voice=True)
        with patch.object(edge_tts.Communicate, "stream", stream), self.assertLogs(level="WARNING") as output:
            self.render(self.book)
        self.assertEqual(len({v for _, v in heard}), 1)
        self.assertEqual(len(heard), 5)
        self.assertEqual(heard[2][0] + heard[3][0], heard[1][0])
        self.assertEqual("".join(part for i, (part, _) in enumerate(heard) if i != 1), self.book)
        self.assertEqual(self.output.read_bytes(), b"".join(frames(i) for i in (1, 3, 4, 5)))
        self.assertEqual([x for x in self.delays if x >= 1], [5])
        self.assertTrue(any("短段重试" in msg for *_, msg in self.progress))
        self.assertEqual(self.progress[-1][:3], ("Edge", 3, 3))
        self.assertNotIn("甲甲", str(output.output) + str(self.progress))

    def test_disconnect_after_good_prefix_is_not_committed(self):
        # Drive the real Communicate.stream parser with a fake transport. A
        # socket that closes after a complete MP3 frame can lack turn.end.
        sent = []
        @asynccontextmanager
        async def connection(*args, **kwargs):
            class Socket:
                async def send_str(self, message):
                    if "Path:ssml" in message:
                        sent.append(True)

                async def __aiter__(self):
                    header = b"X-RequestId:dummy\r\nPath:audio\r\nContent-Type:audio/mpeg\r\n"
                    packet = len(header).to_bytes(2, "big") + header + frames(len(sent))
                    yield SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=packet)
                    if len(sent) == 2:
                        yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="Path:turn.end\r\n\r\n")

            yield Socket()

        @asynccontextmanager
        async def client(*args, **kwargs):
            yield SimpleNamespace(ws_connect=connection)

        with patch("aiohttp.ClientSession", client):
            self.render("测试流中断。")
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.delays, [5])
        self.assertEqual(self.output.read_bytes(), frames(2))

    def test_empty_invalid_or_truncated_frames_are_retried(self):
        data = iter((b"", b"this is not mp3" * 200, frames(3)[:-1], frames(4)))

        async def stream(_client):
            yield {"type": "audio", "data": next(data)}

        with patch.object(edge_tts.Communicate, "stream", stream):
            self.render("测试音频完整性。")
        self.assertEqual(self.delays, [5, 10, 20])
        self.assertEqual(self.output.read_bytes(), frames(4))
        self.assertEqual(len(list((self.cache / "edge").iterdir())), 1)

    def test_metadata_without_audio_cannot_keep_stream_alive(self):
        calls = []
        async def stream(_client):
            calls.append(True)
            if len(calls) == 1:
                self.now += 5
                yield {"type": "SentenceBoundary"}
                self.now += 6
                yield {"type": "audio", "data": b""}
            yield {"type": "audio", "data": frames(len(calls))}

        self.config["edge_idle_timeout_seconds"] = 10
        with patch.object(edge_tts.Communicate, "stream", stream), \
                patch.object(voice, "time", SimpleNamespace(monotonic=lambda: self.now)):
            self.render("超时测试")
        self.assertEqual(self.delays, [5])
        self.assertEqual(self.output.read_bytes(), frames(2))

    def test_disk_permission_error_never_repeats_a_request(self):
        calls = []
        async def send(*args):
            calls.append(True)
            raise PermissionError("private")
        with self.assertRaises(PermissionError):
            self.render("本地错误测试", send)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.delays)
        self.assertFalse(self.output.exists())

    def test_persistent_no_audio_cannot_burst_or_publish(self):
        attempts = []
        async def missing(part, path, config):
            attempts.append(part)
            raise NoAudioReceived("No audio was received.")
        self.config["edge_retry_count"] = 100
        with self.assertRaises(NoAudioReceived):
            self.render(self.book, missing)
        self.assertEqual(len(attempts), 4)
        self.assertEqual(self.delays, [5, 10, 20])
        self.assertEqual(self.gate.remaining(), 30)
        self.assertFalse(self.gate.request_lock.locked())
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_checkpoint_continues_at_failed_half_after_429(self):
        sent = []
        class TooMany(RuntimeError):
            status = 429
            headers = {"Retry-After": "400"}

        async def send(part, dest, config):
            sent.append(part)
            if len(sent) == 1:
                raise TimeoutError()
            if len(sent) == 3:
                raise TooMany("private")
            dest.write_bytes(frames(len(sent)))

        text = "测试短请求" * 100
        with self.assertRaises(EdgeRequestDeferred):
            self.render(text, send)
        self.assertEqual(self.gate.remaining(), 400)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.delays, [5, 0.5])
        self.now += 401
        self.render(text, send)
        self.assertEqual(len(sent), 4)
        self.assertEqual(sent[3], sent[2])
        self.assertEqual(sent[1] + sent[3], text)
        self.assertEqual(self.output.read_bytes(), frames(2) + frames(4))

    def test_yield_and_resume_never_repeats_finished_part(self):
        heard = []
        async def send(part, path, config):
            heard.append(part)
            path.write_bytes(frames(len(heard)))

        self.config["_voice_yield"] = lambda: bool(heard)
        with self.assertRaises(voice.VoiceDeferred):
            self.render(self.book, send)
        self.assertEqual(len(heard), 1)
        self.assertFalse(self.gate.request_lock.locked())
        self.assertFalse(self.output.exists())
        self.config["_voice_yield"] = lambda: False
        self.render(self.book, send)
        self.assertEqual("".join(heard), self.book)
        self.assertEqual(self.output.read_bytes(), frames(1) + frames(2) + frames(3))

    def test_ornaments_and_blank_lines_never_become_requests(self):
        heard = []
        async def send(part, path, config):
            heard.append(part)
            path.write_bytes(frames(len(heard)))

        gap = "\n \t" * 3000 + "。—··！" * 3000
        self.render(gap + "第一章。" + gap + "第二章。" + gap, send)
        self.assertEqual("".join(c for part in heard for c in part if c.isalnum()), "第一章第二章")
        self.assertEqual(len(heard), 2)
        with self.assertRaisesRegex(ValueError, "可朗读"):
            self.render(gap, send)
        self.assertEqual(len(heard), 2)

    def test_stop_before_first_request_and_during_backoff(self):
        calls = []
        async def send(*args):
            calls.append(True)
            raise TimeoutError()

        self.config["_stop_voice"] = lambda: True
        with self.assertRaises(voice.VoiceDeferred) as stopped:
            self.render("暂停测试", send)
        self.assertEqual(stopped.exception.reason, "stop")
        self.assertFalse(calls)
        for retry in (1, 2, 3):
            calls.clear()
            self.delays.clear()
            self.config["_stop_voice"] = lambda: len(self.delays) == retry
            with self.assertRaises(voice.VoiceDeferred) as stopped:
                self.render("暂停测试", send)
            self.assertEqual(stopped.exception.reason, "stop")
            self.assertEqual(self.delays, [5, 10, 20][:retry])
            self.assertEqual(len(calls), retry)
            self.assertFalse(self.gate.request_lock.locked())
            self.assertFalse(self.output.exists())

    def test_stop_while_reusing_checkpoint_and_during_inter_request_pause(self):
        sent = []
        async def send(part, path, config):
            sent.append(part)
            path.write_bytes(frames(len(sent)))

        self.config["_stop_voice"] = lambda: bool(self.delays)
        with self.assertRaises(voice.VoiceDeferred):
            self.render(self.book, send)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.delays, [0.5])
        self.config["_stop_voice"] = lambda: any("复用" in msg for *_, msg in self.progress)
        with self.assertRaises(voice.VoiceDeferred):
            self.render(self.book, send)
        self.assertEqual(len(sent), 1)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.gate.request_lock.locked())
        self.config["_stop_voice"] = lambda: False
        self.render(self.book, send)
        self.assertEqual("".join(sent), self.book)

    def test_damaged_parts_are_rebuilt_and_unknown_files_preserved(self):
        calls = []
        async def send(part, path, config):
            calls.append(part)
            path.write_bytes(frames(len(calls)))

        self.render(self.book, send)
        self.output.unlink()
        folder = self.cache / "edge"
        bad = next(folder.glob("*.edge1"))
        bad.write_bytes(bad.read_bytes()[:-144])
        unknown = folder / "personal.mp3"
        unknown.write_bytes(frames(9))
        self.render(self.book, send)
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.output.read_bytes().count(frames(4)), 1)
        edge_segments.cleanup(self.cache)
        self.assertEqual(set(folder.iterdir()), {bad, unknown})
        self.assertEqual(unknown.read_bytes(), frames(9))

    def test_changed_settings_and_text_have_separate_caches(self):
        sent = []
        async def send(part, path, config):
            sent.append(part)
            path.write_bytes(frames(len(sent)))

        for text, change in (("首段", {}), ("首段", {}), ("另一段", {}), ("另一段", {"rate": "+10%"}),
                             ("另一段", {"voice": "zh-CN-XiaoyiNeural"})):
            self.config.update(change)
            self.render(text, send)
            self.output.unlink()
        self.assertEqual(len(sent), 4)
        edge_segments.cleanup(self.cache)
        self.assertFalse((self.cache / "edge").exists())

    def test_never_overwrite_occupied_destination(self):
        async def occupied(part, path, config):
            self.output.write_bytes(b"existing")
            path.write_bytes(frames(1))
        with self.assertRaises(FileExistsError):
            self.render("保留已有文件", occupied)
        self.assertEqual(self.output.read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
