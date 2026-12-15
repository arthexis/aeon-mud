"""Opt-in watch mail through the existing GWay Mail v1 Bastion relay."""
from __future__ import annotations

import json
import os
import re
import ssl
import time
from urllib.parse import urlsplit
from urllib.request import (
    HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)

from .notify_email import _valid_address

PREFIX = "bastion:"
TIMEOUT = 8.0
ENV_PREFIX = "AEON_BASTION_MAIL_"


class BastionMailUnavailable(RuntimeError):
    pass


class BastionMailUncertain(RuntimeError):
    pass


def validate_email_action(value: bool | str) -> None:
    if isinstance(value, bool):
        return
    if not isinstance(value, str) or not value.startswith(PREFIX):
        raise ValueError("email must be a boolean or bastion:ADDRESS")
    recipient = value[len(PREFIX):]
    # A single literal mailbox; no display names, templates or header syntax.
    if not _valid_address(recipient) or not re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_\x60|~-]+@[A-Za-z0-9.-]+", recipient
    ) or recipient.startswith("-"):
        raise ValueError("invalid Bastion email recipient")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _opener():
    origin, ca, cert, key = (
        os.environ.get(ENV_PREFIX + field, "")
        for field in ("ORIGIN", "CA", "CERT", "KEY")
    )
    try:
        url = urlsplit(origin)
        port = url.port
        if (url.scheme != "https" or not url.hostname or url.username
                or url.password or url.path or url.query or url.fragment
                or not all((ca, cert, key))
                or any(ord(c) <= 32 for c in origin)
                or "@" in url.netloc or (port is not None and port < 1)):
            raise ValueError("invalid origin")
        context = ssl.create_default_context(cafile=ca)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
    except (OSError, ValueError) as exc:
        raise BastionMailUnavailable("Bastion mail configuration unavailable") from None
    return origin, build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoRedirect())


def send_bastion_email(event: dict, action: str) -> None:
    """Submit once; only an exact accepted receipt counts as successful."""
    validate_email_action(action)
    if not isinstance(action, str):
        raise ValueError("Bastion recipient required")
    rid = event.get("event_id")
    if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid):
        raise ValueError("invalid watch event identity")
    body = {
        "schema": 1, "event_id": rid,
        "timestamp": str(event.get("timestamp", ""))[:64],
        "realm": str(event.get("realm", ""))[:128],
        "character": str(event.get("character") or "")[:64],
        "pattern": str(event.get("pattern", ""))[:256],
        "message": str(event.get("message", ""))[:1024],
        "captures": event.get("captures", {"named": {}, "groups": []}),
    }
    payload = {
        "schema": 1, "request_id": rid, "purpose": "notification",
        "recipient": action[len(PREFIX):],
        "subject": "aeon-mud watch notification",
        "body": json.dumps(body, ensure_ascii=False, indent=2),
        "expires_at": int(time.time()) + 300,
    }
    if len(payload["body"].encode("utf-8")) > 65536:
        raise ValueError("watch email body exceeds relay limit")
    origin, opener = _opener()
    req = Request(origin + "/v1/mail", data=json.dumps(payload).encode("utf-8"),
                  headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(req, timeout=TIMEOUT) as response:
            raw = response.read(4097)
        if len(raw) > 4096 or json.loads(raw) != {"request_id": rid, "state": "accepted"}:
            raise BastionMailUncertain("Bastion mail not confirmed")
    except (OSError, ValueError) as exc:
        # Never repeat an attempted request or expose server response details.
        raise BastionMailUncertain("Bastion mail not confirmed") from None
