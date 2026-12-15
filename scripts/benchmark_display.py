"""Offline benchmark: python scripts/benchmark_display.py [--lines 5000].

Use the same script on baseline and candidate checkouts. No MUD, real
preferences, transcripts, notifications, or terminal output are touched.
"""
import argparse
import contextlib
import io
import statistics
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aeon_mud import commands, terminal
from aeon_mud.profiles import Profile


def measure(lines, repeats):
    registration, append, wrap_counts = [], [], []
    for _ in range(repeats):
        with mock.patch.object(terminal, "HistoryStore"), mock.patch.object(
            terminal, "load_realm_watches", return_value=([], True)
        ), mock.patch.object(commands, "save_realm_watches"):
            ui = terminal.MudUi(Profile("synthetic", "localhost", max_scrollback=lines))
            try:
                ui.history = []
                ui.lines = [f"\x1b[32mSynthetic message {i}: ordinary room text.\x1b[0m"
                            for i in range(lines)]
                ui.watch_rules = [terminal.make_watch_rule(f"unmatched{i}", "yellow")
                                  for i in range(8)]
                ui.started = True
                with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
                    terminal.shutil, "get_terminal_size", return_value=(100, 30)
                ):
                    ui.render()
                    t = time.perf_counter()
                    commands.handle_watch_command("//watch example --color red", mock.Mock(), ui)
                    registration.append((time.perf_counter() - t) * 1000)
                    t = time.perf_counter()
                    ui.append_output("\nNew synthetic line\n", watch_events=False)
                    append.append((time.perf_counter() - t) * 1000)
                    with mock.patch.object(terminal, "wrap_ansi", wraps=terminal.wrap_ansi) as wrap:
                        ui.append_output("Next unique line\n", watch_events=False)
                        wrap_counts.append(wrap.call_count)
            finally:
                ui.started = False
                ui.close()
    print(f"lines={lines} repeats={repeats} register_ms={statistics.median(registration):.2f} "
          f"append_ms={statistics.median(append):.2f} append_wraps={statistics.median(wrap_counts)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lines", type=int, nargs="+", default=[100, 1000, 5000])
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    for count in args.lines:
        measure(count, args.repeats)
