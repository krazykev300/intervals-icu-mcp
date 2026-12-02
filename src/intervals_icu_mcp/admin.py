"""Host admin commands: `intervals-icu-mcp admin <command>`.

`set-oauth` writes the Intervals.icu OAuth client secret into the `.env` the
systemd unit loads. The secret is read only at a hidden prompt, checked before
anything is written, and never printed: output shows a short fingerprint so the
owner can tell two values apart without seeing either.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from dotenv import dotenv_values

SECRET_KEY = "INTERVALS_ICU_OAUTH_CLIENT_SECRET"
CLIENT_ID_KEY = "INTERVALS_ICU_OAUTH_CLIENT_ID"
JWT_KEY = "INTERVALS_ICU_OAUTH_JWT_KEY"
DEFAULT_UNIT = "intervals-icu.service"
SECRET_LENGTH = 32
_HEX = re.compile(r"[0-9a-fA-F]+")

Runner = Callable[[list[str]], str]


class AdminError(Exception):
    """A refusal with a message that is safe to print (it never holds a secret)."""


def fingerprint(secret: str) -> str:
    """Short, one-way label for a secret: enough to compare, useless to recover."""
    return "sha256:" + hashlib.sha256(secret.encode()).hexdigest()[:12]


def check_secret(value: str, current: str | None) -> str:
    """Return the secret to write, or raise AdminError. Messages never echo `value`."""
    secret = value.strip()
    if not secret:
        raise AdminError("No secret entered. Nothing was written.")
    repeats = len(secret) // SECRET_LENGTH
    if (
        repeats > 1
        and len(secret) % SECRET_LENGTH == 0
        and secret == secret[:SECRET_LENGTH] * repeats
    ):
        raise AdminError(
            f"That is the same {SECRET_LENGTH} characters pasted {repeats} times. "
            "Paste it once. Nothing was written."
        )
    if len(secret) != SECRET_LENGTH or not _HEX.fullmatch(secret):
        kind = "hex characters" if _HEX.fullmatch(secret) else "characters, not all hex"
        raise AdminError(
            f"Expected {SECRET_LENGTH} hex characters (Intervals.icu Settings > Apps > "
            f"Manage App), got {len(secret)} {kind}. Nothing was written."
        )
    if current is not None and secret == current.strip():
        raise AdminError(
            f"Same as the secret already set ({fingerprint(secret)}). Nothing to change."
        )
    return secret


def _run(command: list[str]) -> str:
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=10)
    if result.returncode != 0:
        raise AdminError(f"`{' '.join(command)}` failed: {result.stderr.strip()}")
    return result.stdout


def unit_env_file(unit: str, run: Runner = _run) -> Path:
    """The EnvironmentFile of exactly this systemd unit; no name matching."""
    try:
        load_state = run(["systemctl", "show", "--property=LoadState", "--value", unit]).strip()
        files = run(["systemctl", "show", "--property=EnvironmentFiles", "--value", unit])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise AdminError(f"Could not ask systemd about {unit}; pass --env-file PATH.") from exc
    if load_state != "loaded":
        raise AdminError(
            f"No systemd unit named {unit} ({load_state or 'unknown'}). "
            "Pass --unit NAME or --env-file PATH."
        )
    # One "PATH (ignore_errors=no)" entry per line.
    paths = [line.split(" (", 1)[0].strip() for line in files.splitlines() if line.strip()]
    if len(paths) != 1:
        found = "no EnvironmentFile" if not paths else f"{len(paths)} EnvironmentFiles"
        raise AdminError(f"{unit} has {found}; pass --env-file PATH.")
    return Path(paths[0])


def write_env_values(path: Path, updates: dict[str, str]) -> None:
    """Set KEY=value lines in place, keep every other line, replace the file atomically.

    The new file is mode 600 and keeps the old owner, so a run under sudo does
    not leave a root-owned file the service user cannot read.
    """
    lines = path.read_text().splitlines()
    pending = dict(updates)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if "=" in line and key in pending:
            out.append(f"{key}={pending.pop(key)}")
        else:
            out.append(line)
    out.extend(f"{key}={value}" for key, value in pending.items())

    stat = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        if hasattr(os, "chown") and os.geteuid() == 0:
            os.chown(tmp, stat.st_uid, stat.st_gid)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def set_oauth(
    args: argparse.Namespace,
    *,
    prompt: Callable[[str], str] = getpass.getpass,
    is_tty: Callable[[], bool] = sys.stdin.isatty,
    run: Runner = _run,
    out: Callable[[str], None] = print,
) -> int:
    """Write the OAuth client secret (and optionally the client id) to the unit's .env."""
    path = Path(args.env_file) if args.env_file else unit_env_file(args.unit, run)
    if not path.is_file():
        raise AdminError(f"{path} does not exist. Nothing was written.")
    if not is_tty():
        raise AdminError(
            "Run this from a terminal: the secret is read only at a hidden prompt, "
            "never from a pipe or an argument."
        )
    client_id = (args.client_id or "").strip()
    if args.client_id is not None and (not client_id or any(c.isspace() for c in client_id)):
        raise AdminError("--client-id must be one word with no spaces. Nothing was written.")

    current_values = dotenv_values(path)
    current = current_values.get(SECRET_KEY) or None
    out(f"Env file: {path}")
    out(f"Current secret: {fingerprint(current) if current else 'not set'}")
    secret = check_secret(
        prompt("Intervals.icu OAuth client secret (hidden, paste once): "), current
    )

    updates = {SECRET_KEY: secret}
    if client_id:
        updates[CLIENT_ID_KEY] = client_id
    write_env_values(path, updates)
    out(f"Wrote {SECRET_KEY} ({fingerprint(secret)}) to {path}.")
    if client_id:
        out(f"Wrote {CLIENT_ID_KEY}={client_id}.")
    if current and not (current_values.get(JWT_KEY) or "").strip():
        out(
            f"Note: {JWT_KEY} is not set, so the sign-in storage key comes from the client "
            "secret. Changing the secret signs every athlete out; they reconnect in Claude. "
            f"Set {JWT_KEY} (openssl rand -hex 32) to keep sign-ins across a future rotation."
        )
    out(f"Restart to apply: sudo systemctl restart {args.unit}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="intervals-icu-mcp admin", description="Host admin commands."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    oauth = commands.add_parser(
        "set-oauth",
        help="Set the Intervals.icu OAuth client secret in the service's .env",
        description=(
            "Write INTERVALS_ICU_OAUTH_CLIENT_SECRET to the EnvironmentFile of the systemd "
            "unit. The secret is asked for at a hidden prompt only."
        ),
    )
    oauth.add_argument(
        "--unit",
        default=DEFAULT_UNIT,
        help=f"Exact systemd unit name whose EnvironmentFile to update (default {DEFAULT_UNIT})",
    )
    oauth.add_argument(
        "--env-file", help="Write this .env instead of asking systemd (not a secret)"
    )
    oauth.add_argument("--client-id", help="Also set INTERVALS_ICU_OAUTH_CLIENT_ID (not a secret)")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for `intervals-icu-mcp admin ...`."""
    args = _parser().parse_args(argv)
    try:
        if args.command == "set-oauth":
            return set_oauth(args)
    except AdminError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. Nothing was written.", file=sys.stderr)
        return 130
    return 2
