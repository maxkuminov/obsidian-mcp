"""Print the `submitted_tag` of a value, for matching it against the log (#456).

`client_id_submitted` and `client_name_submitted` hold a keyed tag, never the
caller's text, so a log reader without the server's key cannot test a guess
against them. An operator who holds the key and needs to know whether one
specific value was tried computes its tag here and searches for it:

    printf %s 'the-value' | python -m scripts.log_tag

The value is read from stdin (so it stays out of the shell history and the
process list) and `SECRET_KEY` from the environment, exactly as the server
reads it. The key is never printed. A different `SECRET_KEY` gives a different
tag: tags do not correlate across a key rotation.
"""
from __future__ import annotations

import os
import sys


def main() -> int:
    from src.logging_setup import submitted_tag_for_secret

    value = sys.stdin.read()
    if value.endswith("\n"):
        value = value[:-1]
    tag = submitted_tag_for_secret(value, os.environ.get("SECRET_KEY", ""))
    if tag is None:
        print("no tag: SECRET_KEY is not set in the environment", file=sys.stderr)
        return 1
    print(tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
