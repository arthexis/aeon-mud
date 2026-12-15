"""Deterministic work-count and output parity tests for the display cache."""
import contextlib
import io
import unittest
from collections import deque
from unittest import mock

from aeon_mud import commands, terminal
from aeon_mud.profiles import Profile


def reference_rows(ui, width):
    """Original forward wrap-and-evict algorithm, independent of the cache."""
    rows = deque()
    size = 0
    rules = ui.watch_rules if ui.watches_enabled else []
    for line in ui.lines:
        line = terminal._clip_ansi_line(str(line), terminal.MAX_SCROLLBACK_LINE_CHARS)
        for rule in reversed(rules):
            if rule.matches(line):
                line = f"{rule.sgr}{line}{terminal.WATCH_RESET}"
                break
        for row in terminal.wrap_ansi(line, width):
            rows.append(row)
            size += len(row.encode("utf-8", "replace"))
            while rows and (len(rows) > terminal.MAX_DISPLAY_CACHE_ROWS or
                            size > terminal.MAX_DISPLAY_CACHE_BYTES):
                size -= len(rows.popleft().encode("utf-8", "replace"))
    return list(rows) or [""]


class DisplayPerformanceTests(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(terminal, "HistoryStore"), mock.patch.object(
            terminal, "load_realm_watches", return_value=([], True)
        ):
            self.ui = terminal.MudUi(Profile("synthetic", "localhost", max_scrollback=5))
        self.addCleanup(self.ui.close)
        self.ui.history = []

    def assert_parity(self, width):
        self.assertEqual(self.ui._display_lines(width), reference_rows(self.ui, width))

    def test_append_reuses_complete_lines_and_rewraps_partial_tail(self):
        ui = self.ui
        ui.append_output("one\ntwo\nthree\npartial", watch_events=False)
        self.assert_parity(40)
        with mock.patch.object(terminal, "wrap_ansi", wraps=terminal.wrap_ansi) as wrap:
            ui.append_output(" continued\nfive\n", watch_events=False)
            ui._display_lines(40)
            self.assertEqual(wrap.call_count, 3)
        self.assert_parity(40)
        self.assert_parity(7)
        ui.append_output("six\n", watch_events=False)
        self.assert_parity(7)

    def test_retrospective_precedence_enable_disable_remove_and_resize(self):
        ui = self.ui
        ui.append_output("dragon 42\n\x1b[34mdragon 42\x1b[0m\n", watch_events=False)
        self.assert_parity(12)
        ui.add_watch("dragon", "red")
        self.assertTrue(ui._display_lines(12)[0].startswith("\x1b[31m"))
        self.assert_parity(12)
        ui.add_watch("dragon [number]", "cyan")
        self.assertTrue(ui._display_lines(12)[0].startswith("\x1b[36m"))
        self.assert_parity(4)
        ui.set_watches_enabled(False)
        self.assert_parity(4)
        ui.set_watches_enabled(True)
        self.assert_parity(4)
        ui.remove_watch("dragon [number]")
        self.assert_parity(4)
        ui.clear_watches()
        self.assert_parity(4)

    def test_exact_row_and_byte_budget_with_duplicates_and_unicode(self):
        ui = self.ui
        ui.lines = ["\x1b[31m" + "é" * 20, "repeat", "repeat", "末尾" * 9, ""]
        with mock.patch.object(terminal, "MAX_DISPLAY_CACHE_ROWS", 5), mock.patch.object(
            terminal, "MAX_DISPLAY_CACHE_BYTES", 35
        ):
            self.assert_parity(4)
            ui.append_output("new", watch_events=False)
            self.assert_parity(4)
        ui._invalidate_display_cache()
        self.assert_parity(4)

    def test_raw_line_clipping_invalidates_boundary_only(self):
        ui = self.ui
        with mock.patch.object(terminal, "MAX_SCROLLBACK_TOTAL_CHARS", 24):
            ui.append_output("abcdefghij\nklmnopqrst\n", watch_events=False)
            self.assert_parity(6)
            ui.append_output("uvwxyz\n", watch_events=False)
            self.assert_parity(6)

    def test_watch_registration_rebuilds_once_without_replaying_notifications(self):
        ui = self.ui
        ui.lines = ["dragon", "old", ""]
        ui.started = True
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
            commands, "save_realm_watches"
        ) as save, mock.patch.object(ui.watch_bus, "feed") as feed, mock.patch.object(
            ui, "_display_lines", wraps=ui._display_lines
        ) as display:
            commands.handle_watch_command("//watch dragon --sound notice", mock.Mock(), ui)
            self.assertEqual(display.call_count, 1)
            save.assert_called_once()
            feed.assert_not_called()
            self.assertTrue(ui._display_cache_rows[0].startswith("\x1b[33m"))
            display.reset_mock()
            ui.set_watches_enabled(True)
            display.assert_not_called()
            ui.append_output("dragon\n")
            feed.assert_called_once()
        ui.started = False

    def test_matching_strips_ansi_once_for_multiple_rules(self):
        rules = [terminal.make_watch_rule(f"unmatched{i}", "red") for i in range(12)]
        with mock.patch.object(terminal, "strip_ansi", wraps=terminal.strip_ansi) as strip:
            self.assertEqual(terminal.apply_watch_rules("\x1b[34mtext\x1b[0m", rules),
                             "\x1b[34mtext\x1b[0m")
            strip.assert_called_once()


if __name__ == "__main__":
    unittest.main()
