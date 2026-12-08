"""Manage a private, per-user Evennia lab and its Aeon MUD login."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import getpass
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time

from .config import config_dir
from .profiles import Profile, ProfileStore
from .security import SecretStore, character_secret_key

EVENNIA = "6.1.0"
HOST = "127.0.0.1"
READY = ".aeon-evennia.json"
ATTACH = "\nfrom .aeon_local_settings import *  # aeon-evennia managed overrides\n"
ACCOUNT = r"[A-Za-z][A-Za-z0-9_-]{0,31}"
PROFILE = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"

# Only this fixed program appears in argv. Password and username are delivered
# over a private stdin pipe, not an environment variable or process argument.
SET_ADMIN = """
import json
import os
import sys
import django
import evennia

os.environ["DJANGO_SETTINGS_MODULE"] = "server.conf.settings"
django.setup()
evennia._init()
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction

name, password = json.load(sys.stdin)
accounts = get_user_model()
try:
    with transaction.atomic():
        existing = accounts.objects.filter(username__iexact=name).first()
        validate_password(password, existing or accounts(username=name))
        if existing is None:
            if accounts.objects.exists():
                raise ValueError("not a freshly initialized database")
            existing = accounts.objects.create_superuser(name, "", password)
        elif existing.username == name and existing.is_superuser and existing.is_staff:
            existing.set_password(password)
            existing.save(update_fields=["password"])
        else:
            raise ValueError("refusing to promote or overwrite another account")
        if existing.pk != 1:
            raise ValueError("only the local initial administrator may be managed")
except (ValidationError, ValueError):
    raise SystemExit(3)
print("AEON_EVENNIA_ADMIN_OK")
""".strip()


@dataclass(frozen=True)
class Configuration:
    name: str = "Aeon Evennia Lab"
    port: int = 4400
    amp_port: int = 4401
    profile: str = "evennia-local"

    def validate(self):
        if type(self.name) is not str or not 1 <= len(self.name) <= 80 or not self.name.isprintable():
            raise ValueError("game name must be 1–80 printable characters")
        if any(type(x) is not int or not 1024 <= x <= 65535 for x in (self.port, self.amp_port)):
            raise ValueError("ports must be between 1024 and 65535")
        if self.port == self.amp_port:
            raise ValueError("Telnet and portal control ports must differ")
        if type(self.profile) is not str or not re.fullmatch(PROFILE, self.profile):
            raise ValueError("invalid local profile name")
        return self


def private_write(path: Path, value: str):
    fd, candidate = tempfile.mkstemp(dir=path.parent, prefix=".aeon-evennia-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            out.write(value)
            out.flush()
            os.fsync(out.fileno())
        os.replace(candidate, path)
    finally:
        Path(candidate).unlink(missing_ok=True)


def render_settings(config: Configuration):
    config.validate()
    return (
        "# Managed by aeon-evennia. Use the configure command to change this file.\n"
        f"SERVERNAME = {config.name!r}\n"
        "SERVER_HOSTNAME = 'localhost'\n"
        f"TELNET_INTERFACES = [{HOST!r}]\n"
        f"TELNET_PORTS = [{config.port}]\n"
        f"AMP_HOST = {HOST!r}\nAMP_INTERFACE = {HOST!r}\nAMP_PORT = {config.amp_port}\n"
        "TELNET_ENABLED = True\n"
        "SSL_ENABLED = SSH_ENABLED = WEBSERVER_ENABLED = False\n"
        "WEBSOCKET_CLIENT_ENABLED = AJAX_CLIENT_ENABLED = False\n"
        "NEW_ACCOUNT_REGISTRATION_ENABLED = False\n"
        "ALLOWED_HOSTS = ['localhost', '127.0.0.1']\n"
    )


def password_value(password):
    if not isinstance(password, str) or not re.fullmatch(r"[!-~]{12,128}", password) or any(
            char in password for char in "\"'\\"):
        raise ValueError("use 12–128 printable ASCII characters, without spaces, quotes, or backslashes")
    return password


def reachable(port):
    try:
        with socket.create_connection((HOST, port), timeout=0.35):
            return True
    except OSError:
        return False


def _load_owned_profile(store, config):
    if config.profile not in store.names():
        return None
    profile = store.get(config.profile)
    if (profile.host != HOST or profile.port != config.port or profile.protocol != "plain"
            or profile.proxy_command or profile.socks5_host or not profile.require_private_host):
        raise ValueError("profile name is already used by a different destination")
    return profile


class LocalLab:
    def __init__(self, root: Path):
        if not sys.platform.startswith("linux"):
            raise ValueError("the local lab manager requires Linux (WSL is supported)")
        absolute = root.expanduser().absolute()
        if absolute.resolve() != absolute:
            raise ValueError("lab root must not be a symlink or symlinked path")
        self.root = absolute
        self.game = self.root / "game"
        self.manifest = self.root / READY
        self.overrides = self.game / "server/conf/aeon_local_settings.py"
        self.settings = self.game / "server/conf/settings.py"
        self.env = self.root / "venv"
        self.bin = self.env / ("Scripts" if os.name == "nt" else "bin")
        self.evennia = self.bin / ("evennia.exe" if os.name == "nt" else "evennia")
        self.python = self.bin / ("python.exe" if os.name == "nt" else "python")

    def private_root(self, *, create=False):
        if create:
            self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = self.root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or
                (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise ValueError("lab root must be a private directory owned by this account")

    @contextmanager
    def lock(self):
        path = self.root / ".manage.lock"
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            raise ValueError("lab management is locked; check for another command before clearing a stale lock") from None
        try:
            yield
        finally:
            path.rmdir()

    def load(self):
        if self.manifest.is_symlink() or not self.manifest.is_file():
            raise ValueError("not an initialized Aeon Evennia lab")
        raw = json.loads(self.manifest.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.pop("evennia", None) != EVENNIA:
            raise ValueError("unrecognized lab version")
        return Configuration(**raw).validate()

    def write_config(self, configuration):
        content = render_settings(configuration)
        private_write(self.overrides, content)
        private_write(self.manifest, json.dumps({"evennia": EVENNIA, **asdict(configuration)}, indent=2) + "\n")

    def check_settings(self, config):
        if (self.settings.resolve() != self.settings or self.overrides.resolve() != self.overrides
                or not self.settings.read_text(encoding="utf-8").endswith(ATTACH)
                or self.overrides.read_text(encoding="utf-8") != render_settings(config)):
            raise ValueError("managed settings have diverged; do not start this lab until reconciled")

    def run(self, command, *, cwd=None, **kwargs):
        env = {key: value for key, value in os.environ.items()
               if key not in {"DJANGO_SETTINGS_MODULE", "PYTHONHOME", "PYTHONPATH", "EVENNIA_SETTINGS_MODULE"}}
        env["PATH"] = str(self.bin) + os.pathsep + (env.get("PATH") or os.defpath)
        kwargs.setdefault("stdin", subprocess.DEVNULL)
        if "input" in kwargs:
            kwargs.pop("stdin")
        return subprocess.run([str(arg) for arg in command], cwd=cwd or self.game, env=env,
                              text=True, **kwargs)

    def evennia_run(self, *command, **kwargs):
        return self.run([self.evennia, *command], **kwargs)

    def deploy(self, config, python):
        self.private_root(create=True)
        with self.lock():
            if self.manifest.exists() or self.manifest.is_symlink():
                existing = self.load()
                self.check_settings(existing)
                if not self.evennia.is_file():
                    raise ValueError("lab virtual environment is missing")
                return existing
            staging = self.root / ".game-staging"
            if any(p.exists() or p.is_symlink() for p in (self.game, self.env, staging)):
                raise ValueError("found an uncommitted or foreign install; preserve and inspect it before retrying")
            config.validate()
            _load_owned_profile(ProfileStore(), config)
            self.run([python, "-m", "venv", self.env], cwd=self.root, check=True, timeout=120)
            self.run([self.python, "-m", "pip", "install", f"evennia=={EVENNIA}"],
                     cwd=self.root, check=True, timeout=600)
            self.evennia_run("--init", staging.name, cwd=self.root, check=True, timeout=45)
            # Install loopback settings before any migration or service start.
            settings = staging / "server/conf/settings.py"
            private_write(settings, settings.read_text(encoding="utf-8").rstrip() + "\n" + ATTACH)
            os.replace(staging, self.game)
            private_write(self.overrides, render_settings(config))
            self.evennia_run("migrate", "--noinput", check=True, timeout=180)
            self.write_config(config)
            return config

    def require_owned_portal(self):
        pidfile = self.game / "server/portal.pid"
        try:
            info = pidfile.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 24:
                raise ValueError("untrusted portal PID file")
            text = pidfile.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[1-9][0-9]{0,9}", text):
                raise ValueError("invalid portal PID")
            process = Path("/proc") / text
            if process.stat().st_uid != os.getuid() or (process / "cwd").resolve(strict=True) != self.game:
                raise ValueError("unexpected portal owner or directory")
            with (process / "cmdline").open("rb") as stream:
                argv = stream.read(16_384).split(b"\0")
            flag = os.fsencode(f"--pidfile={pidfile}")
            launch = [arg for arg in argv if arg.startswith(b"--python=")]
            if (flag not in argv or len(launch) != 1
                    or not launch[0].startswith(os.fsencode(f"--python={self.env}/"))
                    or not launch[0].endswith(b"/evennia/server/portal/portal.py")):
                raise ValueError("process is not the designated Evennia portal")
        except (OSError, UnicodeError, ValueError):
            raise ValueError("control port is occupied but the managed Evennia portal could not be verified") from None

    def control(self, command, config):
        self.check_settings(config)
        if reachable(config.amp_port):
            self.require_owned_portal()
            command = "status" if command == "start" else command
        elif reachable(config.port):
            raise ValueError("Telnet port is already in use and the control port is unavailable")
        elif command in {"status", "stop"}:
            print("Evennia lab is stopped")
            return 0
        elif not (self.root / ".admin-ready").is_file():
            raise ValueError("run the admin command before starting the lab")
        rc = self.evennia_run(command, timeout=60).returncode
        if rc or command == "status":
            return rc
        deadline = time.monotonic() + 15
        expected = command == "start"
        while time.monotonic() < deadline:
            if reachable(config.amp_port) == expected and reachable(config.port) == expected:
                if not expected:
                    return 0
                self.require_owned_portal()
                report = self.evennia_run("status", capture_output=True, timeout=6)
                if report.returncode == 0 and re.search(r"(?m)^Server: RUNNING\b", report.stdout):
                    return 0
            time.sleep(0.2)
        raise ValueError("Evennia did not reach the requested service state")

    def configure(self, old, new):
        self.check_settings(old)
        if reachable(old.amp_port) or reachable(old.port):
            raise ValueError("stop this lab before changing its configuration")
        store, secret_store = ProfileStore(), SecretStore()
        profile = _load_owned_profile(store, old)
        updated = None
        if profile and new.port != old.port:
            updated = replace(profile, port=new.port)
            for username in profile.characters:
                key = character_secret_key(profile, username)
                if (saved := secret_store.get_password(key)) is not None:
                    secret_store.set_password(character_secret_key(updated, username), saved)
        self.write_config(new)
        if updated:
            store.set(updated)

    def admin(self, config, name, password):
        self.check_settings(config)
        if reachable(config.amp_port) or reachable(config.port):
            raise ValueError("stop this lab before creating or rotating its admin")
        if not re.fullmatch(ACCOUNT, name):
            raise ValueError("invalid admin account name")
        password_value(password)
        if not SecretStore.available():
            raise ValueError("install Aeon MUD's credential-store dependency before creating the admin")
        store = ProfileStore()
        profile = _load_owned_profile(store, config) or Profile(
            config.profile, HOST, config.port, protocol="plain", allow_plaintext=True, reconnect=False,
        )
        updated = replace(profile, username=name, auto_login=False,
                          characters=list(dict.fromkeys([*profile.characters, name])))
        # Never expose traceback/stdout from Django's password operations.
        result = self.run([self.python, "-c", SET_ADMIN], input=json.dumps([name, password]),
                                  capture_output=True, timeout=40)
        if result.returncode or "AEON_EVENNIA_ADMIN_OK" not in result.stdout.splitlines():
            raise ValueError("Evennia refused the admin update; check password rules and initial account")
        try:
            SecretStore().set_password(character_secret_key(updated, name), password)
            store.set(updated)
        except (OSError, ValueError, RuntimeError):
            raise ValueError("server password saved; local profile write failed. Rerun admin with the same password") from None
        private_write(self.root / ".admin-ready", name + "\n")
        print(f"Saved encrypted login. Connect with: aeon-mud connect {config.profile} --login {name}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="aeon-evennia", description=__doc__)
    parser.add_argument("--root", type=Path, default=config_dir() / "evennia")
    subs = parser.add_subparsers(dest="command", required=True)

    def options(command):
        command.add_argument("--name")
        command.add_argument("--port", type=int)
        command.add_argument("--amp-port", type=int)

    deploy = subs.add_parser("deploy", help="Create a private game and install pinned Evennia; do not start it")
    deploy.add_argument("--python", default=sys.executable, help="Python 3.12 or later used for the lab venv")
    deploy.add_argument("--profile")
    options(deploy)
    options(subs.add_parser("configure", help="Change a stopped lab's name or loopback ports"))
    subs.add_parser("show", help="Show the managed configuration without secrets")
    for name in ("start", "stop", "status", "restart"):
        subs.add_parser(name)
    admin = subs.add_parser("admin", help="Create or rotate the initial admin and sync its encrypted Aeon profile")
    admin.add_argument("--username", default="admin")
    admin.add_argument("--password-stdin", action="store_true",
                       help="Read one password line from an explicitly supplied private pipe")
    args = parser.parse_args(argv)
    try:
        lab = LocalLab(args.root)
        fields = {key: getattr(args, key) for key in ("name", "port", "amp_port", "profile")
                  if getattr(args, key, None) is not None}
        if args.command == "deploy":
            config = lab.deploy(replace(Configuration(), **fields), args.python)
            print(f"Ready: {config.name} on {HOST}:{config.port}. Set admin credentials, then start.")
            return 0
        lab.private_root()
        with lab.lock():
            config = lab.load()
            if args.command == "show":
                print(json.dumps({**asdict(config), "host": HOST, "evennia": EVENNIA}, indent=2))
            elif args.command == "configure":
                lab.configure(config, replace(config, **fields).validate())
            elif args.command == "admin":
                if args.password_stdin:
                    password = sys.stdin.readline(130).rstrip("\r\n")
                elif sys.stdin.isatty() and sys.stderr.isatty():
                    password = getpass.getpass("Local Evennia admin password: ")
                    if password != getpass.getpass("Confirm password: "):
                        raise ValueError("passwords did not match")
                else:
                    raise ValueError("an interactive terminal or explicit private --password-stdin pipe is required")
                lab.admin(config, args.username, password)
            elif args.command == "restart":
                if reachable(config.amp_port):
                    rc = lab.control("stop", config)
                    if rc:
                        return rc
                    for _ in range(50):
                        if not reachable(config.amp_port) and not reachable(config.port):
                            break
                        time.sleep(0.1)
                    else:
                        raise ValueError("Evennia has not stopped; refusing to start a second service")
                return lab.control("start", config)
            else:
                return lab.control(args.command, config)
    except (OSError, ValueError, RuntimeError, TypeError, subprocess.SubprocessError) as exc:
        print(f"aeon-evennia: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
