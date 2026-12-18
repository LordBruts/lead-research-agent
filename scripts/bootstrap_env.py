#!/usr/bin/env python3
"""Create or complete the project's .env without ever printing a secret.

Run it before the first `docker compose up` (and any time after; it is idempotent):

    python3 scripts/bootstrap_env.py

What it does:
1. Reads .env.example as the template (key order and comments come from there).
2. Keeps every value already in .env. This matters: changing a database password or
   Twenty's encryption key after first start would lock you out of existing data.
3. Fills only the *generated* keys that are still blank, with random values.
4. Keeps any extra keys you added to .env that the template doesn't know about
   (their values, not your own comments: comments come from the template).
5. Writes .env atomically with permissions 600 (readable by you only) and prints the
   key NAMES it generated or that still need you, never their values.

Standard library only, so it runs before the virtualenv exists.
"""

from __future__ import annotations

import argparse
import base64
import os
import secrets
import sys
from pathlib import Path

# Keys this script may generate, and how. Database passwords are hex because Twenty
# embeds its password in a postgres:// URL, where special characters would break.
GENERATORS = {
    "LEAD_DB_PASSWORD": lambda: secrets.token_hex(32),
    "TWENTY_DB_PASSWORD": lambda: secrets.token_hex(32),
    # Twenty's docs: "openssl rand -base64 32"
    "TWENTY_ENCRYPTION_KEY": lambda: base64.b64encode(secrets.token_bytes(32)).decode(),
    "SEARXNG_SECRET": lambda: secrets.token_hex(32),
}

# Keys only the user can supply (from OpenRouter and from Twenty's UI).
USER_SUPPLIED = ("OPENROUTER_API_KEY", "TWENTY_API_KEY")


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Ignores comments and blanks; does not expand variables."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def build_env(template: str, existing: dict[str, str]) -> tuple[str, list[str]]:
    """Return the new .env text and the list of keys that were generated this time."""
    out_lines: list[str] = []
    generated: list[str] = []
    seen: set[str] = set()

    for raw in template.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out_lines.append(raw)  # comments and blank lines are copied as they are
            continue
        key, _, default = stripped.partition("=")
        key, default = key.strip(), default.strip()
        seen.add(key)
        if existing.get(key):  # never overwrite a value that is already set
            value = existing[key]
        elif key in GENERATORS:
            value = GENERATORS[key]()
            generated.append(key)
        else:
            value = default
        out_lines.append(f"{key}={value}")

    extras = [k for k in existing if k not in seen]
    if extras:
        out_lines += ["", "# --- Your own additions (kept by bootstrap_env.py) ---"]
        out_lines += [f"{k}={existing[k]}" for k in extras]

    return "\n".join(out_lines) + "\n", generated


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", type=Path, default=root / ".env")
    parser.add_argument("--template", type=Path, default=root / ".env.example")
    args = parser.parse_args(argv)

    template = args.template.read_text()
    existing = parse_env(args.env.read_text()) if args.env.exists() else {}
    text, generated = build_env(template, existing)

    # Write a temp file next to .env (mode 600 from the first byte, so secrets are never
    # world-readable), flush it to disk, then rename it over .env in one atomic step.
    # A crash or full disk part-way through leaves the old .env untouched: losing
    # TWENTY_ENCRYPTION_KEY or a database password would lock you out of existing data.
    tmp = args.env.with_name(args.env.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, args.env)
    finally:
        tmp.unlink(missing_ok=True)

    final = parse_env(text)
    print(f"{args.env.name}: written (mode 600)")
    print("  generated now: " + (", ".join(generated) if generated else "nothing (all set)"))
    missing = [k for k in USER_SUPPLIED if not final.get(k)]
    if missing:
        print("  still needed from you: " + ", ".join(missing))
    return 0


if __name__ == "__main__":
    sys.exit(main())
