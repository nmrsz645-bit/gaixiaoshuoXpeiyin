"""LuxTTS断点测试。使用虚构文本和手写的微型 PCM 样本，不加载模型或真实音频。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

import lux_tts


def sample(path, marker, channels=1, rate=48000):
    with wave.open(str(path), "wb") as out:
        out.setparams((channels, 2, rate, 0, "NONE", ""))
        out.writeframes(marker.to_bytes(2, "little") * 240 * channels)


class LuxResumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.reference = self.root / "synthetic.wav"
        sample(self.reference, 1000)
        engine = self.root / "runtime"
        (engine / "gpu-deps").mkdir(parents=True)
        (engine / "weights/luxtts").mkdir(parents=True)
        (engine / "weights/luxtts/model.pt").write_bytes(b"fixture")
        self.resume = self.root / "进度"
        self.output = self.root / "out.mp3"
        self.calls, self.progress, self.encoded = [], [], []
        self.fail = set()
        self.fixture_type = None
        self.options = dict(voice="test", use_random_voice=False,
                            lux_reference_path=str(self.reference),
                            _checkpoint_dir=self.resume,
                            _voice_progress=lambda *args: self.progress.append(args))
        fixture = self

        class FakeWorker:
            def __init__(self, paths, job, backend, stderr):
                self.backend = backend
                self.stderr = stderr

            def request(self, payload, timeout):
                if payload["id"] == "warm":
                    return
                index = int(payload["id"])
                fixture.calls.append((self.backend, index, payload["text"]))
                if (self.backend, index) in fixture.fail:
                    self.stderr.write(b"synthetic-private-sample: Kernel size can't be greater than actual input size")
                    raise RuntimeError("synthetic test")
                path = Path(payload["output"])
                sample(path, 0 if fixture.fixture_type == "silent" else 256 + index,
                       channels=2 if fixture.fixture_type == "stereo" else 1,
                       rate=24000 if fixture.fixture_type == "wrong_rate" else 48000)
                if fixture.fixture_type == "truncated":
                    path.write_bytes(path.read_bytes()[:-3])

            def close(self):
                pass

        def encode(path, target, speed, ffmpeg):
            with wave.open(str(path), "rb") as f:
                pcm = f.readframes(f.getnframes())
            self.encoded.append((speed, pcm))
            target.write_bytes(b"mp3-fixture")

        self.enterContext(patch.object(lux_tts, "Worker", FakeWorker))
        self.enterContext(patch.object(lux_tts, "runtime_paths", return_value=(None, None, None, engine)))
        self.enterContext(patch.object(lux_tts, "encode_mp3", side_effect=encode))

    def render(self, text, **changes):
        return lux_tts.synthesize(text, self.output, dict(self.options, **changes))

    def test_one_letter_or_punctuation_tail_is_balanced(self):
        for tail in ("甲", "呀！", "。", "！！！……\n", "  “是。”", "\n" * 20 + "完"):
            with self.subTest(tail=tail):
                text = "甲" * 114 + "。" + tail
                chunks = lux_tts.split_text(text)
                self.assertEqual("".join(chunks), text)
                self.assertTrue(all(len(s) <= 115 and sum(c.isalnum() for c in s) >= 12 for s in chunks))

    def test_decorative_line_and_brief_whole_input_preserve_words(self):
        text = "晨" * 90 + "\n" + "……" * 25 + "\n" + "晴" * 112 + "。"
        chunks = lux_tts.split_text(text)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(1 <= len(s) <= 115 and any(c.isalnum() for c in s) for s in chunks))
        self.assertEqual(lux_tts.split_text("好。"), ["好。"])
        with self.assertRaises(ValueError):
            lux_tts.split_text("。 …… ")

    def test_sparse_text_with_extreme_pauses_no_spoken_padding(self):
        for text in ("……" * 2000 + "好！", "不" + "？！" * 100 + "对。",
                     "海" * 114 + "。" * 250 + "尾", "\n" * 200 + "晴" + " \n" * 180):
            with self.subTest(length=len(text)):
                chunks = lux_tts.split_text(text)
                self.assertTrue(all(len(s) <= 115 and any(c.isalnum() for c in s) for s in chunks))
                self.assertEqual([c for c in text if c.isalnum()],
                                 [c for c in "".join(chunks) if c.isalnum()])
                if sum(c.isalnum() for c in text) < 12:
                    self.assertEqual(len(chunks), 1)

    def test_24khz_reference_does_not_change_worker_output_rate(self):
        sample(self.reference, 500, rate=24000)
        self.render("风吹过山谷。")
        with wave.open(str(next(self.resume.glob("*.wav"))), "rb") as audio:
            self.assertEqual(audio.getframerate(), 48000)

    def test_gpu_dies_on_40_cpu_starts_on_40_no_duplicate_audio(self):
        text = "碧" * (39 * 115) + "好。"
        self.fail = {("cuda", 39)}
        self.render(text)
        self.assertEqual([(b, i) for b, i, _ in self.calls],
                         [("cuda", i) for i in range(40)] + [("cpu", 39)])
        self.assertEqual("".join(c for b, _, c in self.calls if b == "cuda"), text)
        self.assertEqual(self.calls[-1][2], self.calls[-2][2])
        expected = (b"\0\0" * 4800).join((256 + i).to_bytes(2, "little") * 240 for i in range(40))
        self.assertEqual(self.encoded[0][1], expected)
        self.assertTrue(any(n == 40 and "模型解码输入过短" in m for _, n, _, m in self.progress))
        self.assertTrue(all("synthetic-private-sample" not in m for _, _, _, m in self.progress))
        self.assertTrue(any(b == "LuxTTS CPU" and n == 40 for b, n, _, _ in self.progress))

    def test_fallback_also_works_without_durable_job_for_preview(self):
        self.fail = {("cuda", 1)}
        self.render("月" * 230, _checkpoint_dir=None)
        self.assertEqual([(b, i) for b, i, _ in self.calls], [("cuda", 0), ("cuda", 1), ("cpu", 1)])
        self.assertFalse(self.resume.exists())

    def test_defer_before_cpu_preserves_39_and_uses_only_missing_part(self):
        text = "甲" * 4600
        self.fail = {("cuda", 39)}
        before_cpu = []
        with self.assertRaises(lux_tts.LuxYield):
            self.render(text, _before_cpu=lambda: before_cpu.append(True), _voice_yield=lambda: bool(before_cpu))
        self.assertFalse(self.output.exists())
        self.assertEqual(len(list(self.resume.glob("*.json"))), 39)
        self.assertEqual(len(self.calls), 40)
        self.calls.clear()
        self.render(text, lux_backend="cpu")
        self.assertEqual(self.calls, [("cpu", 39, "甲" * 115)])

    def test_fresh_interpreter_reopens_only_fully_persisted_parts(self):
        with self.assertRaises(lux_tts.LuxYield):
            self.render("蓝" * 460, _voice_yield=lambda: len(self.calls) >= 2)
        code = """import lux_tts,sys
store = lux_tts._Parts('蓝'*460, 'test', sys.argv[2], {'_checkpoint_dir':sys.argv[1]})
print(sorted(store.done), store.first_missing())"""
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code,
                                 str(self.resume), lux_tts.digest(self.reference)],
                                cwd=Path(__file__).resolve().parent, capture_output=True, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20)
        self.assertEqual(result.stdout.strip(), b"[0, 1] 2")
        self.assertFalse(self.output.exists())

    def test_failure_retries_from_missing_index_after_both_engines_fail(self):
        self.fail = {("cuda", 1), ("cpu", 1)}
        text = "晴" * 345
        with self.assertRaises(RuntimeError):
            self.render(text)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.encoded)
        self.assertEqual(len(self.calls), 3)
        self.fail.clear()
        self.calls.clear()
        self.render(text)
        self.assertEqual([i for _, i, _ in self.calls], [1, 2])

    def test_corruption_is_not_reused_and_only_bad_index_is_rebuilt(self):
        text = "晴" * 345
        self.render(text)
        self.output.unlink()
        corrupted = next(self.resume.glob("p00001-*.wav"))
        sample(corrupted, 812)
        self.calls.clear()
        self.render(text)
        self.assertEqual([i for _, i, _ in self.calls], [1])
        self.assertEqual(self.encoded[0], self.encoded[1])
        self.assertTrue(corrupted.exists())
        self.assertEqual(len(list(self.resume.glob("*.wav"))), 4)

    def test_wrong_book_reference_and_voice_never_share_segments(self):
        for voice, text in [("A", "甲" * 230), ("B", "甲" * 230), ("B", "乙" * 230)]:
            self.calls.clear()
            self.render(text, voice=voice)
            self.output.unlink()
            self.assertEqual(len(self.calls), 2)
        self.calls.clear()
        sample(self.reference, 1234)
        self.render("乙" * 230, voice="B")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(list(self.resume.glob("*.json"))), 8)
        self.assertNotIn("乙", "".join(p.read_text("ascii") for p in self.resume.glob("*.json")))

    def test_invalid_parts_never_pass_to_encoder(self):
        for invalid in ("silent", "stereo", "truncated", "wrong_rate"):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                self.fixture_type = invalid
                self.render("天气晴朗。")
            self.assertFalse(self.output.exists())
            self.assertFalse(list(self.resume.glob("*.json")))
        self.assertFalse(self.encoded)

    def test_after_encode_failure_retry_does_not_warm_or_synthesize(self):
        text = "山" * 230
        with patch.object(lux_tts, "encode_mp3", side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError):
                self.render(text)
        self.assertFalse(self.output.exists())
        with patch.object(lux_tts, "Worker", side_effect=AssertionError("already rendered")):
            self.render(text, lux_speed=1.5)
        self.assertEqual(self.encoded[-1][0], 1.5)

    def test_corrupt_and_unknown_files_and_edge_subtree_survive_cleanup(self):
        self.render("山" * 230)
        foreign = self.resume / "edge"
        foreign.mkdir()
        unknown = foreign / "audio.mp3"
        unknown.write_bytes(b"keep")
        bad = next(self.resume.glob("p00000-*.json"))
        bad.write_bytes(b"broken")
        preserved = [unknown, bad, bad.with_suffix(".wav"), self.resume / "unrelated.txt"]
        preserved[-1].write_text("unrelated")
        before = [p.read_bytes() for p in preserved]
        lux_tts.clear_checkpoints(self.resume)
        self.assertEqual([p.read_bytes() for p in preserved], before)
        self.assertFalse(list(self.resume.glob("p00001-*")))
        self.assertTrue(self.output.exists())

    def test_hardlinked_audio_not_cleaned_or_reused(self):
        self.render("正文")
        self.output.unlink()
        old = next(self.resume.glob("*.wav"))
        link = self.root / "other.wav"
        os.link(old, link)
        self.calls.clear()
        self.render("正文")
        self.assertEqual(len(self.calls), 1)
        lux_tts.clear_checkpoints(self.resume)
        self.assertTrue(old.exists())
        self.assertEqual(old.read_bytes(), link.read_bytes())

    def test_unknown_metadata_cannot_redirect_cleanup(self):
        self.resume.mkdir()
        marker = self.resume / "p00000-0123456789ab.json"
        sample(marker.with_suffix(".wav"), 200)
        digest = hashlib.sha256(marker.with_suffix(".wav").read_bytes()).hexdigest()
        marker.write_text(json.dumps({"format": lux_tts.PART_VERSION, "plan": "e"*64, "index": 0,
                                      "audio_sha256": digest, "path": str(self.reference)}))
        lux_tts.clear_checkpoints(self.resume)
        self.assertTrue(self.reference.exists())
        self.assertTrue(marker.exists())
        self.assertTrue(marker.with_suffix(".wav").exists())


if __name__ == "__main__":
    unittest.main()
