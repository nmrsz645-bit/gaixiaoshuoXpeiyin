import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import lux_tts
import unified_app
import voice_monitor
from novel_monitor import temp_cleanup
from novel_monitor.file_utils import EXPIRED_OUTPUT_DIR


class TempCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.queue = self.root / "已改完成"
        self.output = self.root / "自选完成目录"
        self.stage = self.output / ".voice-staging"
        self.preview = self.root / "试听"
        for folder in (self.queue, self.stage, self.preview):
            folder.mkdir(parents=True)
        # Simulate a future scan without altering Windows file creation times.
        self.cutoff = int(time.time()) + 3600
        self.now = self.cutoff + 72 * 3600

    def make(self, path, contents=b"fixture"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def clean(self, stopped=lambda: False):
        with patch.object(temp_cleanup, "time") as clock:
            clock.time.return_value = self.now
            return temp_cleanup.cleanup_stale_temps(self.queue, self.output, self.preview, stopped)

    def test_strictly_older_than_72_hours_only(self):
        old = self.make(self.stage / ("a" * 32 + ".mp3.tmp"))
        exact = self.make(self.stage / ("b" * 32 + ".mp3.tmp"))
        recent = self.make(self.stage / ("c" * 32 + ".mp3.tmp"))
        trim = self.make(self.stage / f".{'a' * 32}.{'b' * 32}.trim.mp3")
        for path, timestamp in ((old, self.cutoff - 1), (exact, self.cutoff), (recent, self.cutoff + 1)):
            os.utime(path, (timestamp, timestamp))
        self.assertEqual(self.clean(), 2)
        self.assertFalse(old.exists())
        self.assertFalse(trim.exists())
        self.assertTrue(exact.exists())
        self.assertTrue(recent.exists())
        self.assertEqual(self.clean(), 0)

    def test_old_business_files_recycled_books_and_unrecognized_files_are_preserved(self):
        name = "f" * 32
        protected = [
            self.queue / "待配音.txt", self.queue / "已改.preparation.json",
            self.queue / ".voice-processing" / name / "待配音.txt",
            self.root / ".voice-receipts" / "progress.json",
            self.stage / f"{name}.mp3", self.stage / f"{name}.txt",
            self.stage / "user.mp3.tmp", self.stage / "notes.tmp",
            self.output / "成品.mp3", self.output / "成品.txt",
            self.output / EXPIRED_OUTPUT_DIR / "tmpabcdefgh" / "旧成品.mp3",
            self.output / EXPIRED_OUTPUT_DIR / "tmpabcdefgh" / "旧成品.txt",
            self.output / f"{name}.mp3.tmp", self.preview / "试听.mp3",
        ]
        for path in protected:
            self.make(path)
        self.assertEqual(self.clean(), 0)
        for path in protected:
            self.assertEqual(path.read_bytes(), b"fixture")

    def test_publishing_copy_requires_matching_voice_handoff(self):
        job = "b" * 32
        pending = self.make(self.queue / f".{job}.publishing")
        receipt = self.queue / ".voice-handoffs" / f"{job}.json"
        for value in (None, b"bad-json", b'{"job_id":"another-job"}'):
            if value:
                self.make(receipt, value)
            self.assertEqual(self.clean(), 0)
            self.assertTrue(pending.exists())
        accepted = json.dumps({"job_id": job}).encode()
        self.make(receipt, accepted)
        self.assertEqual(self.clean(), 1)
        self.assertFalse(pending.exists())
        self.assertEqual(receipt.read_bytes(), accepted)

    def test_stale_render_files_are_disposable_only_as_an_idle_job(self):
        for parent in (self.stage, self.preview):
            with self.subTest(parent=parent):
                render = parent / "lux-render-1ab3_cd4"
                job = render / "cpu"
                self.make(job / "reference.wav")
                self.make(job / "worker-stderr.txt")
                self.make(job / "00001.wav")
                self.make(job / "combined.wav")
                self.make(job / "cache" / "librosa" / "clip.nbc")
                part = self.make(job / "lux-out-01234567.part")
                self.make(render / "encoded.mp3")
                with lux_tts.RUN_LOCK:
                    self.assertEqual(self.clean(), 0)
                os.utime(part, (self.now, self.now))
                self.assertEqual(self.clean(), 0)
                self.assertTrue((job / "00001.wav").exists())
                os.utime(part, (self.cutoff - 1, self.cutoff - 1))
                self.assertEqual(self.clean(), 7)
                self.assertFalse(render.exists())

    def test_ambiguous_render_files_and_shared_files_are_skipped(self):
        job = self.stage / "lux-render-12345678" / "cuda"
        files = [self.make(job / name) for name in ("reference.wav", "worker-stderr.txt", "00000.wav", "用户.mp3")]
        shared = self.make(self.stage / ("b" * 32 + ".mp3.tmp"))
        os.link(shared, self.output / "shared.mp3")
        self.assertEqual(self.clean(), 0)
        self.assertTrue(all(path.exists() for path in [*files, shared]))

    def test_protected_location_and_redirected_staging_are_skipped(self):
        self.output = self.output / EXPIRED_OUTPUT_DIR / "tmpabcdefgh"
        item = self.make(self.output / ".voice-staging" / ("d" * 32 + ".mp3.tmp"))
        self.assertEqual(self.clean(), 0)
        self.assertTrue(item.exists())
        self.output = self.root / "changed"
        self.output.mkdir()
        redirected = self.output / ".voice-staging"
        target = self.make(self.stage / ("f" * 32 + ".mp3.tmp"))
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.stage), str(redirected))
        else:
            redirected.symlink_to(self.stage, target_is_directory=True)
        self.assertEqual(self.clean(), 0)
        self.assertTrue(target.exists())

    def test_unknown_lux_subfolder_and_busy_segment_preserve_render_markers(self):
        job = self.stage / "lux-render-abcd1234" / "cpu"
        reference = self.make(job / "reference.wav")
        marker = self.make(job / "worker-stderr.txt")
        segment = self.make(job / "00000.wav")
        unknown = job / "个人留存"
        unknown.mkdir()
        self.assertEqual(self.clean(), 0)
        self.assertTrue(unknown.is_dir())
        unknown.rmdir()
        with patch.object(Path, "unlink", side_effect=PermissionError) as remove:
            self.assertEqual(self.clean(), 0)
            remove.assert_called_once()
        self.assertTrue(all(path.exists() for path in (reference, marker, segment)))
        self.assertEqual(self.clean(), 3)

    def test_stop_file_changed_and_delete_error_do_not_force_cleanup(self):
        item = self.make(self.stage / ("4" * 32 + ".mp3.tmp"))
        self.assertEqual(self.clean(stopped=lambda: True), 0)
        before = item.lstat()
        item.write_bytes(b"still growing")
        self.assertEqual(temp_cleanup._unlink_unchanged(item, before), 0)
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(self.clean(), 0)
        self.assertTrue(item.exists())
        self.assertEqual(self.clean(), 1)

    def test_desktop_worker_runs_cleanup_on_first_pass_then_hourly_even_with_empty_queue(self):
        service = unified_app.UnifiedService(Mock())
        config = dict(input_dir=str(self.queue), output_dir=str(self.output), poll_seconds=0)
        calls = []

        def process(*args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                service.stop_event.set()
            return 0

        with patch.object(voice_monitor, "setup_logging"), \
             patch.object(voice_monitor, "load_config", return_value=config), \
             patch.object(voice_monitor, "recover_claimed_files"), \
             patch.object(voice_monitor, "process_once", side_effect=process), \
             patch.object(voice_monitor, "time") as clock, \
             patch.object(voice_monitor, "cleanup_stale_temps", side_effect=[OSError, 0]) as cleanup, \
             self.assertLogs(level="ERROR"):
            clock.monotonic.side_effect = [1, 1, 3600, 3601, 3601]
            service._watch_voice()
        self.assertEqual(len(calls), 3)
        self.assertEqual(cleanup.call_count, 2)
        self.assertEqual(cleanup.call_args.args[:2], (self.queue, self.output))
