"""Windows 离线测试。使用临时配置、模拟时钟和模拟输入端，不创建窗口。"""

import codecs
import json
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("AutoTyper 需要 Windows API")

import main


class TextTests(unittest.TestCase):
    def test_bundled_sample_keeps_whitespace(self):
        raw = (main.BASE / "测试文本.txt").read_bytes()
        text, encoding = main.decode_text(raw, self.fail)
        self.assertEqual(encoding, "UTF-8 BOM")
        self.assertEqual((len(text), text.count("\n")), (162, 5))
        lines = text.split("\n")
        self.assertTrue(lines[0].startswith("  ") and lines[0].endswith("  "))
        self.assertIn(b"\r\n\t", raw)
        self.assertTrue(lines[1].startswith("    "))
        self.assertEqual(lines[2], "")
        self.assertTrue(lines[3].startswith("　　"))
        self.assertFalse(text.endswith("\n"))

    def test_unambiguous_text_needs_no_prompt(self):
        cases = [
            (b"a\tb\r\nc\rd", "a    b\nc\nd", "UTF-8"),
            ("你好🙂".encode("utf-8-sig"), "你好🙂", "UTF-8 BOM"),
            ("中文".encode("gbk"), "中文", "GBK"),
        ]
        for raw, expected, encoding in cases:
            with self.subTest(encoding=encoding):
                self.assertEqual(main.decode_text(raw, self.fail), (expected, encoding))

    def test_ambiguous_encoding_requires_confirmation(self):
        raw = b"\xc2\xa9"
        choose = Mock(return_value="GBK")
        self.assertEqual(main.decode_text(raw, choose), ("漏", "GBK"))
        choose.assert_called_once_with({"UTF-8": "©", "GBK": "漏"})
        with self.assertRaises(ValueError):
            main.decode_text(raw, lambda choices: None)

    def test_invalid_text(self):
        for raw in (b"", codecs.BOM_UTF8, b"\xff", b"a\0b", b"a\x7f", "A".encode("utf-16")):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                main.decode_text(raw, self.fail)

    def test_failed_reload_clears_previous_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "测试.txt"
            path.write_bytes(b"first\nsecond")
            doc = main.Document(path)
            doc.load(self.fail)
            self.assertEqual(doc.lines, 2)
            doc.start, doc.completed = "4", True
            path.unlink()
            doc.load(self.fail)
            self.assertTrue(doc.error)
            self.assertEqual((doc.text, doc.encoding, doc.lines), ("", "", 0))
            self.assertEqual((doc.start, doc.completed), ("1", False))


class ConfigTests(unittest.TestCase):
    def test_valid_limits(self):
        for speed, delay, resume, opacity in [(1, 1, 0, 50), (100, 60, 60, 100)]:
            values = dict(speed=speed, delay=delay, resume=resume, opacity=opacity)
            strings = {key: str(value) for key, value in values.items()}
            self.assertEqual(main.clean_config(strings), {**main.DEFAULT, **values})

    def test_invalid_options_and_duplicate_keys(self):
        for config in [
            None, {"speed": 0}, {"speed": 101}, {"speed": "1.5"}, {"delay": 0},
            {"resume": -1}, {"opacity": 49}, {"theme": "invalid"}, {"stop_key": "F12"},
            {"start_key": "F1", "pause_key": "F1"},
        ]:
            with self.subTest(config=config), self.assertRaises(ValueError):
                main.clean_config(config)

    def test_preferences_only_and_corrupt_file_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            with patch.object(main, "SETTINGS", path):
                self.assertEqual(main.read_config(), (main.DEFAULT, ""))
                main.save_config({"theme": "dark", "text": "private", "path": "private.txt"})
                expected = {**main.DEFAULT, "theme": "dark"}
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
                self.assertEqual(main.read_config(), (expected, ""))
                path.write_bytes(b"{")
                config, warning = main.read_config()
                self.assertEqual(config, main.DEFAULT)
                self.assertTrue(warning)


class JobTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.port = Mock(spec=main.WindowsPort)
        self.port.target.return_value = (1, 2, 3)
        self.port.ready.return_value = self.port.alive.return_value = True
        self.job = main.Job("甲🙂乙\n", start=2, rate=2, delay=1, resume=2,
                            port=self.port, clock=lambda: self.now)

    def tick(self, now):
        self.now = now
        self.job.tick()

    def sent_text(self):
        return "".join(args[0] for args, _ in self.port.send.call_args_list)

    def test_invalid_text_or_start(self):
        for text, start in [("", 1), ("ab", 0), ("ab", 3)]:
            with self.subTest(text=text, start=start), self.assertRaises(ValueError):
                main.Job(text, start, 10, 1, 0, self.port)

    def test_one_based_start_countdown_and_completion(self):
        self.assertEqual((self.job.total, self.job.remaining), (3, 1.5))
        self.tick(0.99)
        self.port.target.assert_not_called()
        self.port.send.assert_not_called()
        self.tick(1)
        self.tick(1.49)
        self.assertEqual(self.sent_text(), "🙂")
        self.tick(1.5)
        self.tick(2)
        self.tick(3)
        self.assertEqual(self.sent_text(), "🙂乙\n")
        self.assertEqual((self.job.state, self.job.remaining), ("completed", 0))

    def test_delayed_tick_does_not_burst(self):
        self.tick(1)
        self.tick(10)
        self.tick(10)
        self.assertEqual(self.sent_text(), "🙂乙")

    def test_missing_target_cancels_before_first_character(self):
        self.port.target.return_value = None
        self.tick(1)
        self.tick(2)
        self.assertEqual(self.job.state, "cancelled")
        self.port.send.assert_not_called()

    def test_focus_change_requires_explicit_resume_and_delay(self):
        self.tick(1)
        self.port.ready.return_value = False
        self.tick(2)
        self.job.toggle()
        self.assertEqual(self.job.state, "paused")
        self.port.ready.return_value = True
        self.tick(3)
        self.job.toggle()
        self.tick(4.99)
        self.assertEqual(self.job.state, "resuming")
        self.assertEqual(self.sent_text(), "🙂")
        self.tick(5)
        self.assertEqual(self.sent_text(), "🙂乙")
        self.port.target.assert_called_once_with()

    def test_closed_window_ends_paused_job(self):
        self.tick(1)
        self.job.toggle()
        self.port.alive.return_value = False
        self.tick(2)
        self.assertEqual(self.job.state, "failed")
        self.assertEqual(self.sent_text(), "🙂")

    def test_stop_during_resume_prevents_further_input(self):
        self.tick(1)
        self.job.toggle()
        self.job.toggle()
        self.job.stop()
        self.tick(5)
        self.assertEqual((self.job.state, self.job.sent), ("stopped", 0))
        self.assertEqual(self.sent_text(), "🙂")

    def test_interruption_pauses_without_counting_unsent_character(self):
        self.port.send.side_effect = InterruptedError
        self.tick(1)
        self.assertEqual((self.job.state, self.job.sent), ("paused", 0))

    def test_send_error_never_retries_automatically(self):
        self.port.send.side_effect = OSError
        self.tick(1)
        self.tick(2)
        self.assertEqual((self.job.state, self.job.sent), ("failed", 0))
        self.port.send.assert_called_once_with("🙂")


class AppSafetyTests(unittest.TestCase):
    def setUp(self):
        # 跳过 Tk 初始化，仅运行事件调度逻辑。
        self.app = main.App.__new__(main.App)
        self.app.modal = self.app.closing = False
        self.port = self.app.port = Mock(spec=main.WindowsPort)
        self.port.messages = deque()
        self.port.active_hooks = []
        self.port.aborting = False
        self.app.finish = Mock()
        self.app.job = main.Job("a", 1, 10, 1, 0, self.port, clock=lambda: 0)

    def test_hotkey_error_blocks_start(self):
        self.app.job = None
        self.app.hoterror = "无法注册快捷键"
        self.app.inputs = Mock()
        self.app.begin()
        self.app.inputs.assert_not_called()
        self.assertIsNone(self.app.job)

    def test_failed_guard_setup_blocks_input(self):
        self.app.job.deadline = 0
        self.port.arm.side_effect = OSError
        self.app.cycle()
        self.assertEqual(self.app.job.state, "failed")
        self.app.finish.assert_called_once_with()
        self.port.send.assert_not_called()

    def test_stop_has_priority_over_queued_start(self):
        self.app.begin = Mock()
        self.port.messages.extend([1, 3])
        self.app.cycle()
        self.assertEqual(self.app.job.state, "stopped")
        self.app.begin.assert_not_called()
        self.port.send.assert_not_called()
        self.assertFalse(self.port.messages)
