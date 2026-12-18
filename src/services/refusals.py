"""One caller-visible shape for every refusal a tool call can receive.

`usage_logs.params["error"]` is an *operator's* field — nothing the caller ever
sees — so "typed, actionable refusal" has to mean something the agent on the
other end can parse. That is this module: a `Refusal` value, a closed set of
codes, and one renderer that appends a single machine-readable final line to
the human prose a tool already returns:

```
MCP-REFUSAL {"code":"rate_limited","scope":"principal","limit":600,"limit_unit":"calls_per_minute","retry_after_seconds":1}
```

The sentinel is line-initial and the JSON is one line, so the pair survives
being quoted into a transcript, and appending it is **additive**: every
existing refusal keeps its wording, so every `in` / `startswith` assertion that
was written against that wording still holds.

**This module imports nothing from the application.** `tools.py`, `quotas.py`,
`embeddings.py` and `rate_limits.py` all render refusals, and a shared
vocabulary that imported any of them could not be used by the others without a
cycle. That is also why `ProviderInputTooLarge` — raised by the embedding
providers, handled by the search tools — is declared *here* rather than in
`src/services/embeddings.py`: the code that raises it and the code that handles
it then share one dependency-free contract and neither depends on the other's
module.

**`retry_after_seconds` is present only where retrying can succeed.** The
whole seconds until a token is available for a bucket refusal, the interval to
the next UTC reset for a quota refusal — and **absent** for a refusal a retry
cannot fix, so that no refusal invites a loop that cannot end. `Refusal`
enforces the two the spec names outright (`no_vault_assigned`,
`argument_not_encodable`) — and the six write-precondition codes, none of which
a delay can help — and permits every other code to omit it; where it is present
it must be a whole number of at least one second. The codes that deliberately
omit it are named at their definitions below.

**Two field vocabularies share this one line format.** The gate refusals speak
of buckets (`scope`, `limit`, `limit_unit`, `retry_after_seconds`); the
write-precondition refusals (#205) speak of files (`path`, `current_hash`,
`cap_name`, `cap_bytes`, `nothing_written`). `code` says which vocabulary a
line is in, and `as_payload` renders only the fields that vocabulary uses.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

#: The line-initial token that introduces the machine-readable line. Fixed, and
#: deliberately not a word an ordinary sentence of refusal prose starts with.
SENTINEL = "MCP-REFUSAL"

#: The characters `json.dumps(..., ensure_ascii=False)` and
#: `pydantic_core.to_json` leave raw that must never reach a machine line
#: (#442 part A, design D1): DEL and C1 (U+0085 NEL among them), U+2028,
#: U+2029, and every surrogate code point. JSON already escapes C0, so with
#: this set no character `str.splitlines` treats as a break survives raw.
LINE_SAFE_ESCAPE_SET = re.compile("[\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def line_safe_text(serialized: str) -> str:
    """Already-serialized JSON text with every `LINE_SAFE_ESCAPE_SET`
    character written as `\\uXXXX` (design D2).

    Sound only on JSON text: outside string literals such text is ASCII, so a
    matched character is always inside a string, where the escape decodes to
    the same code point. The identity when nothing matches, so ordinary
    output is byte-identical."""
    return LINE_SAFE_ESCAPE_SET.sub(lambda m: f"\\u{ord(m.group(0)):04x}", serialized)


def line_safe_json(obj, **kwargs) -> str:
    """`json.dumps(obj, ensure_ascii=False, **kwargs)`, made line-safe."""
    return line_safe_text(json.dumps(obj, ensure_ascii=False, **kwargs))

# ── The closed code set ─────────────────────────────────────────────────────
#
# A *caller-facing* vocabulary, which is not the same thing as the
# operator-facing `usage_logs` marker register in
# `docs/architecture/usage-attribution.md`: the two answer different questions
# and are permitted to differ. The clearest case is the provider input-limit
# rejection, whose caller-facing code is `argument_too_long` (the caller's
# query was too big — one actionable failure mode) while its marker is
# `provider_input_rejected` and post-body (the body ran and made a network
# call, so the row belongs inside the latency percentiles).

RATE_LIMITED = "rate_limited"
SLOT_TIMEOUT = "slot_timeout"
ARGUMENT_TOO_LONG = "argument_too_long"
OVER_QUOTA = "over_quota"
NO_VAULT_ASSIGNED = "no_vault_assigned"
ARGUMENT_NOT_ENCODABLE = "argument_not_encodable"
VAULT_ROOT_OVERLAP = "vault_root_overlap"
VAULT_ROOT_UNEXAMINABLE = "vault_root_unexaminable"
VAULT_ROOT_NOT_READY = "vault_root_not_ready"

# ── The write-precondition codes (#205) ─────────────────────────────────────
#
# Six codes for one question — "may this write proceed against the bytes the
# caller believes are on disk?" — and they are six rather than one because the
# **action that resolves each of them differs**. A caller told "re-read and
# retry" for a malformed hash retries forever with the same malformed hash; one
# told the same for a file over the read cap fetches a hash it can never
# obtain. The prose half of each refusal states its own remedy; these codes let
# an agent branch on it without parsing that prose.
#
# `stale_precondition` and `concurrent_write` are deliberately **two** codes,
# not one "conflict": they are two different windows. The first says the file
# moved *before* the call — the caller's own read is stale and the refusal
# hands back the current hash, which is resendable. The second says the file
# moved *during* the call, between this call's read and its publishing rename,
# so no hash computed before the call can be valid and only a re-read helps.

STALE_PRECONDITION = "stale_precondition"
CONCURRENT_WRITE = "concurrent_write"
NO_INCUMBENT = "no_incumbent"
MALFORMED_PRECONDITION = "malformed_precondition"
PRECONDITION_UNAVAILABLE = "precondition_unavailable"
PRECONDITION_REQUIRED = "precondition_required"

#: The six above, as a set. `as_payload` renders these codes with the
#: **absent-not-null** rule over every field: they carry their own vocabulary
#: (`path`, `current_hash`, `cap_name`, `cap_bytes`, `nothing_written`) and
#: none of the token-bucket fields, so emitting `"scope":null` on one would be
#: three keys of noise in a line an agent parses.
PRECONDITION_CODES = frozenset(
    {
        STALE_PRECONDITION,
        CONCURRENT_WRITE,
        NO_INCUMBENT,
        MALFORMED_PRECONDITION,
        PRECONDITION_UNAVAILABLE,
        PRECONDITION_REQUIRED,
    }
)

#: The task-tool codes (#428, design D16). Body-only, like their siblings:
#: each names a fact about the note's current bytes or the call's arguments,
#: so none carries a retry interval or a bucket field.
#: `response_cap_too_small` is a read refusal (`list_tasks` / `task_agenda`),
#: nothing written by definition.
TASK_CODES = frozenset({
    "task_not_found", "task_ambiguous", "task_changed", "already_completed",
    "task_cancelled", "task_malformed", "recurrence_unsupported",
    "on_completion_unsupported", "duplicate_task", "response_cap_too_small",
    # #430 (`move_task`): nothing written, like their siblings.
    "resume_unmatched", "block_id_conflict",
})

#: #430: `move_task`'s partial outcome. A **body** code, not a task code: it
#: is rendered with `disposition="partial"` and never carries
#: `nothing_written` (the destination was published). It is the only code
#: that may carry the four move fields below.
TASK_MOVE_INCOMPLETE = "task_move_incomplete"

#: The `reason` values a `task_move_incomplete` refusal may carry (#430, D11),
#: one per row of its outcome table.
TASK_MOVE_INCOMPLETE_REASONS = frozenset({
    "concurrent_write", "source_missing", "source_changed", "source_ambiguous",
    "destination_changed", "destination_not_a_task", "destination_unverified",
    "vault_assignment_changed",
    "vault_anchor_lost_at_publish", "vault_confirmation_unavailable",
    "permissions_not_applied", "io_failure",
})

# Body-only codes omit unrelated bucket fields. Existing gate codes retain
# their historical wire shape, including argument_too_long at the provider.
BODY_CODES = frozenset({
    "permission_denied", "related_source_not_found", "related_source_not_embedded",
    "vault_assignment_changed", "vault_anchor_lost_at_publish",
    "vault_confirmation_unavailable", "invalid_argument", "validation_failed",
    "invalid_path", "unsafe_path", "not_found", "already_exists",
    "read_window_unavailable", "selector_unresolved", "match_not_found",
    "match_ambiguous", "content_unsafe", "size_limit", "resource_limit",
    "unsupported_filesystem", "io_failure", "index_not_ready",
    "transfer_unavailable", "credential_unusable", "fetch_refused",
    "transfer_busy", "transfer_timeout", "partial_completion", "publication_uncertain",
    TASK_MOVE_INCOMPLETE,
} | TASK_CODES)

CODES = frozenset(
    {
        RATE_LIMITED,
        SLOT_TIMEOUT,
        ARGUMENT_TOO_LONG,
        OVER_QUOTA,
        NO_VAULT_ASSIGNED,
        ARGUMENT_NOT_ENCODABLE,
        VAULT_ROOT_OVERLAP,
        VAULT_ROOT_UNEXAMINABLE,
        VAULT_ROOT_NOT_READY,
    }
    | PRECONDITION_CODES | BODY_CODES
)

#: The codes for which a retry interval is **forbidden**, not merely omitted.
#: An unassigned vault and an unencodable argument are facts about the caller's
#: account and the caller's own bytes, and neither changes because time passed;
#: quoting any number there would tell an obedient agent to sleep and try again
#: forever. Every write-precondition code joins them for the same reason: no
#: amount of waiting makes a stale hash match, makes a malformed one canonical,
#: or shrinks a file below a read cap. Their remedy is a re-read, never a sleep.
FUTILE_CODES = frozenset(
    {NO_VAULT_ASSIGNED, ARGUMENT_NOT_ENCODABLE} | PRECONDITION_CODES
)

#: The scope strings the two token buckets refuse under. `principal_write` and
#: `principal` are different facts about the same tool, so they are never
#: merged — in the refusal the caller reads, and (see `rate_limits.py`) in the
#: coalescing key the operator's row is written under.
SCOPE_PRINCIPAL = "principal"
SCOPE_PRINCIPAL_WRITE = "principal_write"

#: `limit_unit` values. A limit without its unit is a number an agent cannot
#: act on: 120 what, per what?
CALLS_PER_MINUTE = "calls_per_minute"
CALLS_PER_DAY = "calls_per_day"
CHARACTERS = "characters"
CONCURRENT_CALLS = "concurrent_calls"


class RefusalShapeError(ValueError):
    """A `Refusal` that could not be honestly rendered.

    Raised at construction, so a bad refusal fails where it is built rather
    than reaching an agent as a line it cannot parse.
    """


@dataclass(frozen=True)
class Refusal:
    """The machine-readable half of one refusal.

    Every field except `code` is optional. For a gate refusal the three bucket
    fields are rendered as JSON `null` when the gate has nothing to say —
    `retry_after_seconds` alone is *omitted* rather than nulled, because
    "absent" is the contract's own way of saying "do not retry this". For a
    write-precondition refusal (`PRECONDITION_CODES`) every field is omitted
    when it does not apply; see `as_payload`.
    """

    code: str
    scope: str | None = None
    limit: int | None = None
    limit_unit: str | None = None
    retry_after_seconds: int | None = None

    # ── the write-precondition fields (#205) ───────────────────────────────
    #
    # Every one of them is **absent** from the rendered line when it does not
    # apply, never null: a `no_incumbent` refusal has no current hash to name,
    # and `"current_hash":null` invites a client to read a field that means
    # nothing. `nothing_written` is a `bool | None` for the same reason — a
    # post-rename partial success (`move_note`) must be able to render this
    # code while saying *nothing* about whether the vault changed, because it
    # did.

    #: The vault-relative path the refusal is about, already bounded by the
    #: caller (`vault.MAX_PATH_CHARS`) exactly as every other path-bearing
    #: message is.
    path: str | None = None
    #: The file's `content_hash` as the tool just read it — present only where
    #: the tool actually read the incumbent, so a compliant agent recovers in
    #: one retry instead of two calls.
    current_hash: str | None = None
    #: The cap that made the incumbent unreadable, by name (`MAX_NOTE_BYTES`,
    #: `MAX_FILE_READ_BYTES`) and by value. A cap without its name is a number
    #: no operator can act on.
    cap_name: str | None = None
    cap_bytes: int | None = None
    #: True where the vault and every derived index row are untouched. The
    #: call's own `usage_logs` row is written regardless — that row is the
    #: audit trail, not a mutation.
    nothing_written: bool | None = None

    # ── the task-move fields (#430, D11) ───────────────────────────────────
    #
    # Absent, never null, like the precondition fields, and set **only** by a
    # `task_move_incomplete` refusal (checked at construction): `path` is
    # then the source note, `destination_path` the destination, `source_id`
    # the id the call named, `destination_id` the moved task's id at the
    # destination (absent when the destination was found changed, no longer a
    # task, or could not be read), and `reason` one of `TASK_MOVE_INCOMPLETE_REASONS`.
    destination_path: str | None = None
    source_id: str | None = None
    destination_id: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.code not in CODES:
            raise RefusalShapeError(
                f"{self.code!r} is not one of the declared refusal codes: "
                + ", ".join(sorted(CODES))
            )
        retry = self.retry_after_seconds
        if retry is not None:
            if self.code in FUTILE_CODES:
                raise RefusalShapeError(
                    f"{self.code!r} must not carry retry_after_seconds: "
                    "retrying it can never succeed."
                )
            if isinstance(retry, bool) or not isinstance(retry, int) or retry < 1:
                raise RefusalShapeError(
                    "retry_after_seconds must be a whole number of at least 1 "
                    f"second, not {retry!r}."
                )
        # A cap is a name **and** a value or it is neither: `cap_bytes` alone
        # is a number with no knob attached, and `cap_name` alone is a knob
        # with no threshold. The one code that carries a cap must carry both,
        # so an operator reading the line learns which setting applies.
        if (self.cap_name is None) != (self.cap_bytes is None):
            raise RefusalShapeError(
                "cap_name and cap_bytes are one fact and are set together, "
                f"not {self.cap_name!r} / {self.cap_bytes!r}."
            )
        if self.code == PRECONDITION_UNAVAILABLE and self.cap_name is None:
            raise RefusalShapeError(
                f"{PRECONDITION_UNAVAILABLE!r} exists to name the cap that "
                "made the comparison impossible; it must carry cap_name and "
                "cap_bytes."
            )
        move_fields = (self.destination_path, self.source_id, self.destination_id, self.reason)
        if self.code != TASK_MOVE_INCOMPLETE:
            if any(v is not None for v in move_fields):
                raise RefusalShapeError(
                    "destination_path, source_id, destination_id and reason are "
                    f"carried only by {TASK_MOVE_INCOMPLETE!r}, not {self.code!r}."
                )
        else:
            if self.reason not in TASK_MOVE_INCOMPLETE_REASONS:
                raise RefusalShapeError(
                    f"{TASK_MOVE_INCOMPLETE!r} must carry a reason from "
                    + ", ".join(sorted(TASK_MOVE_INCOMPLETE_REASONS))
                    + f", not {self.reason!r}."
                )
            if self.nothing_written is not None:
                raise RefusalShapeError(
                    f"{TASK_MOVE_INCOMPLETE!r} is a partial outcome and never "
                    "carries nothing_written."
                )

    def as_payload(self) -> dict:
        """The JSON object the sentinel line carries.

        Two field vocabularies, one line format. A **gate** refusal (the token
        buckets, the quota, the argument screens, the vault-root quarantine)
        renders `scope`, `limit` and `limit_unit` whether or not it filled
        them, because that five-field shape is the contract those callers were
        written against and a key that vanishes is a client change. A
        **precondition** refusal (#205) renders only the fields that apply, the
        absent-not-null rule its own contract states: the two vocabularies do
        not overlap, so there is nothing for a precondition line to say about a
        bucket scope.
        """
        payload: dict = {"code": self.code}
        if self.code not in PRECONDITION_CODES | BODY_CODES:
            payload["scope"] = self.scope
            payload["limit"] = self.limit
            payload["limit_unit"] = self.limit_unit
        for name in ("path", "destination_path", "source_id", "destination_id", "reason",
                     "current_hash", "cap_name", "cap_bytes", "nothing_written"):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        if self.retry_after_seconds is not None:
            payload["retry_after_seconds"] = self.retry_after_seconds
        return payload


def sentinel_line(refusal: Refusal) -> str:
    """The single final line, rendered.

    `separators` without spaces and `ensure_ascii=False` keep it to one compact
    line; `sort_keys` is deliberately **not** used, so the field order is the
    declaration order a reader of this module sees. `line_safe_json` escapes
    the separators `ensure_ascii=False` would leave raw (#442 part A), so a
    canonical path holding U+2028 cannot split the line or push a forged one
    after it; a payload without them renders byte-identically.
    """
    return f"{SENTINEL} " + line_safe_json(
        refusal.as_payload(), separators=(",", ":")
    )


def has_sentinel(text: str) -> bool:
    """Does `text` already end with a rendered sentinel line?"""
    if not text:
        return False
    return text.rsplit("\n", 1)[-1].startswith(f"{SENTINEL} ")


def render(prose: str, refusal: Refusal, *, authoritative: bool = False) -> str:
    """`prose`, unchanged, with the sentinel line appended.

    **Idempotent.** A refusal message is built at one altitude and rendered at
    another — `quotas.quota_refusal_message` composes the over-quota prose, the
    decorator decides the retry interval — and the two must not be able to
    stack two sentinel lines on one message by both doing their job. A message
    that already ends in a rendered line is returned untouched.
    """
    # BodyOutcome passes original prose and owns the final line. A quoted
    # caller-controlled sentinel must never suppress that authoritative line.
    if not authoritative and has_sentinel(prose):
        return prose
    return f"{prose}\n{sentinel_line(refusal)}"


class ProviderInputTooLarge(Exception):
    """An embedding provider refused the input as too large for *its* limit.

    Declared here, and not in `src/services/embeddings.py`, so the code that
    raises it and the code that handles it share a module that imports neither.

    A character cap is necessary and not sufficient: 8,192 characters of a
    densely-tokenizing script can still exceed a provider's token limit, so the
    cap cannot promise the provider will accept the input. The search tools
    translate this exception into the ordinary `argument_too_long` refusal
    carrying `reason`, so an agent sees one actionable failure mode for "the
    query was too large" whichever limit actually applied.
    """

    def __init__(self, reason: str, *, provider: str | None = None) -> None:
        super().__init__(reason)
        #: The provider's own stated reason, passed through to the caller.
        self.reason = reason
        #: Which provider said so, for the operator-facing log. Optional: the
        #: caller-facing message is the same either way.
        self.provider = provider
