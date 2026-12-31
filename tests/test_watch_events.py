"""Watch event matching, action parsing, gway dispatch and bounded delivery."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from aeon_mud import commands, profiles, realm_watches, terminal, watch_events
from support import make_profile


class WatchEventTests(unittest.TestCase):
    def profile(self):
        return make_profile(name="realm", host="mud.example", port=4000)

    def test_sound_names_and_argv(self):
        self.assertEqual(watch_events.parse_sound("notice"), (None, "notice"))
        self.assertEqual(watch_events.sound_argv("notice"),
                         ["gway-lcd-sound", "sound", "play", "notice", "--motif", "aeon-mud"])
        self.assertEqual(watch_events.parse_sound("github.warning"), ("github", "warning"))
        self.assertEqual(watch_events.sound_argv("github.warning"),
                         ["gway-lcd-sound", "sound", "play", "warning", "--motif", "github"])
        for item in ("", ".notice", "github.", "a.b.c", "--help", "hi;rm", "a/b", "a b"):
            with self.subTest(item=item), self.assertRaises(ValueError):
                watch_events.parse_sound(item)
        self.assertEqual(watch_events.lcd_argv("Warning"), [
            "gway-lcd-sound", "lcd", "show", "MUD WATCH", "Warning", "--seconds", "15"])
        with self.assertRaises(ValueError):
            watch_events.lcd_argv("unsafe\ntext")

    def test_default_motif_for_existing_watches_and_silent_rules(self):
        rules = terminal.watch_rules_from_data([
            {"pattern": "alert", "color": "yellow", "sound": "notice"},
            {"pattern": "danger", "color": "red", "sound": "github.warning"},
            {"pattern": "quiet", "color": "cyan"},
        ])
        calls = []
        bus = watch_events.WatchEventBus(executor=calls.append)
        bus.feed("alert\ndanger\nquiet\n", tuple(rules), self.profile())
        bus.pending.join()
        bus.close()
        self.assertEqual(calls, [
            ["gway-lcd-sound", "sound", "play", "notice", "--motif", "aeon-mud"],
            ["gway-lcd-sound", "sound", "play", "warning", "--motif", "github"],
        ])
        self.assertEqual(terminal.watch_rules_to_data(rules)[0]["sound"], "notice")

    def test_watch_command_actions_and_legacy(self):
        self.assertEqual(commands.parse_watch_with_actions('"You have mail" --color cyan --sound github.notice --lcd "NEW MAIL" --cooldown 30'),
                         ("You have mail", "cyan", "github.notice", "NEW MAIL", 30, False, False, False))
        self.assertEqual(commands.parse_watch_with_actions('dragon red'),
                         ("dragon", "red", None, None, 5, False, False, False))
        self.assertEqual(commands.parse_watch_with_actions('"danger red" --sound notice'),
                         ("danger red", "yellow", "notice", None, 5, False, False, False))
        self.assertEqual(commands.parse_watch_with_actions('"dragon appears" --sound attention'),
                         ("dragon appears", "yellow", "attention", None, 5, False, False, False))
        self.assertEqual(commands.parse_watch_with_actions('"^dragon.*" --re --search --sound github.warning'),
                         ("^dragon.*", "yellow", "github.warning", None, 5, True, True, False))
        self.assertEqual(commands.parse_watch_with_actions('dragon --search --re'),
                         ("dragon", "yellow", None, None, 5, True, True, False))
        self.assertEqual(commands.parse_watch_with_actions('"You get [item]" --email --search'),
                         ("You get [item]", "yellow", None, None, 5, True, False, True))
        for item in ("x --sound", "x --sound a.b.c", "x --cooldown nan",
                     "x --cooldown -3", "x --lcd", "x --bad flag"):
            with self.subTest(item=item), self.assertRaises(ValueError):
                commands.parse_watch_with_actions(item)

    def test_exact_watch_registration_replaces_all_options_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            realm_watches, "realm_watch_path", return_value=Path(tmp) / "realm_watches.json"
        ), mock.patch.object(terminal.HistoryStore, "list_for", return_value=[]):
            profile = self.profile()
            ui = terminal.MudUi(profile)
            self.addCleanup(ui.close)
            dispatched = []
            ui.watch_bus.close()
            ui.watch_bus = watch_events.WatchEventBus(executor=dispatched.append)
            transcript = mock.Mock()
            commands.handle_watch_command(
                '//watch "dragon" --color red --re --search --sound old --lcd OLD --email --cooldown 10',
                transcript, ui,
            )
            commands.handle_watch_command('//watch "Dragon" --color cyan', transcript, ui)
            commands.handle_watch_command('//watch "dragon" --sound new --cooldown 0', transcript, ui)
            self.assertEqual(ui.status_message, "Updated watch dragon as yellow sound=new")
            self.assertEqual([rule.pattern for rule in ui.watch_rules], ["Dragon", "dragon"])
            expected = [{"pattern": "Dragon", "color": "cyan"},
                        {"pattern": "dragon", "color": "yellow", "sound": "new", "cooldown": 0.0}]
            self.assertEqual(realm_watches.load_realm_watches(profile), (expected, True))
            # An invalid update leaves the current registration and saved data intact.
            commands.handle_watch_command('//watch "dragon" --color invalid', transcript, ui)
            self.assertTrue(ui.status_message.startswith("Watch error:"))
            self.assertEqual(terminal.watch_rules_to_data(ui.watch_rules), expected)
            self.assertEqual(realm_watches.load_realm_watches(profile), (expected, True))
            self.assertEqual(dispatched, [])  # Local registration never replays notifications.
            ui.append_output("A dragon appears\n")
            ui.append_output("dragon appears\n")
            ui.watch_bus.pending.join()
            self.assertEqual(dispatched, [watch_events.sound_argv("new")])
            self.assertEqual(len(ui.watch_bus.receipts), 1)
            fresh = terminal.MudUi(profile)
            try:
                self.assertEqual(terminal.watch_rules_to_data(fresh.watch_rules), expected)
            finally:
                fresh.close()

    def test_legacy_duplicate_watches_keep_last_options_and_precedence(self):
        legacy = [
            {"pattern": "dragon", "color": "red", "sound": "old", "cooldown": 0},
            {"pattern": "dragon attacks", "color": "cyan"},
            {"pattern": "dragon", "color": "yellow", "sound": "new", "cooldown": 0},
        ]
        rules = terminal.watch_rules_from_data(legacy)
        self.assertEqual(terminal.watch_rules_to_data(rules), legacy[1:])
        self.assertTrue(terminal.apply_watch_rules("dragon attacks", rules).startswith("\x1b[33m"))
        dispatched = []
        bus = watch_events.WatchEventBus(executor=dispatched.append)
        self.addCleanup(bus.close)
        bus.feed("dragon appears\n", tuple(rules), self.profile())
        bus.pending.join()
        self.assertEqual(dispatched, [watch_events.sound_argv("new")])
        self.assertEqual(len(bus.receipts), 1)
        # A non-default cooldown also persists when optional actions are removed.
        replacement = terminal.make_watch_rule("dragon", "red", cooldown=19)
        self.assertEqual(terminal.watch_rules_from_data(
            terminal.watch_rules_to_data([replacement]))[0].cooldown, 19)

    def test_remote_capture_dispatch_and_persistence(self):
        args = commands.parse_watch_with_actions('"You get [item]" --remote "Found [item]"')
        self.assertEqual(args[-1], "Found [item]")
        rule = terminal.make_watch_rule("You get [item]", "cyan", remote="Found [item]", cooldown=0)
        restored = terminal.watch_rules_from_data(terminal.watch_rules_to_data([rule]))[0]
        self.assertEqual(restored.remote, rule.remote)
        self.assertIn("remote=", terminal.describe_watch_rules([restored]))
        calls = []
        bus = watch_events.WatchEventBus(executor=calls.append)
        bus.feed("You get --help {1}\n", (restored,), self.profile())
        bus.pending.join()
        self.assertEqual(calls[0][:4], ["gway-remote", "notify", "MUD watch", "--message=Found --help {1}"])
        self.assertTrue(calls[0][4].startswith("--id="))
        self.assertTrue(calls[0][5].startswith("--time="))
        bus.close()
        regex = terminal.make_watch_rule(r"(?P<actor>\w+) deals (\d+)", "red", use_regex=True,
                                         remote="[actor] dealt {2} ({0})", cooldown=0)
        calls.clear()
        bus = watch_events.WatchEventBus(executor=calls.append)
        bus.feed("Merlin deals 42\n", (regex,), self.profile())
        bus.pending.join()
        self.assertEqual(calls[0][3], "--message=Merlin dealt 42 (Merlin deals 42)")
        bus.close()
        with self.assertRaisesRegex(ValueError, "unknown remote capture"):
            terminal.make_watch_rule("hello [name]", "red", remote="[missing]")
        self.assertIn("--remote", commands.LOCAL_HELP["//watch"])
        self.assertIn("--list", commands.LOCAL_HELP["//watch"])

    def test_persistence_and_legacy_rule_upgrade(self):
        old = terminal.watch_rules_from_data([{"pattern": "alert", "color": "red"}])
        self.assertEqual(terminal.watch_rules_to_data(old), [{"pattern": "alert", "color": "red"}])
        self.assertFalse(old[0].search)
        self.assertFalse(old[0].use_regex)
        self.assertFalse(old[0].matches("some alert"))
        self.assertTrue(old[0].matches("alert here"))
        rule = terminal.make_watch_rule("dragon*", "cyan", sound="github.warning",
                                        lcd="DRAGON", cooldown=60)
        encoded = terminal.watch_rules_to_data([rule])
        self.assertEqual(encoded[0]["sound"], "github.warning")
        decoded = terminal.watch_rules_from_data(encoded)
        self.assertEqual(decoded[0].sound, rule.sound)
        self.assertEqual(decoded[0].lcd, rule.lcd)
        self.assertEqual(decoded[0].cooldown, 60)
        advanced = terminal.make_watch_rule(r"dragon\d+", "cyan", sound="notice",
                                            search=True, use_regex=True)
        round_trip = terminal.watch_rules_from_data(terminal.watch_rules_to_data([advanced]))
        self.assertTrue(round_trip[0].search)
        self.assertTrue(round_trip[0].use_regex)
        self.assertTrue(round_trip[0].matches("A dragon42 appears"))
        self.assertFalse(round_trip[0].matches("A dragon appears"))
        for bad in ({"pattern": "[", "color": "yellow", "re": True},
                    {"pattern": "danger", "color": "yellow", "search": "true"},
                    {"pattern": "danger", "color": "yellow", "re": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                terminal.watch_rules_from_data([bad])
        with self.assertRaises(ValueError):
            terminal.watch_rules_from_data([{"pattern": "dragon", "color": "red", "sound": "a.b.c"}])

    def test_fragmented_ansi_line_emits_once_and_ignores_local_feedback(self):
        called = []
        bus = watch_events.WatchEventBus(executor=lambda argv: called.append(argv))
        ui = terminal.MudUi(self.profile())
        ui.watch_bus = bus
        ui.watch_rules = [terminal.make_watch_rule("dragon", "red", search=True, sound="github.warning",
                                                    lcd="DANGER", cooldown=0)]
        ui.character = "Merlin"
        ui.append_output("\x1b[31mThe dra")
        ui.append_output("gon appears\x1b[0m\r")
        ui.append_output("\nThe dragon fled\n", watch_events=False)
        bus.pending.join()
        self.assertEqual(called, [
            ["gway-lcd-sound", "sound", "play", "warning", "--motif", "github"],
            ["gway-lcd-sound", "lcd", "show", "MUD WATCH", "DANGER", "--seconds", "15"],
        ])
        receipt = bus.receipts[0]
        self.assertEqual(receipt["status"], "delivered")
        self.assertEqual(receipt["realm"], "mud.example:4000")
        ui.close()

    def test_four_match_modes_for_highlighting_and_events(self):
        cases = [
            ("dragon", False, False, "dragon attacks", True),
            ("dragon", False, False, "A dragon attacks", False),
            ("dragon", True, False, "A dragon attacks", True),
            ("dr.gon", False, False, "dragon attacks", False),
            ("dr.gon", False, True, "dragon attacks", True),
            ("dr.gon", False, True, "A dragon attacks", False),
            ("dr.gon", True, True, "A dragon attacks", True),
            ("dragon*attacks", False, False, "dragon fiercely attacks", True),
        ]
        for pattern, search, use_regex, line, expected in cases:
            with self.subTest(pattern=pattern, search=search, re=use_regex, line=line):
                rule = terminal.make_watch_rule(pattern, "yellow", search=search,
                                                use_regex=use_regex, sound="notice", cooldown=0)
                self.assertEqual(rule.matches(line), expected)
                self.assertEqual(terminal.apply_watch_rules(line, [rule]).startswith("\x1b[33m"), expected)
                dispatched = []
                bus = watch_events.WatchEventBus(executor=lambda argv: dispatched.append(argv))
                bus.feed(line + "\n", (rule,), self.profile())
                bus.pending.join()
                self.assertEqual(len(dispatched), int(expected))
                bus.close()

    def test_literal_triple_asterisks_and_escaped_wildcards(self):
        literal = terminal.make_watch_rule("***", "red", sound="notice", cooldown=0)
        for line, expected in (
            ("*** MUD ALERT", True),
            ("A *** MUD ALERT", False),
            ("No stars here", False),
            ("** two stars", False),
        ):
            with self.subTest(line=line):
                self.assertEqual(literal.matches(line), expected)
                self.assertEqual(
                    terminal.apply_watch_rules(line, [literal]).startswith("\x1b[31m"),
                    expected,
                )
        self.assertTrue(terminal.make_watch_rule("*", "yellow").matches("anything"))
        self.assertTrue(terminal.make_watch_rule("alert*now", "red").matches("alert right now"))
        self.assertFalse(terminal.make_watch_rule("alert*now", "red").matches("other line"))
        escaped = terminal.make_watch_rule(r"\*\*\*", "cyan")
        self.assertTrue(escaped.matches("*** MUD ALERT"))
        self.assertFalse(escaped.matches("Other text"))
        # Escaping a sigil token also suppresses structured capture parsing.
        escaped_sigil = terminal.make_watch_rule(r"\[target\]", "cyan")
        self.assertTrue(escaped_sigil.matches("[target] is here"))
        self.assertEqual(escaped_sigil.captures(escaped_sigil.match("[target] is here"))["named"], {})
        matched = []
        bus = watch_events.WatchEventBus(executor=lambda argv: matched.append(argv))
        bus.feed("No stars\n*** watch this\n", (literal,), self.profile())
        bus.pending.join()
        self.assertEqual(len(matched), 1)
        bus.close()
        self.assertEqual(terminal.watch_rules_from_data(
            terminal.watch_rules_to_data([literal])
        )[0].matches("No stars"), False)

    def test_invalid_regex_rejected_cleanly(self):
        for pattern in ("[", "(", "*"):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, "invalid watch regex"):
                terminal.make_watch_rule(pattern, "cyan", use_regex=True)
        self.assertTrue(terminal.make_watch_rule("*", "yellow").matches("anything"))

    def test_sigil_capture_values_are_structured_in_email_event(self):
        events = []
        rule = terminal.make_watch_rule(
            "You receive [item] from [sender].", "cyan", email=True, cooldown=0
        )
        self.assertTrue(rule.matches("You receive a brass key from Merlin."))
        match = rule.match("You receive a brass key from Merlin.")
        self.assertEqual(rule.captures(match)["named"],
                         {"item": "a brass key", "sender": "Merlin"})
        with mock.patch.object(watch_events, "send_watch_email", side_effect=lambda event: events.append(event)):
            bus = watch_events.WatchEventBus(clock=lambda: 100)
            bus.feed("You receive a brass key from Mer", (rule,), self.profile(), "Alice")
            bus.feed("lin.\n", (rule,), self.profile(), "Alice")
            bus.pending.join()
            bus.close()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["captures"]["named"]["item"], "a brass key")
        self.assertEqual(events[0]["captures"]["named"]["sender"], "Merlin")
        self.assertEqual(events[0]["character"], "Alice")
        self.assertEqual(events[0]["type"], "mud.watch.matched")
        self.assertEqual(events[0]["schema"], 1)

    def test_regex_captures_named_and_numbered_groups(self):
        rule = terminal.make_watch_rule(
            r"^(?P<actor>\w+) deals (\d+) damage", "red", use_regex=True, email=True
        )
        match = rule.match("Merlin deals 42 damage to a goblin")
        self.assertEqual(rule.captures(match)["named"], {"actor": "Merlin"})
        self.assertEqual(rule.captures(match)["groups"], ["Merlin", "42"])
        literal = terminal.make_watch_rule("[actor] deals [amount] damage", "red")
        self.assertEqual(literal.captures(literal.match("Merlin deals 42 damage"))["named"],
                         {"actor": "Merlin", "amount": "42"})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            terminal.make_watch_rule("[actor] gives [actor] a coin", "cyan")

    def test_email_rate_limit_and_rule_persistence(self):
        rule = terminal.make_watch_rule("Alert [name]", "yellow", email=True, cooldown=0)
        serialized = terminal.watch_rules_to_data([rule])
        self.assertEqual(serialized[0]["email"], True)
        restored = terminal.watch_rules_from_data(serialized)[0]
        self.assertTrue(restored.email)
        calls = []
        clock = [100.0]
        with mock.patch.object(watch_events, "send_watch_email", side_effect=lambda e: calls.append(e)):
            bus = watch_events.WatchEventBus(clock=lambda: clock[0])
            bus.feed("Alert one\nAlert two\n", (restored,), self.profile())
            bus.pending.join()
            self.assertEqual(len(calls), 1)
            self.assertTrue(any(r["errors"] == ["email:rate-limited"] for r in bus.receipts))
            clock[0] = 161
            bus.feed("Alert three\n", (restored,), self.profile())
            bus.pending.join()
            self.assertEqual(len(calls), 2)
            bus.close()

    def test_cooldown_drops_repeated_match_without_blocking_receive(self):
        t = [100.0]
        events = []
        bus = watch_events.WatchEventBus(executor=lambda argv: events.append(argv),
                                         clock=lambda: t[0])
        rules = (terminal.make_watch_rule("attack", "red", sound="warning", cooldown=20),)
        bus.feed("attack\nattack\n", rules, self.profile(), "Merlin")
        bus.pending.join()
        self.assertEqual(len(events), 1)
        t[0] += 21
        bus.feed("attack\n", rules, self.profile(), "Merlin")
        bus.pending.join()
        self.assertEqual(len(events), 2)
        bus.close()
        bus.feed("attack\n", rules, self.profile(), "Merlin")
        self.assertEqual(len(events), 2)

    def test_missing_provider_does_not_break_client(self):
        def fail(_argv):
            raise FileNotFoundError("no provider")
        bus = watch_events.WatchEventBus(executor=fail)
        bus.feed("alert\n", (terminal.make_watch_rule("alert", "yellow", sound="notice"),),
                 self.profile())
        bus.pending.join()
        self.assertEqual(bus.receipts[0]["status"], "failed")
        self.assertEqual(bus.receipts[0]["errors"], ["FileNotFoundError"])
        bus.close()

    def test_action_dispatch_never_uses_shell_or_untrusted_message(self):
        with mock.patch.object(watch_events.shutil, "which", return_value="/usr/bin/gway-lcd-sound"), \
             mock.patch.object(watch_events.subprocess, "run") as run:
            watch_events._run_local(watch_events.sound_argv("mcp.notice"))
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["gway-lcd-sound", "sound", "play", "notice", "--motif", "mcp"])
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        self.assertNotIn("shell", run.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
