"""Small, language-neutral patch format for incremental announcement delivery.

Patch operations address Unicode code points (Python ``str`` indices, which
also match JavaScript's ``Array.from(text)``).  Applying the operations in
order to the declared base draft reproduces the newer draft exactly::

    {"copy": [start, end]}   # copy base[start:end]
    {"insert": "literal"}    # append literal text

Deletions are implicit: code points not covered by a ``copy`` operation are
dropped.  Keeping the format this simple lets the playback page reconstruct
the full announcement without shipping a diff engine to the browser.
"""

from __future__ import annotations

import difflib

PATCH_FORMAT = "codepoints"


def _append_copy(ops: list[dict], start: int, end: int) -> None:
    if end <= start:
        return
    if ops and "copy" in ops[-1] and ops[-1]["copy"][1] == start:
        ops[-1]["copy"][1] = end
    else:
        ops.append({"copy": [start, end]})


def _append_insert(ops: list[dict], text: str) -> None:
    if not text:
        return
    if ops and "insert" in ops[-1]:
        ops[-1]["insert"] += text
    else:
        ops.append({"insert": text})


def build_patch(base: str, new: str) -> list[dict] | None:
    """Return operations turning *base* into *new*, or ``None`` if impossible."""
    if not isinstance(base, str) or not isinstance(new, str):
        return None

    matcher = difflib.SequenceMatcher(None, base, new, autojunk=False)
    ops: list[dict] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            _append_copy(ops, i1, i2)
        elif tag in ("replace", "insert"):
            _append_insert(ops, new[j1:j2])
        # "delete" needs no operation: skipped base code points vanish.
    try:
        if apply_patch(base, ops) != new:
            return None
    except (TypeError, ValueError):
        return None
    return ops


def apply_patch(base: str, ops: list[dict]) -> str:
    """Apply a patch produced by :func:`build_patch`."""
    if not isinstance(base, str) or not isinstance(ops, list):
        raise ValueError("invalid patch")
    parts: list[str] = []
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("invalid patch operation")
        if set(op) == {"copy"}:
            span = op["copy"]
            if (
                not isinstance(span, list)
                or len(span) != 2
                or not all(isinstance(n, int) and not isinstance(n, bool) for n in span)
            ):
                raise ValueError("invalid copy operation")
            start, end = span
            if start < 0 or end < start or end > len(base):
                raise ValueError("copy operation out of range")
            parts.append(base[start:end])
        elif set(op) == {"insert"}:
            text = op["insert"]
            if not isinstance(text, str):
                raise ValueError("invalid insert operation")
            parts.append(text)
        else:
            raise ValueError("invalid patch operation")
    return "".join(parts)
