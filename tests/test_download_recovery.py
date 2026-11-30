"""Offline regressions for repeated inspections and unresponsive downloaders."""
import contextlib
import ctypes
import io
import os
from pathlib import Path
import re
import sys
import time
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "GUI"), str(ROOT / "savify-new")]
from process_watchdog import stream_command
from savify.track import Track
from savify.youtube_matcher import MatchConfig, NoReliableMatch, YouTubeMatcher


class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.track = Track(dict(name="Other Side - Red Bull Symphonic 2025", duration_ms=227700,
                                artists=[dict(name="Camo & Krooked")], album=dict(name="Red Bull Symphonic")))
        self.entry = dict(id="c09GZ9tK2QI", title=self.track.name, duration=228,
                          artists=[dict(name=self.track.artists[0])])
        self.provider = Mock()
        self.provider.songs.return_value = [self.entry]
        self.provider.album.return_value = [self.entry]
        self.provider.videos.return_value = [self.entry]
        self.provider.inspect.return_value = dict(self.entry, title="Other Side (feat. Rezar) [Red Bull Symphonic]")
        self.store = Mock()
        self.store.override.return_value = self.store.cached.return_value = None
        self.store.audit_path = "offline-fixture.jsonl"
        self.logger = Mock()
        self.matcher = YouTubeMatcher(self.provider, self.store, self.logger, MatchConfig())

    def exhaust(self):
        with self.assertRaises(NoReliableMatch):
            list(self.matcher.candidates(self.track))

    def test_same_rejected_video_is_inspected_once_across_fallbacks(self):
        self.exhaust()
        self.provider.inspect.assert_called_once_with("https://www.youtube.com/watch?v=c09GZ9tK2QI")
        self.assertGreater(self.provider.songs.call_count + self.provider.videos.call_count, 1)
        self.assertTrue(any("Checking recording" in call.args[0] for call in self.logger.info.call_args_list))
        self.assertTrue(any(call.args[1] == "rejected" for call in self.store.record.call_args_list))

    def test_inspections_are_not_shared_with_the_next_track_or_run(self):
        self.exhaust()
        self.exhaust()
        self.assertEqual(self.provider.inspect.call_count, 2)

    def test_broken_extractor_is_not_retried_by_each_search(self):
        self.provider.inspect.side_effect = OSError("fixture network failure")
        self.exhaust()
        self.assertEqual(self.provider.inspect.call_count, 1)
        failures = [call for call in self.store.record.call_args_list if call.args[1] == "inspection_failed"]
        self.assertEqual(len(failures), 1)

    def test_later_music_credits_can_resolve_missing_artist_without_refetching(self):
        self.track.name = "Example Song"
        basic = dict(id="c09GZ9tK2QI", title=self.track.name, duration=228)
        rich = dict(basic, artists=[dict(name=self.track.artists[0])])
        self.provider.songs.return_value = [basic]
        self.provider.inspect.return_value = basic
        self.provider.album.return_value = [rich]
        match = next(self.matcher.candidates(self.track))
        self.assertEqual(match.video_id, "c09GZ9tK2QI")
        self.assertEqual(self.provider.inspect.call_count, 1)
        self.assertNotIn("artists", basic)

    def test_manual_override_and_successful_match_checks_still_work(self):
        self.store.override.return_value = "https://www.youtube.com/watch?v=c09GZ9tK2QI"
        match = next(self.matcher.candidates(self.track))
        self.assertTrue(match.manual)
        self.provider.songs.assert_not_called()


class WatchdogTests(unittest.TestCase):
    def run_child(self, mode, timeout=0.5, status_interval=60):
        output = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(output):
            code = stream_command([sys.executable, "-u", ROOT / "tests" / "download_fixture.py", mode],
                                  cwd=ROOT, env=os.environ.copy(), idle_timeout=timeout,
                                  status_interval=status_interval)
        return code, output.getvalue(), time.monotonic() - started

    def assert_children_exited(self, output):
        pids = re.findall(r"CHILD_PID=(\d+)", output)
        self.assertTrue(pids, output)
        if os.name != "nt":
            return  # Windows Job Object integration is the supported GUI target.
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        for pid in pids:
            handle = kernel.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
            if handle:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0, f"Child {pid} survived")
                finally:
                    kernel.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)  # No such process.

    def test_silent_hang_kills_children_then_next_item_can_run(self):
        code, output, elapsed = self.run_child("hang", status_interval=0.15)
        self.assertEqual(code, 124)
        self.assertIn("Waiting for downloader output", output)
        self.assertIn("queue will continue", output)
        self.assertLess(elapsed, 6)
        self.assert_children_exited(output)
        code, output, _ = self.run_child("exit")
        self.assertEqual(code, 7)
        self.assertIn("Completed fixture", output)
        self.assertIn("stderr fixture", output)

    def test_partial_unicode_output_resets_deadline_without_newlines(self):
        code, output, elapsed = self.run_child("partial", timeout=0.4)
        self.assertEqual(code, 0)
        self.assertEqual(output, "Grüße 音楽\n")
        self.assertGreater(elapsed, 0.8)

    def test_parent_exit_does_not_wait_forever_on_inherited_output_pipe(self):
        code, output, elapsed = self.run_child("orphan")
        self.assertEqual(code, 0)
        self.assertLess(elapsed, 6)
        self.assert_children_exited(output)

    def test_closed_output_does_not_bypass_timeout(self):
        code, _, elapsed = self.run_child("closed")
        self.assertEqual(code, 124)
        self.assertLess(elapsed, 6)

    def test_zero_disables_timeout(self):
        code, output, elapsed = self.run_child("quiet", timeout=0)
        self.assertEqual(code, 0)
        self.assertIn("Quiet task finished", output)
        self.assertGreater(elapsed, 0.6)

    def test_verbose_output_is_drained_without_a_pipe_deadlock(self):
        code, output, _ = self.run_child("flood", timeout=2)
        self.assertEqual(code, 0)
        self.assertIn("line 19999", output)
        self.assertIn("FLOOD COMPLETE", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
