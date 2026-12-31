"""MUD terminal rendering, dual composer state and watch formatting."""
from __future__ import annotations
import ctypes
import os
import re
import shutil
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .config import *
from .profiles import Profile, HistoryStore
from .terminal_text import *
from .input import InputLayout, layout_input_buffer
from .realm_watches import load_realm_watches
from .watch_events import WatchEventBus, parse_sound, lcd_argv, DEFAULT_COOLDOWN, validate_remote_template
from .notify_bastion import validate_email_action

@dataclass(frozen=True)
class WatchRule:
    pattern: str
    color: str
    sgr: str
    regex: re.Pattern[str]
    sound: str | None = None
    lcd: str | None = None
    cooldown: float = DEFAULT_COOLDOWN
    search: bool = False
    use_regex: bool = False
    email: bool | str = False
    remote: str | None = None

    def match(self, line: str) -> re.Match[str] | None:
        return self.match_plain(strip_ansi(str(line)))

    def match_plain(self, plain: str) -> re.Match[str] | None:
        """Match a logical line whose ANSI sequences were already stripped."""
        return self.regex.search(plain) if self.search else self.regex.match(plain)

    def matches(self, line: str) -> bool:
        return self.match(line) is not None

    def captures(self, matched: re.Match[str]) -> dict[str, Any]:
        return {
            "named": {key: value for key, value in matched.groupdict().items() if value is not None},
            "groups": [value for value in matched.groups()],
        }


def strip_outer_quotes(text: str) -> str:
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def resolve_watch_color(color: str) -> tuple[str, str]:
    normalized = color.strip().lower().replace("_", "-")
    if not normalized:
        raise ValueError("color must not be empty")
    code = WATCH_COLOR_CODES.get(normalized)
    if code is not None:
        return normalized, f"\x1b[{code}m"
    if normalized.startswith("bold-"):
        base = normalized[5:]
        code = WATCH_COLOR_CODES.get(base)
        if code is not None:
            return normalized, f"\x1b[1;{code}m"
    raise ValueError("unknown color; use red, green, yellow, blue, magenta, cyan, white, gray, or bright-*")


def compile_watch_pattern(pattern: str, *, use_regex: bool = False) -> re.Pattern[str]:
    text = strip_outer_quotes(pattern)
    if not text:
        raise ValueError("pattern must not be empty")
    if len(text) > 256:
        raise ValueError("watch pattern must be at most 256 characters")
    if use_regex:
        expression = text
    else:
        # [sigil] captures one field. Wildcards retain the original * syntax.
        # A trailing capture consumes the remainder of a logical line.
        pieces: list[str] = []
        names: set[str] = set()
        previous = 0
        # Wildcard * is retained, while *** denotes a literal three-star
        # marker (common in MUD messages). Backslash-star escapes one literal
        # asterisk in any other context. Escaped brackets remain literal.
        tokens = list(re.finditer(
            r"\\(?:\*|\[|\]|\\)|\*{3}|\[([A-Za-z_][A-Za-z0-9_]{0,31})\]|\*", text
        ))
        for index, token in enumerate(tokens):
            pieces.append(re.escape(text[previous:token.start()]))
            raw = token.group()
            name = token.group(1)
            if raw.startswith("\\"):
                pieces.append(re.escape(raw[1:]))
            elif raw == "***":
                pieces.append(re.escape(raw))
            elif raw == "*":
                pieces.append(".*")
            else:
                if name in names:
                    raise ValueError(f"duplicate watch capture: {name}")
                names.add(name)
                trailing = index == len(tokens) - 1 and token.end() == len(text)
                pieces.append(f"(?P<{name}>.+)" if trailing else f"(?P<{name}>.+?)")
            previous = token.end()
        pieces.append(re.escape(text[previous:]))
        expression = "".join(pieces)
    try:
        return re.compile(expression)
    except re.error as exc:
        raise ValueError(f"invalid watch regex: {exc}") from exc


def make_watch_rule(
    pattern: str, color: str, *, sound: str | None = None,
    lcd: str | None = None, cooldown: float = DEFAULT_COOLDOWN,
    search: bool = False, use_regex: bool = False, email: bool | str = False, remote: str | None = None,
) -> WatchRule:
    clean_pattern = strip_outer_quotes(pattern)
    clean_color, sgr = resolve_watch_color(color)
    if not all(isinstance(flag, bool) for flag in (search, use_regex)):
        raise ValueError("search and regex flags must be booleans")
    validate_email_action(email)
    if sound is not None:
        parse_sound(sound)
    if lcd is not None:
        lcd_argv(lcd)
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or not 0 <= cooldown <= 86400:
        raise ValueError("cooldown must be between 0 and 86400 seconds")
    regex = compile_watch_pattern(clean_pattern, use_regex=use_regex)
    if remote is not None:
        validate_remote_template(remote, regex)
    return WatchRule(
        pattern=clean_pattern,
        color=clean_color,
        sgr=sgr,
        regex=regex,
        search=search,
        use_regex=use_regex,
        email=email,
        remote=remote,
        sound=sound,
        lcd=lcd,
        cooldown=float(cooldown),
    )


def apply_watch_rules(line: str, rules: list[WatchRule]) -> str:
    if not rules:
        return line
    plain = strip_ansi(str(line))
    for rule in reversed(rules):
        try:
            matched = rule.match_plain(plain) is not None
        except Exception:
            continue
        if matched:
            return f"{rule.sgr}{line}{WATCH_RESET}"
    return line


def describe_watch_rules(rules: list[WatchRule]) -> str:
    if not rules:
        return "No watch rules"
    return "Watches: " + ", ".join(
        f"{rule.pattern}={rule.color}"
        + (" --search" if rule.search else "")
        + (" --re" if rule.use_regex else "")
        + (f" --email {rule.email}" if isinstance(rule.email, str) else " --email" if rule.email else "")
        + (f" sound={rule.sound}" if rule.sound else "")
        + (f" lcd={rule.lcd}" if rule.lcd else "")
        + (f" remote={rule.remote!r}" if rule.remote else "")
        + (f" cooldown={rule.cooldown:g}s" if rule.sound or rule.lcd or rule.email or rule.remote else "")
        for rule in rules
    )


def parse_watch_arguments(argument: str) -> tuple[str, str]:
    """Accept /watch PATTERN [--color COLOR], defaulting to yellow."""
    text = argument.strip()
    if not text:
        raise ValueError("usage: //watch pattern [--color COLOR]")
    color = "yellow"
    marker = " --color "
    if marker in text:
        pattern, color = text.rsplit(marker, 1)
        if not color.strip() or not pattern.strip():
            raise ValueError("usage: //watch pattern [--color COLOR]")
    elif text.startswith("--color "):
        raise ValueError("pattern must not be empty")
    else:
        # Compatibility with the previous /watch PATTERN COLOR syntax.
        parts = text.rsplit(None, 1)
        if len(parts) == 2:
            try:
                resolve_watch_color(parts[1])
            except ValueError:
                pattern = text
            else:
                pattern, color = parts
        else:
            pattern = text
    pattern = strip_outer_quotes(pattern)
    if not pattern:
        raise ValueError("pattern must not be empty")
    resolve_watch_color(color)
    return pattern, color


def unique_watch_rules(rules: list[WatchRule]) -> list[WatchRule]:
    """Keep the latest complete registration for each exact pattern.

    Match identity is the parsed pattern, not its color, flags, or actions.
    Keeping the order of the last occurrence preserves highlight precedence.
    """
    by_pattern: dict[str, WatchRule] = {}
    for rule in rules:
        by_pattern.pop(rule.pattern, None)
        by_pattern[rule.pattern] = rule
    return list(by_pattern.values())


def watch_rules_to_data(rules: list[WatchRule]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for rule in unique_watch_rules(rules):
        item: dict[str, Any] = {"pattern": rule.pattern, "color": rule.color}
        if rule.search:
            item["search"] = True
        if rule.use_regex:
            item["re"] = True
        if rule.email:
            item["email"] = rule.email
        if rule.sound is not None:
            item["sound"] = rule.sound
        if rule.lcd is not None:
            item["lcd"] = rule.lcd
        if rule.remote is not None:
            item["remote"] = rule.remote
        if rule.sound or rule.lcd or rule.email or rule.remote or rule.cooldown != DEFAULT_COOLDOWN:
            item["cooldown"] = rule.cooldown
        result.append(item)
    return result


def watch_rules_from_data(data: Any) -> list[WatchRule]:
    if data is None:
        return []
    if not isinstance(data, list):
        raise ValueError("watch_rules must be a list")
    rules: list[WatchRule] = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"watch rule {index} must be an object")
        pattern = item.get("pattern")
        color = item.get("color")
        if not isinstance(pattern, str) or not isinstance(color, str):
            raise ValueError(f"watch rule {index} must include string pattern and color")
        sound = item.get("sound")
        lcd = item.get("lcd")
        cooldown = item.get("cooldown", DEFAULT_COOLDOWN)
        if sound is not None and not isinstance(sound, str):
            raise ValueError(f"watch rule {index}: sound must be a string")
        if lcd is not None and not isinstance(lcd, str):
            raise ValueError(f"watch rule {index}: lcd must be a string")
        search = item.get("search", False)
        use_regex = item.get("re", False)
        email = item.get("email", False)
        rules.append(make_watch_rule(pattern, color, sound=sound, lcd=lcd, cooldown=cooldown,
                                     search=search, use_regex=use_regex, email=email, remote=item.get("remote")))
    return unique_watch_rules(rules)


def truncate_plain(text: str, width: int) -> str:
    plain = strip_ansi(text)
    if width <= 0:
        return ""
    if len(plain) <= width:
        return plain
    return plain[: max(0, width - 1)] + ">"


def truncate_ansi(text: str, width: int) -> str:
    if width <= 0:
        return ""
    out: list[str] = []
    visible = 0
    index = 0
    for match in ANSI_SGR_RE.finditer(text):
        if match.start() > index:
            chunk = text[index : match.start()]
            for char in chunk:
                if visible >= width:
                    return "".join(out)
                out.append(char)
                visible += 1
        out.append(match.group(0))
        index = match.end()
    if index < len(text):
        for char in text[index:]:
            if visible >= width:
                break
            out.append(char)
            visible += 1
    return "".join(out)


class _SgrState:
    """Bounded effective SGR attributes, not an append-only escape history.

    Each recognized attribute has a single semantic slot. Repeated SGR codes
    therefore consume constant memory and carry independent effects (e.g.
    bold + foreground color) across wrapped rows. Unknown numeric codes are
    retained only within the same safety budget.
    """

    def __init__(self) -> None:
        self.attrs: dict[str, tuple[int, ...]] = {}

    def carry(self) -> str:
        if not self.attrs:
            return ""
        # Each rendered row ends with SGR reset, so a canonical replay
        # needs only active attributes. This also preserves legacy red-only
        # wrapping output, which the built-in CLI self-test asserts exactly.
        return "".join(
            "\x1b[" + ";".join(map(str, codes)) + "m"
            for codes in self.attrs.values()
        )

    def _put(self, key: str, codes: tuple[int, ...]) -> None:
        previous = self.attrs.get(key)
        self.attrs[key] = codes
        if len(self.carry()) > MAX_ACTIVE_SGR_CHARS:
            # Do not drop unrelated active attributes on an oversized or
            # unknown extension. We cannot preserve unsupported vendor
            # semantics without an unlimited memory budget.
            if previous is None:
                self.attrs.pop(key, None)
            else:
                self.attrs[key] = previous

    def apply(self, sequence: str) -> None:
        params = sequence[2:-1]
        try:
            codes = [int(value or "0") for value in params.split(";")] if params else [0]
        except ValueError:
            return
        index = 0
        while index < len(codes):
            code = codes[index]
            index += 1
            if code == 0:
                self.attrs.clear()
            elif code in (1, 2):
                self._put("bold" if code == 1 else "faint", (code,))
            elif code == 22:
                self.attrs.pop("bold", None)
                self.attrs.pop("faint", None)
            elif code in (3, 20):
                self._put("italic", (code,))
            elif code == 23:
                self.attrs.pop("italic", None)
            elif code in (4, 21):
                self._put("underline", (code,))
            elif code == 24:
                self.attrs.pop("underline", None)
            elif code in (5, 6):
                self._put("blink", (code,))
            elif code == 25:
                self.attrs.pop("blink", None)
            elif code in (7, 8, 9, 53, 26):
                self._put(f"flag:{code}", (code,))
            elif code in (27, 28, 29, 55, 50):
                self.attrs.pop(f"flag:{ {27: 7, 28: 8, 29: 9, 55: 53, 50: 26}[code]}", None)
            elif 10 <= code <= 19:
                if code == 10:
                    self.attrs.pop("font", None)
                else:
                    self._put("font", (code,))
            elif code in (51, 52):
                self._put("frame", (code,))
            elif code == 54:
                self.attrs.pop("frame", None)
            elif 60 <= code <= 64:
                self._put("ideogram", (code,))
            elif code == 65:
                self.attrs.pop("ideogram", None)
            elif code in (73, 74):
                self._put("script", (code,))
            elif code == 75:
                self.attrs.pop("script", None)
            elif 30 <= code <= 37 or 90 <= code <= 97:
                self._put("foreground", (code,))
            elif 40 <= code <= 47 or 100 <= code <= 107:
                self._put("background", (code,))
            elif code in (39, 49, 59):
                self.attrs.pop({39: "foreground", 49: "background", 59: "underline_color"}[code], None)
            elif code in (38, 48, 58):
                key = {38: "foreground", 48: "background", 58: "underline_color"}[code]
                # SGR 5;n (indexed) and 2;r;g;b (true color) are atomic.
                if index < len(codes) and codes[index] == 5 and index + 1 < len(codes):
                    self._put(key, tuple([code] + codes[index:index + 2]))
                    index += 2
                elif index < len(codes) and codes[index] == 2 and index + 3 < len(codes):
                    self._put(key, tuple([code] + codes[index:index + 4]))
                    index += 4
                else:
                    self._put(f"unknown:{code}", (code,))
            else:
                self._put(f"unknown:{code}", (code,))


def update_sgr_state(active: str, sequence: str) -> str:
    """Compatibility helper for one semantic SGR transition."""
    state = _SgrState()
    for previous in ANSI_SGR_RE.finditer(active):
        state.apply(previous.group(0))
    state.apply(sequence)
    return state.carry()


def wrap_ansi(text: str, width: int) -> list[str]:
    """Wrap ANSI text in linear time, retaining only effective SGR attributes."""
    if width <= 0:
        return [""]
    rows: list[str] = []
    parts: list[str] = []
    state = _SgrState()
    visible = 0

    def add_text(chunk: str) -> None:
        nonlocal parts, visible
        position = 0
        while position < len(chunk):
            if visible == width:
                rows.append("".join(parts))
                carry = state.carry()
                parts = [carry] if carry else []
                visible = 0
            amount = min(width - visible, len(chunk) - position)
            parts.append(chunk[position:position + amount])
            visible += amount
            position += amount

    position = 0
    for match in ANSI_SGR_RE.finditer(text):
        add_text(text[position:match.start()])
        parts.append(match.group(0))
        state.apply(match.group(0))
        position = match.end()
    add_text(text[position:])
    rows.append("".join(parts))
    return rows


def _clip_ansi_line(text: str, limit: int) -> str:
    """Keep the newest physical-line tail with a compact effective SGR carry.

    Reserve a fixed budget for the style prefix; never start a retained tail
    in the middle of a complete CSI control sequence. Do not discard color
    merely because a physical line exceeded its retention limit.
    """
    if len(text) <= limit:
        return text
    if limit <= MAX_ACTIVE_SGR_CHARS:
        # There is insufficient space for a full style carry; retain only
        # printable payload rather than leaving a partial escape sequence.
        return strip_ansi(text)[-limit:]
    if "\x1b" not in text:
        return text[-limit:]
    start = max(0, len(text) - limit + MAX_ACTIVE_SGR_CHARS)
    style = _SgrState()
    for match in ANSI_SGR_RE.finditer(text):
        if match.start() >= start:
            break
        style.apply(match.group(0))
        if match.end() > start:
            start = match.end()
    for match in ANSI_CSI_RE.finditer(text):
        if match.start() < start < match.end():
            start = match.end()
            break
    return style.carry() + text[start:]


class MudUi:
    def __init__(self, profile: Profile, no_alt_screen: bool = False) -> None:
        self.profile = profile
        self.no_alt_screen = no_alt_screen
        self.lines: list[str] = [""]
        self.input_buffer = ""
        self.cursor = 0
        self.history = HistoryStore().list_for(profile)
        self.history_index: int | None = None
        # The active composer uses the existing fields; the inactive composer
        # has independent draft, cursor, and history navigation state.
        self.active_input = 0
        self.other_input_buffer = ""
        self.other_cursor = 0
        self.other_history_index: int | None = None
        self.history_draft = ""
        self.other_history_draft = ""
        self.scroll_offset = 0
        self.status_message = ""
        self.modal_message = ""
        self.secret_entry = False
        self.connected = True
        self.watch_rules: list[WatchRule] = []
        self.watches_enabled = True
        try:
            saved_rules, saved_enabled = load_realm_watches(profile)
            self.watch_rules = watch_rules_from_data(saved_rules)
            self.watches_enabled = saved_enabled is True
        except (OSError, ValueError, TypeError):
            # Malformed preferences must not prevent connecting to a realm.
            self.watch_rules = []
        self.profile_config_path: Path | None = None
        self.lock = threading.RLock()
        self.started = False
        self.watch_bus = WatchEventBus()
        self.character: str | None = None
        self.original_stdout_mode: int | None = None
        self._display_cache_width: int | None = None
        self._display_cache_rows: list[str] = []
        # Cached wrapped groups are keyed by immutable logical text and scoped
        # to the current width and watch rules. Only the retained display tail
        # (plus its boundary line) is cached, not an unbounded message history.
        self._display_groups: dict[str, tuple[list[str], list[int], int]] = {}
        self._display_group_width: int | None = None
        self._render_defer_depth = 0
        self._render_pending = False
        self._render_pending_clear = False

    def _invalidate_display_cache(self, *, keep_groups: bool = False) -> None:
        self._display_cache_width = None
        self._display_cache_rows = []
        if not keep_groups:
            self._display_groups.clear()
            self._display_group_width = None

    @contextmanager
    def defer_render(self):
        """Coalesce local UI mutations; do not hold the lock during disk I/O."""
        with self.lock:
            self._render_defer_depth += 1
        try:
            yield
        finally:
            with self.lock:
                self._render_defer_depth -= 1
                if not self._render_defer_depth and self._render_pending:
                    clear = self._render_pending_clear
                    self._render_pending = self._render_pending_clear = False
                    self.render(full_clear=clear)

    def start(self) -> None:
        with self.lock:
            self._enable_vt()
            if not self.no_alt_screen:
                sys.stdout.write("\x1b[?1049h")
            self.started = True
            self.render(full_clear=True)

    def close(self) -> None:
        with self.lock:
            if self.started:
                sys.stdout.write("\x1b[?25h\x1b[0m")
                if not self.no_alt_screen:
                    sys.stdout.write("\x1b[?1049l")
                sys.stdout.flush()
            self.started = False
            self.watch_bus.close()
            if self.original_stdout_mode is not None and os.name == "nt":
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.GetStdHandle(-11)
                kernel32.SetConsoleMode(handle, self.original_stdout_mode)
                self.original_stdout_mode = None

    def _enable_vt(self) -> None:
        if os.name != "nt":
            return
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            self.original_stdout_mode = mode.value
            kernel32.SetConsoleMode(handle, mode.value | 0x0004 | 0x0008)

    def set_connected(self, value: bool) -> None:
        with self.lock:
            self.connected = value
            if not value:
                self.watch_bus.reset_partial()
            self.render()

    def set_secret_entry(self, value: bool) -> None:
        with self.lock:
            if value and self.active_input != 0:
                # Keep password entry in the primary buffer, preserving both drafts.
                self.input_buffer, self.other_input_buffer = self.other_input_buffer, self.input_buffer
                self.cursor, self.other_cursor = self.other_cursor, self.cursor
                self.history_index, self.other_history_index = self.other_history_index, self.history_index
                self.history_draft, self.other_history_draft = self.other_history_draft, self.history_draft
                self.active_input = 0
            self.secret_entry = value
            self.render()

    def set_status(self, message: str) -> None:
        with self.lock:
            self.status_message = message
            self.render()

    def set_modal(self, message: str) -> None:
        with self.lock:
            self.modal_message = message
            self.render()

    def clear_modal(self) -> None:
        with self.lock:
            self.modal_message = ""
            self.render()

    def add_watch(
        self, pattern: str, color: str, *, sound: str | None = None,
        lcd: str | None = None, cooldown: float = DEFAULT_COOLDOWN,
        search: bool = False, use_regex: bool = False, email: bool | str = False, remote: str | None = None,
    ) -> WatchRule:
        rule = make_watch_rule(pattern, color, sound=sound, lcd=lcd, cooldown=cooldown,
                               search=search, use_regex=use_regex, email=email, remote=remote)
        with self.lock:
            self.watch_rules = unique_watch_rules([*self.watch_rules, rule])
            self._invalidate_display_cache()
            self.render()
        return rule

    def remove_watch(self, pattern: str) -> int:
        clean_pattern = strip_outer_quotes(pattern)
        with self.lock:
            original_count = len(self.watch_rules)
            self.watch_rules = [rule for rule in self.watch_rules if rule.pattern != clean_pattern]
            removed = original_count - len(self.watch_rules)
            if removed:
                self._invalidate_display_cache()
                self.render()
            return removed

    def clear_watches(self) -> int:
        with self.lock:
            removed = len(self.watch_rules)
            self.watch_rules = []
            if removed:
                self._invalidate_display_cache()
                self.render()
            return removed

    def replace_watches(self, rules: list[WatchRule]) -> None:
        with self.lock:
            self.watch_rules = unique_watch_rules(rules)
            self._invalidate_display_cache()
            self.render()

    def set_watches_enabled(self, enabled: bool) -> None:
        with self.lock:
            if self.watches_enabled == enabled:
                return
            self.watches_enabled = enabled
            self._invalidate_display_cache()
            self.render()

    def describe_watches(self) -> str:
        with self.lock:
            return ("Enabled: " if self.watches_enabled else "Disabled: ") + describe_watch_rules(self.watch_rules)

    def append_output(self, text: str, *, watch_events: bool = True) -> None:
        # Cap one received batch as well as retained lines. A long physical
        # line must not bypass max_scrollback (which counts lines only).
        text = _clip_ansi_line(text, MAX_SCROLLBACK_TOTAL_CHARS)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        with self.lock:
            # Event detection happens on received logical lines, never on
            # rendered rows or local confirmation messages.
            if watch_events and self.watches_enabled and self.watch_rules:
                self.watch_bus.feed(
                    text, tuple(self.watch_rules), self.profile, self.character,
                )
            parts = text.split("\n")
            for index, part in enumerate(parts):
                if index > 0:
                    self.lines.append("")
                combined = self.lines[-1] + part
                # A clipped line must not start in the middle of an ANSI escape.
                self.lines[-1] = _clip_ansi_line(combined, MAX_SCROLLBACK_LINE_CHARS)
            if len(self.lines) > self.profile.max_scrollback:
                self.lines = self.lines[-self.profile.max_scrollback:]
            retained = []
            budget = MAX_SCROLLBACK_TOTAL_CHARS
            for line in reversed(self.lines):
                if budget <= 0:
                    break
                value = _clip_ansi_line(line, budget)
                retained.append(value)
                budget -= len(value)
            self.lines = list(reversed(retained)) or [""]
            self._invalidate_display_cache(keep_groups=True)
            self.render()

    def _body_height(self) -> int:
        width, height = shutil.get_terminal_size((100, 30))
        input_rows, _, _ = self._input_window(width, height)
        return max(1, height - 1 - len(input_rows))

    def _display_lines(self, width: int) -> list[str]:
        if self._display_cache_width == width:
            return self._display_cache_rows
        old_groups = self._display_groups if self._display_group_width == width else {}
        groups: dict[str, tuple[list[str], list[int], int]] = {}
        tail: list[list[str]] = []
        remaining_rows = MAX_DISPLAY_CACHE_ROWS
        remaining_bytes = MAX_DISPLAY_CACHE_BYTES
        rules = list(self.watch_rules) if self.watches_enabled else []
        # Work backwards: the old forward eviction algorithm retained exactly
        # the newest contiguous suffix fitting both limits. Stop at its first
        # excluded row instead of wrapping lines that cannot be displayed.
        for line in reversed(self.lines):
            if remaining_rows <= 0:
                break
            raw_line = str(line)
            group = groups.get(raw_line) or old_groups.get(raw_line)
            if group is None:
                bounded = _clip_ansi_line(raw_line, MAX_SCROLLBACK_LINE_CHARS)
                try:
                    rendered = wrap_ansi(apply_watch_rules(bounded, rules), width)
                except Exception:
                    rendered = wrap_ansi(strip_ansi(bounded), width)
                sizes = [len(row.encode("utf-8", "replace")) for row in rendered]
                group = (rendered, sizes, sum(sizes))
            rendered, sizes, total = group
            if len(rendered) <= remaining_rows and total <= remaining_bytes:
                groups[raw_line] = group
                tail.append(rendered)
                remaining_rows -= len(rendered)
                remaining_bytes -= total
                continue
            # A partially retained logical line must be clipped by rendered
            # rows, not by text characters or escape-sequence boundaries.
            offset = len(rendered)
            while offset > 0 and remaining_rows and sizes[offset - 1] <= remaining_bytes:
                offset -= 1
                remaining_rows -= 1
                remaining_bytes -= sizes[offset]
            if offset < len(rendered):
                groups[raw_line] = group
                tail.append(rendered[offset:])
            break
        self._display_groups = groups
        self._display_group_width = width
        self._display_cache_width = width
        self._display_cache_rows = [row for group in reversed(tail) for row in group] or [""]
        return self._display_cache_rows

    @staticmethod
    def _visible_input_rows(layout: InputLayout, limit: int) -> tuple[list[str], int]:
        if len(layout.rows) <= limit:
            return layout.rows, layout.cursor_row
        start = min(max(0, layout.cursor_row - limit + 1), len(layout.rows) - limit)
        return layout.rows[start : start + limit], layout.cursor_row - start

    def _input_window(self, width: int, height: int) -> tuple[list[str], int, int]:
        # Both input fields use the same bare prompt; focus is shown by the
        # terminal cursor, without labels or a separator row.
        # Prevent a small terminal from consuming all output space.
        max_rows = max(2, min(8, height - 2))
        active_limit = max(1, max_rows // 2)
        other_limit = max(1, max_rows - active_limit)
        active = layout_input_buffer(
            self.input_buffer, self.cursor, width, "> ", self.secret_entry,
        )
        inactive = layout_input_buffer(
            self.other_input_buffer, self.other_cursor, width, "> ",
            self.secret_entry,
        )
        active_rows, active_cursor_row = self._visible_input_rows(active, active_limit)
        other_rows, other_cursor_row = self._visible_input_rows(inactive, other_limit)
        if self.active_input == 0:
            return active_rows + other_rows, active_cursor_row, active.cursor_col
        return other_rows + active_rows, len(other_rows) + active_cursor_row, active.cursor_col

    def switch_input(self) -> None:
        with self.lock:
            # Keep passwords in the primary composer; don't expose a draft
            # while a secret prompt is being answered.
            if self.secret_entry:
                self.set_status("Switching inputs is disabled during secret entry")
                return
            self.input_buffer, self.other_input_buffer = self.other_input_buffer, self.input_buffer
            self.cursor, self.other_cursor = self.other_cursor, self.cursor
            self.history_index, self.other_history_index = self.other_history_index, self.history_index
            self.history_draft, self.other_history_draft = self.other_history_draft, self.history_draft
            self.active_input = 1 - self.active_input
            self.render()

    def delete_to_end(self) -> None:
        with self.lock:
            self.input_buffer = self.input_buffer[:self.cursor]
            self.history_index = None
            self.render()

    def move_word(self, direction: int) -> None:
        with self.lock:
            text = self.input_buffer
            pos = self.cursor
            if direction < 0:
                while pos > 0 and text[pos - 1].isspace():
                    pos -= 1
                while pos > 0 and not text[pos - 1].isspace():
                    pos -= 1
            else:
                while pos < len(text) and not text[pos].isspace():
                    pos += 1
                while pos < len(text) and text[pos].isspace():
                    pos += 1
            self.cursor = pos
            self.render()

    def scroll(self, amount: int) -> None:
        with self.lock:
            width = shutil.get_terminal_size((100, 30)).columns
            max_offset = max(0, len(self._display_lines(width)) - self._body_height())
            new_offset = min(max_offset, max(0, self.scroll_offset + amount))
            if new_offset != self.scroll_offset:
                self.scroll_offset = new_offset
                self.render()

    def bottom(self) -> None:
        with self.lock:
            if self.scroll_offset == 0:
                return
            self.scroll_offset = 0
            self.render()

    def insert_text(self, text: str) -> None:
        with self.lock:
            self.input_buffer = self.input_buffer[: self.cursor] + text + self.input_buffer[self.cursor :]
            self.cursor += len(text)
            self.history_index = None
            self.render()

    def replace_input(self, text: str) -> None:
        with self.lock:
            self.input_buffer = text
            self.cursor = len(text)
            self.render()

    def clear_input(self) -> None:
        with self.lock:
            self.history_index = None
            self.history_draft = ""
        self.replace_input("")

    def backspace(self) -> None:
        with self.lock:
            if self.cursor > 0:
                self.input_buffer = self.input_buffer[: self.cursor - 1] + self.input_buffer[self.cursor :]
                self.cursor -= 1
            self.render()

    def delete(self) -> None:
        with self.lock:
            if self.cursor < len(self.input_buffer):
                self.input_buffer = self.input_buffer[: self.cursor] + self.input_buffer[self.cursor + 1 :]
            self.render()

    def delete_word(self) -> None:
        with self.lock:
            left = self.input_buffer[: self.cursor].rstrip()
            cut = len(left)
            while cut > 0 and not left[cut - 1].isspace():
                cut -= 1
            self.input_buffer = self.input_buffer[:cut] + self.input_buffer[self.cursor :]
            self.cursor = cut
            self.render()

    def move_cursor(self, amount: int) -> None:
        with self.lock:
            self.cursor = max(0, min(len(self.input_buffer), self.cursor + amount))
            self.render()

    def history_prev(self) -> None:
        with self.lock:
            if not self.history:
                self.set_status("No command history for this profile")
                return
            if self.history_index is None:
                self.history_draft = self.input_buffer
                self.history_index = len(self.history) - 1
            else:
                self.history_index = max(0, self.history_index - 1)
            self.replace_input(self.history[self.history_index])

    def history_next(self) -> None:
        with self.lock:
            if not self.history:
                return
            if self.history_index is None:
                return
            if self.history_index >= len(self.history) - 1:
                self.history_index = None
                self.replace_input(self.history_draft)
            else:
                self.history_index += 1
                self.replace_input(self.history[self.history_index])

    def remember(self, command: str) -> None:
        if self.secret_entry:
            return
        HistoryStore().add(self.profile, command)
        self.history = HistoryStore().list_for(self.profile)

    def render(self, full_clear: bool = False) -> None:
        if not self.started:
            return
        if self._render_defer_depth:
            self._render_pending = True
            self._render_pending_clear |= full_clear
            return
        width, height = shutil.get_terminal_size((100, 30))
        input_rows, input_cursor_row, input_cursor_col = self._input_window(width, height)
        body_height = max(1, height - 1 - len(input_rows))
        display_lines = self._display_lines(width)
        max_offset = max(0, len(display_lines) - body_height)
        self.scroll_offset = min(self.scroll_offset, max_offset)
        end = len(display_lines) - self.scroll_offset
        start = max(0, end - body_height)
        visible = display_lines[start:end]

        connection = "connected" if self.connected else "disconnected"
        log_state = "on" if self.profile.transcript != "off" else "off"
        status = (
            f" {self.profile.label()} {self.profile.host}:{self.profile.port} "
            f"PLAINTEXT TELNET {connection} "
            f"log:{log_state}"
        )
        if self.scroll_offset:
            status += f" scrollback:{self.scroll_offset}"
        if self.status_message:
            status = f" {self.status_message} |" + status
        status += " TAB switch CTRL+LEFT/RIGHT words CTRL+K trim CTRL+UP/DOWN history CTRL+N newline CTRL+] quit"
        if self.modal_message:
            status = f" {self.modal_message}"

        # Unix KeyReader puts stdin in raw mode, which disables ONLCR.
        # Bare LF no longer resets the output column, so line-by-line
        # rendering must use absolute row/column positioning on *both*
        # Windows and Unix. Addressing rows also avoids accumulating
        # terminal auto-wrap state after full-width status/body rows.
        output = ["\x1b[?25l"]
        if full_clear:
            output.append("\x1b[2J")

        def draw_row(row_number: int, text: str) -> None:
            output.append(f"\x1b[{row_number};1H\x1b[2K" + text)

        draw_row(1, "\x1b[7m" + truncate_plain(status, width).ljust(width) + "\x1b[0m")
        for index, line in enumerate(visible):
            draw_row(index + 2, truncate_ansi(line, width) + "\x1b[0m")
        for index in range(len(visible), body_height):
            draw_row(index + 2, "")

        for index, row in enumerate(input_rows):
            draw_row(body_height + index + 2, truncate_plain(row, width))
        cursor_line = 2 + body_height + input_cursor_row
        output.append(
            f"\x1b[{max(1, min(height, cursor_line))};{max(1, min(width, input_cursor_col))}H"
        )
        output.append("\x1b[?25h")
        sys.stdout.write("".join(output))
        sys.stdout.flush()


