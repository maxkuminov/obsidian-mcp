"""Print the `submitted_tag` of a value, for matching it against the log (#456).

`client_id_submitted` and `client_name_submitted` hold a keyed tag, never the
caller's text, so a log reader without the server's key cannot test a guess
against them offline (one who can also send requests can still compare the
tag of a submitted guess: accepted limitation L8 of #456). An operator who holds the key and needs to know whether one
specific value was tried computes its tag here and searches for it:

    printf %s 'the-value' | python -m scripts.log_tag

The value is read from stdin, byte for byte (so it stays out of the shell
history and the process list; use `printf %s`, since a trailing newline is
part of the value). `SECRET_KEY` is read from the process environment only:
unlike the server's `Settings`, this script does not read `.env`, so export
the deployment's value first (for example `set -a; . ./.env; set +a` in a
subshell). The key is never printed. A different `SECRET_KEY` gives a different
tag: tags do not correlate across a key rotation.
"""
from __future__ import annotations

import os
import sys


def main() -> int:
    from src.logging_setup import submitted_tag_for_secret

    try:
        # The raw bytes: text-mode stdin would translate `\r\n`.
        value = sys.stdin.buffer.read().decode("utf-8")
    except UnicodeDecodeError:
        print("no tag: the value is not UTF-8", file=sys.stderr)
        return 1
    tag = submitted_tag_for_secret(value, os.environ.get("SECRET_KEY", ""))
    if tag is None:
        print("no tag: SECRET_KEY is not set in the environment", file=sys.stderr)
        return 1
    print(tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
