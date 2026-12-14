"""Bounded, asynchronous, local watch-event delivery.

MUD output is untrusted: only completed lines become events; commands are
fixed argv arrays and no server-supplied text is executed. This is the local
Stage A/B bus, not a remotely writable webhook or external workflow engine.
"""
from __future__ import annotations

import queue
import re
import shutil
import smtplib
import subprocess
import threading
import time
import uuid
import unicodedata
from collections import deque
from datetime import datetime, timezone
from typing import Any

from .terminal_text import strip_ansi
from .realm_watches import realm_key
from .notify_email import send_watch_email
from .notify_bastion import send_bastion_email

_SOUND_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
MAX_EVENT_LINE = 1024
MAX_PENDING_EVENTS = 128
MAX_EVENT_RECEIPTS = 128
DEFAULT_COOLDOWN = 5.0
DEFAULT_SOUND_MOTIF = "aeon-mud"


def parse_sound(value: str) -> tuple[str | None, str]:
    """Parse SOUND or MOTIF.SOUND, without requiring a motif."""
    if not isinstance(value, str):
        raise ValueError("sound must be a string")
    parts = value.split(".")
    if len(parts) not in (1, 2) or any(not _SOUND_COMPONENT.fullmatch(part) for part in parts):
        raise ValueError("sound must be SOUND or MOTIF.SOUND (letters, digits, _ or -)")
    return (None, parts[0]) if len(parts) == 1 else (parts[0], parts[1])


def sound_argv(value: str) -> list[str]:
    motif, name = parse_sound(value)
    return ["gway-lcd-sound", "sound", "play", name, "--motif", motif or DEFAULT_SOUND_MOTIF]


def lcd_argv(label: str) -> list[str]:
    if not isinstance(label, str) or not label or len(label) > 160 or any(ord(c) < 32 for c in label):
        raise ValueError("LCD label must be 1-160 printable characters")
    return ["gway-lcd-sound", "lcd", "show", "MUD WATCH", label[:16], "--seconds", "15"]


_REMOTE_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*|\d+)\}|\[([A-Za-z_][A-Za-z0-9_]*|\d+)\]")


def validate_remote_template(value: str, regex: re.Pattern[str] | None = None) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 1024 or any(
        unicodedata.category(c).startswith("C") for c in value
    ):
        raise ValueError("remote message must be 1-1024 printable characters")
    if regex is not None:
        for found in _REMOTE_PLACEHOLDER.finditer(value):
            key = found[1] or found[2]
            if key not in regex.groupindex and not (key.isascii() and key.isdecimal() and int(key) <= regex.groups):
                raise ValueError(f"unknown remote capture: {key}")


def remote_argv(event: dict[str, Any]) -> list[str]:
    captures = event["captures"]
    groups = {"0": event["matched_text"], **{str(i): v for i, v in enumerate(captures["groups"], 1)}}
    groups.update(captures["named"])

    def substitute(found: re.Match[str]) -> str:
        key = found[1] or found[2]
        if key not in groups or groups[key] is None:
            raise ValueError(f"missing remote capture: {key}")
        return str(groups[key])

    # Single pass: server-provided text is never interpreted as a template or option.
    message = _REMOTE_PLACEHOLDER.sub(substitute, event["remote"])
    message = "".join(" " if unicodedata.category(c).startswith("C") else c for c in message).strip()[:1024]
    if not message:
        raise ValueError("empty remote message")
    return ["gway-remote", "notify", "MUD watch", "--message=" + message,
            "--id=" + event["event_id"], "--time=" + event["timestamp"]]


def _run_local(argv: list[str]) -> None:
    # These portable rules may run on a machine without the GWay provider.
    # Absence is a supported no-op; no shell or privileged fallback is used.
    if shutil.which(argv[0]) is None:
        if argv[0] == "gway-remote":
            raise FileNotFoundError("gway-remote unavailable")
        return
    subprocess.run(argv, check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   timeout=10)


class WatchEventBus:
    """One bounded producer/consumer per MUD session.

    Never execute a provider call while the TUI renderer or network receiver
    holds a lock. Failed or unavailable local providers are isolated; no retry
    can cause a burst of sound after a disconnected session.
    """

    def __init__(self, executor=None, clock=None) -> None:
        self.executor = executor or _run_local
        self.clock = clock or time.monotonic
        self.pending: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=MAX_PENDING_EVENTS)
        self.receipts: deque[dict[str, Any]] = deque(maxlen=MAX_EVENT_RECEIPTS)
        self.lock = threading.Lock()
        self.last_match: dict[tuple[str, str], float] = {}
        self.partial = ""
        self.worker: threading.Thread | None = None
        self.closed = False
        self.dropped = 0
        self.last_email = float("-inf")
        self.email_count = 0
        self.email_window = self.clock()

    def feed(self, chunk: str, rules: tuple, profile, character: str | None = None) -> None:
        """Consume *server* text, matching only complete logical lines."""
        if not chunk:
            return
        with self.lock:
            if self.closed:
                return
            # A network packet can end anywhere within a line. Bound the
            # retained tail and match once, only on \n or bare \r.
            normalized = (self.partial + chunk).replace("\r\n", "\n").replace("\r", "\n")
            lines = normalized.split("\n")
            self.partial = lines.pop()[-MAX_EVENT_LINE:]
            for line in lines:
                clean = strip_ansi(line)[:MAX_EVENT_LINE]
                if not clean:
                    continue
                for rule in rules:
                    try:
                        matched = rule.match_plain(clean)
                    except (ValueError, re.error):
                        continue
                    if matched is None:
                        continue
                    scope = (realm_key(profile), rule.pattern)
                    now = self.clock()
                    last = self.last_match.get(scope)
                    cooldown = getattr(rule, "cooldown", DEFAULT_COOLDOWN)
                    if last is not None and now - last < cooldown:
                        continue
                    self.last_match[scope] = now
                    event = {
                        "schema": 1,
                        "event_id": uuid.uuid4().hex,
                        "type": "mud.watch.matched",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "realm": realm_key(profile),
                        "character": character,
                        "pattern": rule.pattern,
                        "message": clean,
                        "captures": rule.captures(matched),
                        "matched_text": matched.group(0),
                        "remote": getattr(rule, "remote", None),
                        "email": getattr(rule, "email", False),
                        "sound": getattr(rule, "sound", None),
                        "lcd": getattr(rule, "lcd", None),
                    }
                    try:
                        self.pending.put_nowait(event)
                    except queue.Full:
                        self.dropped += 1
                    else:
                        if self.worker is None:
                            self.worker = threading.Thread(target=self._drain, daemon=True, name="aeon-watch-events")
                            self.worker.start()

    def _drain(self) -> None:
        while True:
            try:
                event = self.pending.get(timeout=0.2)
            except queue.Empty:
                with self.lock:
                    if self.closed or self.pending.empty():
                        self.worker = None
                        return
                continue
            try:
                actions: list[list[str]] = []
                if event["sound"]:
                    actions.append(sound_argv(event["sound"]))
                if event["lcd"]:
                    actions.append(lcd_argv(event["lcd"]))
                errors: list[str] = []
                if event.get("remote"):
                    try:
                        actions.append(remote_argv(event))
                    except ValueError as exc:
                        errors.append("remote:" + type(exc).__name__)
                # Email is independently rate-limited across rules: no more
                # than one per 60s and ten per hour per session.
                if event.get("email"):
                    with self.lock:
                        now = self.clock()
                        if now - self.email_window >= 3600:
                            self.email_window, self.email_count = now, 0
                        allowed = now - self.last_email >= 60 and self.email_count < 10
                        if allowed:
                            self.last_email = now
                            self.email_count += 1
                    if allowed:
                        try:
                            if isinstance(event['email'], str):
                                send_bastion_email(event, event['email'])
                            else:
                                send_watch_email(event)
                        except (OSError, RuntimeError, ValueError, TimeoutError, smtplib.SMTPException) as exc:
                            errors.append("email:" + type(exc).__name__)
                    else:
                        errors.append("email:rate-limited")
                for argv in actions:
                    try:
                        self.executor(argv)
                    except (OSError, subprocess.SubprocessError, ValueError) as exc:
                        errors.append(type(exc).__name__)
                with self.lock:
                    self.receipts.append({
                        "event_id": event["event_id"],
                        "type": event["type"],
                        "realm": event["realm"],
                        "pattern": event["pattern"],
                        "status": "failed" if errors else "delivered",
                        "errors": errors,
                    })
            finally:
                self.pending.task_done()

    def reset_partial(self) -> None:
        with self.lock:
            self.partial = ""

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.partial = ""
            self.last_match.clear()
        # Never block terminal restoration on external LCD/sound playback.
