"""Exercise the real desktop processor and queues, offline with synthetic PCM."""
import hashlib
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, call, patch

import lux_tts
import lux_voice_store
import edge_tts
import edge_segments
import unified_app
import voice_monitor as voice
from edge_request_policy import EdgeRequestGate
from unified_app import UnifiedService


def sample(path, rate=48000):
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", ""))
        out.writeframes((b"\x00\x10" + b"\x00\x00" * 47) * 200)


class QueueTurns(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = self.root = Path(temporary.name)
        self.now = 1000
        self.gate = EdgeRequestGate(self.clock)
        self.enterContext(patch.multiple(voice, BASE_DIR=root, RETRY_STATE={}, EDGE_GATE=self.gate,
                                         RETRY_FAILED_PATH=root / "retry", FAILED_ITEMS_PATH=root / "failed.json",
                                         write_current_task=Mock(), clear_current_task=Mock()))
        self.queue, self.out = root / "queue", root / "output"
        self.config = dict(voice.default_config(), input_dir=str(self.queue), output_dir=str(self.out),
                           engine="edge_then_lux", edge_retry_count=0, lux_speed=1.25, stable_seconds=0,
                           banned_rules_dir=str(root / "rules"), failed_items_path=str(root / "failed.json"))
        voice.ensure_dirs(self.config)
        self.svc = UnifiedService(Mock())
        self.svc.daily_stats = Mock()
        self.failed = Mock()
        self.a, self.b = self.queue / "A.txt", self.queue / "B.txt"
        self.book = "".join(f"第{i:03d}段" + "甲" * 109 + "。" for i in range(39)) + "完"
        self.next_book = "示例乙书只使用虚构的合成测试文本。"
        self.a.write_text(self.book, encoding="utf-8")
        self.b.write_text(self.next_book, encoding="utf-8")
        (root / "gpu-deps").mkdir()
        weights = root / "weights" / "luxtts"
        weights.mkdir(parents=True)
        (weights / "model.pt").touch()
        reference = root / "ref.wav"
        sample(reference, 24000)
        self.resolve = self.enterContext(patch.object(lux_voice_store, "resolve_profile", return_value={
            "name": "测试", "reference": str(reference),
            "sha256": hashlib.sha256(reference.read_bytes()).hexdigest()}))
        self.enterContext(patch.object(lux_tts, "runtime_paths", return_value=(root,) * 4))
        self.real_edge = voice.edge_synthesize
        self.edge = self.enterContext(patch.object(voice, "edge_synthesize", side_effect=TimeoutError()))
        self.calls, self.audio, self.progress = [], [], []
        self.snapshots = []
        self.stop = False
        self.error_at = 39
        self.cpu_error = False
        self.warm_up = lambda: None
        self.after_segment = lambda: None
        case = self

        class Worker:
            def __init__(self, paths, job, backend, stderr):
                self.backend = backend

            def request(self, msg, timeout):
                if msg.get("op") == "warm":
                    case.warm_up()
                    return
                i = int(msg["id"])
                case.calls.append((self.backend, i))
                case.progress.append(case.svc.voice_progress.snapshot()[0])
                if self.backend == "cuda" and i == case.error_at and msg["text"] != case.next_book:
                    raise RuntimeError("Calculated padded input size per channel: (6). Kernel size: (7)")
                if self.backend == "cpu" and case.cpu_error:
                    raise RuntimeError("synthetic failure")
                sample(msg["output"])
                case.audio.append(msg["text"])
                case.after_segment()

            def close(self):
                pass

        self.enterContext(patch.object(lux_tts, "Worker", Worker))

    def clock(self):
        return self.now

    def run_once(self):
        def process(path, config):
            try:
                return self.svc._voice_process(path, config)
            finally:
                self.snapshots.append(self.svc.voice_progress.snapshot())
        return voice.process_once(self.config, processor=process, clock=self.clock,
                                  stop_checker=lambda: self.stop, on_failure=self.failed)

    def checkpoint(self):
        path = voice._receipt_path(self.a, self.book, self.config)
        receipt = voice._load_receipt(path)
        return receipt["voice_plan"], voice._segment_folder(path, receipt)

    def test_other_book_completes_then_restart_resumes_cpu_only_at_40(self):
        self.assertEqual(len(lux_tts.split_text(self.book)), 40)
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.a.read_text(encoding="utf-8"), self.book)
        self.assertFalse((self.out / "A.mp3").exists())
        self.assertTrue(voice._valid_mp3(self.out / "B.mp3"))
        self.assertIn("B", self.svc.voice_progress.snapshot()[1])
        self.assertIn("转 CPU", self.snapshots[0][2])
        self.assertIn("模型解码输入过短", self.snapshots[0][2])
        self.assertEqual(voice.load_failed_items(), {})
        plan, folder = self.checkpoint()
        self.assertTrue(plan["resume_lux"] and plan["resume_cpu"])
        self.assertEqual(len(list(folder.glob("*.wav"))), 39)
        unknown = folder / "unrelated.wav"
        unknown.write_bytes(b"keep")
        voice.RETRY_STATE.clear()
        self.now += 400
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.edge.await_count, 1)  # B saw cooldown, A resumed locally.
        self.assertEqual([c for c in self.calls if c[0] == "cpu"], [("cpu", 39)])
        self.assertIn("LuxTTS CPU", self.progress[-1])
        self.assertIn("40/40", self.progress[-1])
        self.assertEqual("".join(t for t in self.audio if t != self.next_book), self.book)
        self.assertEqual(self.resolve.call_args_list[-1].args[1], plan["lux"])
        self.assertEqual((self.out / "A.txt").read_text(encoding="utf-8"), self.book)
        self.assertEqual(sorted(p.name for p in self.out.glob("*.mp3")), ["A.mp3", "B.mp3"])
        expected = (40 * 0.2 + 39 * 0.1) / 1.25  # 100 ms gap between parts
        self.assertAlmostEqual(voice.mp3_duration_seconds(self.out / "A.mp3"), expected, delta=0.25)
        self.assertEqual(list(folder.iterdir()), [unknown])
        self.assertEqual(unknown.read_bytes(), b"keep")
        self.assertEqual(self.svc.daily_stats.add.call_args_list.count(call("lux_success")), 2)
        self.assertEqual(list(voice.voice_processing_dir(self.config).iterdir()), [])
        self.failed.assert_not_called()

    def test_occupied_peer_does_not_force_unnecessary_yield(self):
        self.config["engine"] = "lux_tts"
        (self.out / "B.mp3").write_bytes(b"occupied")
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.calls[-1], ("cpu", 39))
        self.assertEqual("".join(self.audio), self.book)
        self.assertEqual((self.out / "B.mp3").read_bytes(), b"occupied")
        self.assertTrue(self.b.exists())
        self.edge.assert_not_awaited()

    def test_stop_and_resume_without_repeating_a_segment(self):
        self.error_at = -1
        self.after_segment = lambda: setattr(self, "stop", True)
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.calls, [("cuda", 0)])
        self.assertTrue(self.a.exists() and self.b.exists())
        self.assertFalse(voice.RETRY_STATE or voice.load_failed_items())
        self.stop = False
        self.after_segment = lambda: None
        self.assertEqual(self.run_once(), 2)
        self.assertEqual("".join(self.audio), self.book + self.next_book)
        self.failed.assert_not_called()

    def test_resumed_cpu_yields_only_between_parts_after_three_minutes(self):
        self.error_at = 1
        self.assertEqual(self.run_once(), 1)
        self.now += 10
        # A brand-new book present at scan time would already have run first.
        # Simulate a new arrival in the middle of A's CPU pass.
        def arrive():
            self.now += 181
            (self.queue / "C.txt").write_text("第三本模拟队列任务。", encoding="utf-8")
            self.after_segment = lambda: None
        self.after_segment = arrive
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.run_once(), 1)
        self.assertTrue((self.out / "C.mp3").exists())
        self.assertEqual([c for c in self.calls if c[0] == "cpu"], [("cpu", 1)])
        self.assertTrue(self.a.exists())
        self.assertFalse(voice.load_failed_items())
        self.now += 6
        self.assertEqual(self.run_once(), 1)
        self.assertEqual([i for device, i in self.calls if device == "cpu"], list(range(1, 40)))
        self.failed.assert_not_called()

    def test_failed_resumed_hybrid_cpu_is_transient(self):
        self.error_at = 2
        self.config["max_terminal_failures"] = 1
        self.assertEqual(self.run_once(), 1)
        self.cpu_error = True
        self.now += 400
        self.assertEqual(self.run_once(), 0)
        self.assertTrue(self.a.exists())
        self.assertEqual(voice.failed_attempts(self.a), 0)
        self.assertEqual(len(list(self.checkpoint()[1].glob("*.wav"))), 2)
        self.failed.assert_not_called()

    def test_cold_cpu_has_time_to_save_new_progress_even_with_waiting_peer(self):
        self.error_at = 1
        self.assertEqual(self.run_once(), 1)
        self.now += 10

        def slow_load():
            self.now += 200
            (self.queue / "C.txt").write_text("在加载过程中加入的书。", encoding="utf-8")
        self.warm_up = slow_load
        self.assertEqual(self.run_once(), 1)
        self.assertTrue((self.out / "A.mp3").exists())
        self.assertTrue((self.queue / "C.txt").exists())
        self.assertEqual([i for device, i in self.calls if device == "cpu"], list(range(1, 40)))

    def test_short_interface_probe_empty_audio_has_actionable_message(self):
        self.edge.side_effect = edge_tts.exceptions.NoAudioReceived("No audio was received.")
        result = unified_app.test_edge_interface(self.config)
        self.assertIn("没有返回音频", result)
        self.assertIn("edge_then_lux", result)
        self.assertEqual(self.edge.await_count, 1)
        self.resolve.assert_not_called()

    def test_edge_queue_resumes_after_empty_response_and_final_mp3_decodes(self):
        self.config["engine"] = "edge"
        (self.out / "B.mp3").write_bytes(b"occupied")
        ffmpeg = voice._ffmpeg_executable()
        packet = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-i", str(self.root / "ref.wav"),
             "-c:a", "libmp3lame", "-ar", "24000", "-ac", "1", "-b:a", "48k",
             "-id3v2_version", "0", "-write_xing", "0", "-f", "mp3", "-"],
            capture_output=True, check=True, timeout=30, creationflags=voice.NO_WINDOW).stdout
        chunks = edge_segments.split_text(self.book)
        seen, voices = [], []

        async def stream(client):
            seen.append(next(client.texts).decode())
            voices.append(client.tts_config.voice)
            if len(seen) == 2:
                raise edge_tts.exceptions.NoAudioReceived("No audio was received.")
            yield {"type": "audio", "data": packet}

        self.edge.side_effect = self.real_edge
        self.enterContext(patch.object(voice.runtime, "configure_certifi"))
        self.enterContext(patch.object(edge_tts.Communicate, "stream", stream))
        self.enterContext(patch("aiohttp.ClientSession", side_effect=AssertionError("No live network")))
        self.assertEqual(self.run_once(), 0)
        self.assertFalse((self.out / "A.mp3").exists())
        self.assertEqual(seen, chunks[:2])
        plan, folder = self.checkpoint()
        self.assertEqual(len(list((folder / "edge").glob("*.edge1"))), 1)
        voice.RETRY_STATE.clear()
        self.now += 31
        self.assertEqual(self.run_once(), 1)
        canonical_voice = edge_tts.Communicate("离线比对", plan["edge"]).tts_config.voice
        self.assertEqual(set(voices), {canonical_voice})
        self.assertEqual(seen, chunks[:2] + chunks[1:])
        self.assertEqual("".join([seen[0], *seen[2:]]), self.book)
        output = self.out / "A.mp3"
        self.assertEqual(output.read_bytes(), packet * len(chunks))
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", str(output),
                        "-f", "null", "-"], capture_output=True, check=True, timeout=30,
                       creationflags=voice.NO_WINDOW)
        self.assertFalse(folder.exists())
        self.assertFalse(voice.load_failed_items())
        self.svc.daily_stats.add.assert_any_call("edge_success")
        self.resolve.assert_not_called()

    def test_edge_only_cooldown_then_next_book_gets_priority(self):
        self.config["engine"] = "edge"
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.edge.await_count, 1)
        self.assertTrue(self.a.exists() and self.b.exists())
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.edge.await_count, 1)
        self.now += 31
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.edge.await_args_list[1].args[0], self.next_book)
        self.assertEqual(voice.failed_attempts(self.a), 0)
        self.assertEqual(voice.failed_attempts(self.b), 0)
        self.failed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
