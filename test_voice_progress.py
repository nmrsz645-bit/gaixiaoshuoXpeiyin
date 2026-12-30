"""Synthetic checks only. No application startup, real queues, network or TTS."""
import json
import tempfile
import threading
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import Mock, patch

from unified_app import App, UnifiedService, VoiceProgress, initial_window_size
import voice_monitor


class VoiceProgressTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = {"input_dir": str(self.root), "engine": "edge_then_lux", "poll_seconds": 0}
        self.service = UnifiedService(Mock())
        self.service.daily_stats = Mock()
        self.service.started = True
        self.service.voice_thread = threading.current_thread()

    def test_public_title_and_latest_engine_are_visible_without_private_queue_names(self):
        job = "a" * 32
        path = self.root / f"测试标题.__rw_{job}.txt"
        markers = self.root / ".rewrite-queue-names"
        markers.mkdir()
        (markers / f"{job}.json").write_text(json.dumps({
            "queue_name": path.name, "original_name": "测试标题.txt",
        }), encoding="utf-8")

        def process(_path, config, on_success):
            callback = config["_voice_progress"]
            callback("Edge", 1, 5, "未收到音频，5 秒后改用短段重试")
            callback("LuxTTS GPU", 39, 50, "显卡处理中")
            callback("LuxTTS CPU", 40, 50, "从断点继续")
            active, _, issue = self.service.voice_progress_lines()
            for fragment in ("测试标题", "LuxTTS CPU", "第 40/50 段", "从断点继续", "已用"):
                self.assertIn(fragment, active)
            self.assertNotIn(job, active)
            self.assertNotIn(str(self.root), active)
            self.assertIn("未收到音频", issue)
            self.assertIn("Edge", issue)
            self.assertIsNotNone(self.service.voice_progress.ticket)
            on_success("lux_tts")
            return self.root / "测试标题.mp3"

        with patch.object(voice_monitor, "process_file", side_effect=process):
            result = self.service._voice_process(path, self.config)
        self.assertEqual(result.name, "测试标题.mp3")
        self.assertNotIn("_voice_progress", self.config)
        self.assertIsNone(self.service.voice_progress.ticket)
        active, completed, issue = self.service.voice_progress_lines()
        self.assertIn("等待任务", active)
        self.assertIn("测试标题", completed)
        self.assertIn("LuxTTS CPU", completed)
        self.assertIn("未收到音频", issue)
        self.service.daily_stats.add.assert_any_call("lux_success")

    def test_deferred_book_does_not_mask_new_book_or_allow_stale_callback(self):
        callbacks = []

        def process(path, config, on_success):
            callback = config["_voice_progress"]
            callbacks.append(callback)
            if path.stem == "甲":
                callback("LuxTTS GPU", 4, 10, "处理分段")
                raise voice_monitor.VoiceDeferred("cpu")
            callback("Edge", 2, 5, "继续配音")
            callbacks[0]("LuxTTS GPU", 9, 10, "迟到消息")
            active, _, issue = self.service.voice_progress_lines()
            self.assertIn("甲", issue)
            self.assertIn("暂缓", issue)
            self.assertIn("乙", active)
            self.assertNotIn("迟到消息", active)
            on_success("edge")
            return True

        with patch.object(voice_monitor, "process_file", side_effect=process):
            with self.assertRaises(voice_monitor.VoiceDeferred):
                self.service._voice_process(self.root / "甲.txt", self.config)
            self.assertTrue(self.service._voice_process(self.root / "乙.txt", self.config))
        callbacks[-1]("Edge", 3, 5, "迟到消息")
        active, completed, issue = self.service.voice_progress_lines()
        self.assertNotIn("迟到消息", active)
        self.assertIn("乙", completed)
        self.assertIn("甲", issue)
        self.service.daily_stats.add.assert_any_call("edge_success")

    def test_sensitive_details_are_not_rendered_or_rethrown_as_a_new_failure(self):
        secret = "wss://example.invalid/voice?token=this-must-not-appear"
        error = TimeoutError(secret)

        def process(path, config, on_success):
            config["_voice_progress"]("Edge", 0, 0, secret)
            self.assertNotIn("example.invalid", str(self.service.voice_progress_lines()))
            raise error

        with patch.object(voice_monitor, "process_file", side_effect=process):
            with self.assertRaises(TimeoutError) as raised:
                self.service._voice_process(self.root / "虚构书名.txt", self.config)
        self.assertIs(raised.exception, error)
        lines = self.service.voice_progress_lines()
        self.assertIn("超时", lines[2])
        self.assertNotIn("this-must-not-appear", str(lines))
        self.assertNotIn("0/0", str(lines))
        self.assertIsNone(self.service.voice_progress.ticket)

    def test_abrupt_exit_resets_active_book(self):
        with patch.object(voice_monitor, "process_file", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.service._voice_process(self.root / "虚构书名.txt", self.config)
        self.assertIsNone(self.service.voice_progress.ticket)
        self.assertNotIn("虚构书名", self.service.voice_progress_lines()[0])

    def test_queue_cooldown_callback_does_not_modify_saved_config(self):
        notices = []

        def process(config, **kwargs):
            self.service.stop_event.set()
            config["_voice_progress"]("Edge", 0, 0, "等待限流结束，约 60 秒")
            notices.append(self.service.voice_progress.snapshot()[0])
            return 0

        with patch.object(voice_monitor, "setup_logging"), \
             patch.object(voice_monitor, "recover_claimed_files"), \
             patch.object(voice_monitor, "cleanup_if_due"), \
             patch.object(voice_monitor, "load_config", return_value=self.config), \
             patch.object(voice_monitor, "process_once", side_effect=process) as scan:
            self.service._watch_voice()
        scan.assert_called_once()
        self.assertIn("Edge", notices[0])
        self.assertIn("等待限流结束", notices[0])
        self.assertNotIn("0/0", notices[0])
        self.assertNotIn("_voice_progress", self.config)

    def test_user_stop_and_worker_state_take_priority(self):
        self.service.started = False
        self.assertIn("未启动", self.service.voice_progress_lines()[0])
        self.service.started = True
        self.service.voice_thread = None
        self.assertIn("监控线程已退出", self.service.voice_progress_lines()[0])
        self.service.voice_thread = threading.current_thread()
        self.service.stop_event.set()
        self.assertIn("正在停止", self.service.voice_progress_lines()[0])
        self.service.voice_thread = None
        self.assertIn("已停止", self.service.voice_progress_lines()[0])

    def test_initial_window_size_keeps_normal_dimensions_and_accounts_for_large_fonts(self):
        for dpi in (96, 120):
            self.assertEqual(initial_window_size(dpi, 1920, 1080), "900x700")
        self.assertEqual(initial_window_size(144, 1920, 1080), "1080x840")
        self.assertEqual(initial_window_size(192, 1366, 1080), "1334x984")

    def test_background_callbacks_have_consistent_snapshots(self):
        status = VoiceProgress()
        ticket = status.begin("测试书名.txt")
        done = threading.Event()

        def worker():
            try:
                for number in range(1, 3001):
                    status.report("LuxTTS CPU", number, 3000, f"进度-{number}。", ticket=ticket)
            finally:
                done.set()

        t = threading.Thread(target=worker)
        t.start()
        while not done.is_set():
            current = status.snapshot()[0]
            if "进度-" in current:
                count = current.split("进度-")[1].split("。")[0]
                self.assertIn(f"第 {count}/3000 段", current)
        t.join(1)
        self.assertIn("第 3000/3000 段", status.snapshot()[0])

    def test_flow_panel_uses_full_wrapping_text_and_separate_refresh_timer(self):
        # Exercise the real tab on an unmapped test widget, not App.__init__.
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        page = SimpleNamespace(service=self.service, counts=tk.StringVar(root),
                               today_stats=tk.StringVar(root), progress=tk.StringVar(root),
                               enable_guard=Mock(), disable_guard=Mock(), retry_failed_rewrites=Mock(),
                               retry_failed_voices=Mock(), after=Mock())
        page.refresh_voice_progress = lambda: App.refresh_voice_progress(page)
        tabs = ttk.Notebook(root)
        App._build_flow_tab(page, tabs)
        title = "长书名" * 50
        ticket = self.service.voice_progress.begin(title + ".txt")
        self.service.voice_progress.report("LuxTTS CPU", 41, 100, "正在继续", ticket=ticket)
        page.refresh_voice_progress()
        content = page.voice_box.get("1.0", "end-1c")
        self.assertIn(title, content)
        self.assertIn("第 41/100 段", content)
        self.assertEqual(str(page.voice_box["wrap"]), "char")
        self.assertEqual(str(page.voice_box["state"]), "disabled")
        page.after.assert_called_once_with(400, page.refresh_voice_progress)
        self.service.daily_stats.snapshot.assert_not_called()
        self.service.voice_progress.finish(ticket, problem="已保留进度")
        page.refresh_voice_progress()
        self.assertIn("已保留进度", page.voice_box.get("1.0", "end-1c"))


if __name__ == "__main__":
    unittest.main()
