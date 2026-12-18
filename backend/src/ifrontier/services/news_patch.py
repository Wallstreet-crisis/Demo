"""Visible-text patch measurement for intelligence versions.

This module is pure (no database, no clock, no environment access).  It owns
the single definition of what counts as a "visible character" for mutation and
inspection billing:

* line endings are unified (``CRLF``/``CR`` -> ``LF``);
* zero-width / bidi / format controls are removed;
* text is NFC-normalised;
* units are grapheme clusters: combining marks and variation selectors stay
  attached to their base character (design 22, "组合附标随基字处理");
* edits are measured with Levenshtein distance over those units, so an
  insertion, a deletion and a substitution each cost exactly one unit.

The same alignment is used to expose authorised local patch fragments during a
paid inspection: only changed fragments inside the requested window are ever
returned, hidden-side fragments are capped by the window budget so a single
inspection cannot recover a whole deleted paragraph, and hidden version
lengths are never part of a quote.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from array import array
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


__all__ = [
    "PatchValidationError",
    "normalize_visible_text",
    "visible_units",
    "text_digest",
    "edit_distance",
    "alignment_columns",
    "diff_summary",
    "diff_details",
    "inspect_layer",
    "MAX_ALIGN_CELLS",
]


class PatchValidationError(ValueError):
    """Invalid text / window / layer input (safe to show to the caller)."""


# Format/control characters that never count as visible text.  Newline and
# tab are kept (a line break is a visible structural edit).  Everything in
# Unicode category Cf (ZWSP, ZWNJ, ZWJ, bidi controls, BOM, word joiner, soft
# hyphen ...) is dropped, as are remaining Cc control characters.
def _is_invisible(ch: str) -> bool:
    if ch in ("\n", "\t"):
        return False
    category = unicodedata.category(ch)
    return category in {"Cf", "Cc", "Cs"}


def normalize_visible_text(text: Any) -> str:
    """Canonical visible form used for every measurement and quote binding."""
    raw = str(text if text is not None else "")
    unified = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(ch for ch in unified if not _is_invisible(ch))
    return unicodedata.normalize("NFC", cleaned)


def _is_attaching(ch: str) -> bool:
    cp = ord(ch)
    if unicodedata.combining(ch):
        return True
    category = unicodedata.category(ch)
    if category in {"Mn", "Me", "Mc"}:
        return True
    # Variation selectors and emoji skin-tone modifiers attach to their base.
    if cp in {0xFE0E, 0xFE0F} or 0xE0100 <= cp <= 0xE01EF:
        return True
    if 0x1F3FB <= cp <= 0x1F3FF:
        return True
    return False


def _units_from_normalized(normalized: str) -> List[str]:
    units: List[str] = []
    for ch in normalized:
        if units and _is_attaching(ch):
            units[-1] += ch
        else:
            units.append(ch)
    return units


def visible_units(text: Any) -> List[str]:
    """Split raw text into visible grapheme-cluster units."""
    return _units_from_normalized(normalize_visible_text(text))


def text_digest(text: Any) -> str:
    """Stable digest of the normalized visible text (quote/comparison binding)."""
    normalized = normalize_visible_text(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _trim_common(prefix: Sequence[str], suffix: Sequence[str]) -> Tuple[int, int]:
    i = 0
    max_i = min(len(prefix), len(suffix))
    while i < max_i and prefix[i] == suffix[i]:
        i += 1
    j = 0
    max_j = min(len(prefix) - i, len(suffix) - i)
    while j < max_j and prefix[len(prefix) - 1 - j] == suffix[len(suffix) - 1 - j]:
        j += 1
    return i, j


def edit_distance(parent: Any, child: Any, *, max_units: Optional[int] = None) -> int:
    """Levenshtein distance over visible grapheme units.

    ``max_units`` enables early termination: once the minimum of a whole row
    exceeds the cap the function returns ``max_units + 1``.  The caller uses
    this to reject oversized edits before pricing or storing anything.
    """
    a = visible_units(parent)
    b = visible_units(child)
    if a == b:
        return 0
    if max_units is not None and abs(len(a) - len(b)) > int(max_units):
        return int(max_units) + 1
    prefix, suffix = _trim_common(a, b)
    if prefix:
        a = a[prefix : len(a) - suffix if suffix else len(a)]
        b = b[prefix : len(b) - suffix if suffix else len(b)]
    if not a:
        return len(b)
    if not b:
        return len(a)
    # Iterate with the shorter sequence on the inner axis.
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            value = previous[j - 1] + (0 if ca == cb else 1)
            deletion = previous[j] + 1
            if deletion < value:
                value = deletion
            insertion = current[j - 1] + 1
            if insertion < value:
                value = insertion
            current[j] = value
            if value < row_min:
                row_min = value
        if max_units is not None and row_min > int(max_units):
            return int(max_units) + 1
        previous = current
    return previous[-1]


# Number of DP cells above which alignment falls back to difflib matching.
# 4M cells with array('H') is ~8 MB; the bounded fallback keeps huge texts
# responsive while edit_distance still gives the exact billing figure.
MAX_ALIGN_CELLS = 4_000_000


Column = Tuple[Optional[int], Optional[int]]  # (parent index, child index)


def _align_dp(a: Sequence[str], b: Sequence[str]) -> List[Column]:
    n, m = len(a), len(b)
    if max(n, m) > 65534:
        return _align_fallback(a, b)
    try:
        rows: List[array] = [array("H", [0]) * (m + 1) for _ in range(n + 1)]
    except (MemoryError, OverflowError):
        return _align_fallback(a, b)
    for j in range(m + 1):
        rows[0][j] = j
    for i in range(1, n + 1):
        rows[i][0] = i
    for i in range(1, n + 1):
        ca = a[i - 1]
        row = rows[i]
        prev = rows[i - 1]
        for j in range(1, m + 1):
            best = prev[j - 1] + (0 if ca == b[j - 1] else 1)
            deletion = prev[j] + 1
            if deletion < best:
                best = deletion
            insertion = row[j - 1] + 1
            if insertion < best:
                best = insertion
            row[j] = best

    columns: List[Column] = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0:
            if a[i - 1] == b[j - 1] and rows[i][j] == rows[i - 1][j - 1]:
                columns.append((i - 1, j - 1))
                i -= 1
                j -= 1
                continue
            if rows[i][j] == rows[i - 1][j - 1] + 1:
                columns.append((i - 1, j - 1))
                i -= 1
                j -= 1
                continue
        if i > 0 and rows[i][j] == rows[i - 1][j] + 1:
            columns.append((i - 1, None))
            i -= 1
            continue
        if j > 0 and rows[i][j] == rows[i][j - 1] + 1:
            columns.append((None, j - 1))
            j -= 1
            continue
        # Defensive fallback for an unexpected matrix state.
        if i > 0:
            columns.append((i - 1, None))
            i -= 1
        else:
            columns.append((None, j - 1))
            j -= 1
    columns.reverse()
    return columns


def _align_fallback(a: Sequence[str], b: Sequence[str]) -> List[Column]:
    """Deterministic non-minimal alignment for very large inputs.

    Uses difflib.SequenceMatcher, which is deterministic for a given input.
    Billing never uses this path (edit_distance is exact); it only shapes the
    human-readable diff/inspection fragments of very large documents.
    """
    import difflib

    matcher = difflib.SequenceMatcher(a=list(a), b=list(b), autojunk=False)
    columns: List[Column] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                columns.append((i1 + offset, j1 + offset))
        elif tag == "replace":
            pair_len = min(i2 - i1, j2 - j1)
            for offset in range(pair_len):
                columns.append((i1 + offset, j1 + offset))
            for idx in range(i1 + pair_len, i2):
                columns.append((idx, None))
            for idx in range(j1 + pair_len, j2):
                columns.append((None, idx))
        elif tag == "delete":
            for idx in range(i1, i2):
                columns.append((idx, None))
        elif tag == "insert":
            for idx in range(j1, j2):
                columns.append((None, idx))
    return columns


def alignment_columns(parent: Any, child: Any) -> List[Column]:
    """Deterministic alignment columns between two visible texts.

    A column carries the parent and/or child unit index.  ``(p, c)`` is an
    equal/substituted pair, ``(p, None)`` a deletion and ``(None, c)`` an
    insertion.  Order is monotonic on both sides.
    """
    a = visible_units(parent)
    b = visible_units(child)
    if a == b:
        return [(i, i) for i in range(len(a))]
    if len(a) * len(b) > MAX_ALIGN_CELLS:
        return _align_fallback(a, b)
    return _align_dp(a, b)


def _canonical_digest(payload: Any) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def diff_summary(parent: Any, child: Any) -> Dict[str, Any]:
    """Stable visible-diff summary (no full text copies, no hidden extras).

    Change spans are expressed in parent/child *visible unit* indexes.  The
    returned object is deterministic for the same normalized inputs and is
    stored with each mutation version as its patch trace.
    """
    a = visible_units(parent)
    b = visible_units(child)
    exact = edit_distance(parent, child)
    if a == b:
        return {
            "edit_units": 0,
            "distance": 0,
            "op_units": 0,
            "exact": True,
            "insert": 0,
            "delete": 0,
            "replace": 0,
            "equal": len(a),
            "parent_units": len(a),
            "child_units": len(b),
            "changes": [],
            "changes_truncated": False,
            "digest": _canonical_digest({"changes": [], "edit_units": 0}),
        }
    columns = alignment_columns(parent, child)
    counts = {"insert": 0, "delete": 0, "replace": 0, "equal": 0}
    changes: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    max_changes = 128
    for p_idx, c_idx in columns:
        if p_idx is not None and c_idx is not None:
            kind = "equal" if a[p_idx] == b[c_idx] else "replace"
        elif p_idx is not None:
            kind = "delete"
        else:
            kind = "insert"
        counts[kind] += 1
        if kind == "equal":
            if current is not None:
                changes.append(current)
                current = None
            continue
        if current is not None and current["type"] == kind:
            if p_idx is not None:
                current["parent"][1] = p_idx + 1
            if c_idx is not None:
                current["child"][1] = c_idx + 1
            continue
        if current is not None:
            changes.append(current)
        current = {
            "type": kind,
            "parent": [p_idx, p_idx + 1] if p_idx is not None else None,
            "child": [c_idx, c_idx + 1] if c_idx is not None else None,
        }
    if current is not None:
        changes.append(current)
    op_units = counts["insert"] + counts["delete"] + counts["replace"]
    truncated = len(changes) > max_changes
    kept = changes[:max_changes]
    digest = _canonical_digest(
        {"changes": kept, "edit_units": exact, "op_units": op_units, "truncated": truncated}
    )
    return {
        "edit_units": exact,
        "distance": exact,
        "op_units": op_units,
        "exact": op_units == exact,
        "insert": counts["insert"],
        "delete": counts["delete"],
        "replace": counts["replace"],
        "equal": counts["equal"],
        "parent_units": len(a),
        "child_units": len(b),
        "changes": kept,
        "changes_truncated": truncated,
        "digest": digest,
    }


@dataclass
class _Token:
    """A changed alignment column selected for inspection output."""

    kind: str
    parent_idx: Optional[int]
    child_idx: Optional[int]
    child_pos: int  # number of child units before this column (for deletions)


def _tokens_in_span(
    columns: Sequence[Column],
    parent_units: Sequence[str],
    child_units: Sequence[str],
    span: Tuple[int, int],
) -> List[_Token]:
    """Changed columns whose child side falls inside ``span``.

    Equal columns are skipped: current visible text is returned separately as
    context, and the hidden side must not leak unchanged text just because it
    happens to sit between two paid changes.  Pure deletions are anchored at
    the seam between visible units; a deletion exactly at the tail of the text
    is included when the window reaches the end.
    """
    start, end = span
    tokens: List[_Token] = []
    child_pos = 0
    child_len = len(child_units)
    for p_idx, c_idx in columns:
        if c_idx is not None:
            in_span = start <= c_idx < end
            cpos = child_pos
            child_pos += 1
        else:
            in_span = start <= child_pos < end or (child_pos == end == child_len)
            cpos = child_pos
        if not in_span:
            continue
        if p_idx is not None and c_idx is not None:
            if parent_units[p_idx] == child_units[c_idx]:
                continue
            tokens.append(_Token("replace", p_idx, c_idx, cpos))
        elif p_idx is not None:
            tokens.append(_Token("delete", p_idx, None, cpos))
        else:
            tokens.append(_Token("insert", None, c_idx, cpos))
    return tokens


def _map_child_span_to_parent(
    columns: Sequence[Column], span: Tuple[int, int], parent_len: int, child_len: int
) -> Tuple[int, int]:
    """Map a child-side unit span to the covering parent-side unit span.

    Used to walk a requested window down the version chain.  The mapped span
    includes boundary deletions and is expanded by one unit on each side so
    seam edits remain visible; callers still cap how many hidden units may be
    revealed.  Hidden lengths are never returned to the caller.
    """
    start, end = span
    child_pos = 0
    parent_before_start = 0
    parent_up_to_end = 0
    parent_indices: List[int] = []
    for p_idx, c_idx in columns:
        if c_idx is not None:
            if p_idx is not None:
                if c_idx < start:
                    parent_before_start += 1
                if c_idx < end:
                    parent_up_to_end += 1
                if start <= c_idx < end:
                    parent_indices.append(p_idx)
            child_pos += 1
        else:
            if p_idx is not None:
                if child_pos < start:
                    parent_before_start += 1
                if child_pos < end:
                    parent_up_to_end += 1
                if child_pos == end == child_len or start <= child_pos < end:
                    parent_indices.append(p_idx)
    if parent_indices:
        p0 = min(parent_indices) - 1
        p1 = max(parent_indices) + 2
    else:
        p0 = parent_before_start - 1
        p1 = parent_up_to_end + 1
    p0 = max(0, min(p0, parent_len))
    p1 = max(p0, min(p1, parent_len))
    return p0, p1


def _fragments_from_tokens(
    tokens: Sequence[_Token],
    parent_units: Sequence[str],
    child_units: Sequence[str],
    *,
    window_length: int,
    child_hidden: bool,
    parent_hidden: bool = True,
    child_index_offset: int = 0,
    include_current_range: bool = True,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Merge selected changed columns into capped fragments.

    ``child_hidden`` means the child-side ("after") tokens of this layer are
    not readable by the caller; their total revealed count is capped at
    ``window_length`` so one inspection cannot dump a hidden version.  The
    parent side ("before") is hidden too (for every layer: layer 1's parent is
    the hidden previous version) and gets the same cap.  For layer 1 the
    current side is the caller's visible text, so its `current_range` is
    included.
    """
    fragments: List[Dict[str, Any]] = []
    before_budget = int(window_length) if parent_hidden else len(parent_units) + len(child_units) + 1
    after_budget = int(window_length) if child_hidden else len(child_units) + 1
    truncated = False
    current: Optional[Dict[str, Any]] = None

    def flush() -> None:
        nonlocal current
        if current is not None:
            fragments.append(current)
            current = None

    for token in tokens:
        take_before = token.parent_idx is not None
        take_after = token.child_idx is not None
        if take_before and before_budget <= 0:
            truncated = True
            take_before = False
        if take_after and child_hidden and after_budget <= 0:
            truncated = True
            take_after = False
        if not take_before and not take_after:
            truncated = True
            continue
        kind = token.kind
        if kind == "replace" and not (take_before and take_after):
            kind = "insert" if take_after else "delete"
        before_text = parent_units[token.parent_idx] if take_before and token.parent_idx is not None else ""
        after_text = child_units[token.child_idx] if take_after and token.child_idx is not None else ""
        if take_before:
            before_budget -= 1
        if take_after and child_hidden:
            after_budget -= 1
        if current is not None and current["type"] == kind:
            current["before"] += before_text
            current["after"] += after_text
            if include_current_range and token.child_idx is not None and "current_range" in current:
                current["current_range"][1] = token.child_idx + child_index_offset + 1
            continue
        flush()
        fragment: Dict[str, Any] = {"type": kind, "before": before_text, "after": after_text}
        if include_current_range:
            if token.child_idx is not None:
                fragment["current_range"] = [
                    token.child_idx + child_index_offset,
                    token.child_idx + child_index_offset + 1,
                ]
            else:
                fragment["current_range"] = [
                    token.child_pos + child_index_offset,
                    token.child_pos + child_index_offset,
                ]
        current = fragment
    flush()
    return fragments, truncated


def inspect_layer(
    versions: Sequence[Any],
    layer: int,
    window_start: int,
    window_length: int,
    *,
    max_window_units: int = 32,
    cap_hidden: bool = True,
) -> Dict[str, Any]:
    """Return the authorised local patch difference for one layer/window.

    ``versions`` is the raw text chain from the root version to the version
    the caller currently holds (length = current depth + 1).  ``layer`` is
    1-based: layer 1 compares the current version with its parent, layer 2 the
    parent with the grandparent, and so on.  The window is selected on the
    *current* visible text.  Only changed fragments at the requested layer are
    returned; lower (earlier) layers are never included, and hidden fragments
    are capped by the window budget.
    """
    if not versions:
        raise PatchValidationError("no version chain")
    current_units = visible_units(versions[-1])
    depth = len(versions) - 1
    try:
        layer_i = int(layer)
    except (TypeError, ValueError) as exc:
        raise PatchValidationError("invalid layer") from exc
    if layer_i < 1 or layer_i > depth:
        raise PatchValidationError("layer out of range")
    try:
        start_i = int(window_start)
        length_i = int(window_length)
    except (TypeError, ValueError) as exc:
        raise PatchValidationError("invalid inspection window") from exc
    if start_i < 0 or length_i < 1:
        raise PatchValidationError("invalid inspection window")
    if length_i > int(max_window_units):
        raise PatchValidationError("inspection window exceeds maximum length")
    if start_i >= len(current_units):
        raise PatchValidationError("inspection window outside visible text")
    end_i = min(len(current_units), start_i + length_i)
    actual_length = end_i - start_i
    window_text = "".join(current_units[start_i:end_i])

    all_units = [visible_units(v) for v in versions]
    current_depth = depth
    child_depth = current_depth - layer_i + 1  # depth of the patch's child version
    parent_depth = child_depth - 1
    span: Tuple[int, int] = (start_i, end_i)
    mapping_truncated = False
    # Walk the requested window down the chain to the layer's child side.
    for k in range(current_depth, child_depth, -1):
        cols = alignment_columns(versions[k - 1], versions[k])
        span = _map_child_span_to_parent(cols, span, len(all_units[k - 1]), len(all_units[k]))
    parent_units = all_units[parent_depth]
    child_units = all_units[child_depth]
    # ``cap_hidden=False`` is used only when the caller may lawfully read both
    # sides (free direct comparison); otherwise hidden sides are redacted and
    # capped by the window budget.
    child_hidden = child_depth != current_depth and cap_hidden
    parent_hidden = cap_hidden
    if child_hidden:
        if span[0] >= len(child_units):
            span = (max(0, len(child_units) - 1), len(child_units))
        compare_span = span
    else:
        compare_span = (start_i, end_i)
    cols = alignment_columns(versions[parent_depth], versions[child_depth])
    tokens = _tokens_in_span(cols, parent_units, child_units, compare_span)
    fragments, truncated = _fragments_from_tokens(
        tokens,
        parent_units,
        child_units,
        window_length=actual_length,
        child_hidden=child_hidden,
        parent_hidden=parent_hidden,
        child_index_offset=0,
        include_current_range=not child_hidden,
    )
    result: Dict[str, Any] = {
        "layer": layer_i,
        "depth": current_depth,
        "layer_child_depth": child_depth,
        "layer_parent_depth": parent_depth,
        "has_earlier_layer": layer_i < current_depth,
        "has_later_layer": layer_i > 1,
        "window": {"start": start_i, "length": actual_length},
        "window_text": window_text,
        "changed": bool(fragments),
        "differences": fragments,
        "truncated": bool(truncated or mapping_truncated),
    }
    result["digest"] = _canonical_digest(
        {
            "layer": layer_i,
            "depth": current_depth,
            "window": result["window"],
            "window_text": window_text,
            "differences": fragments,
        }
    )
    return result


def diff_details(parent: Any, child: Any) -> Dict[str, Any]:
    """Full readable diff used when the caller may read both versions for free."""
    a = visible_units(parent)
    b = visible_units(child)
    cols = alignment_columns(parent, child)
    tokens = _tokens_in_span(cols, a, b, (0, len(b)))
    fragments, truncated = _fragments_from_tokens(
        tokens,
        a,
        b,
        window_length=max(len(a), len(b), 1),
        child_hidden=False,
        parent_hidden=False,
    )
    summary = diff_summary(parent, child)
    return {
        "changed": bool(fragments),
        "differences": fragments,
        "truncated": bool(truncated),
        "window": {"start": 0, "length": len(b)},
        "window_text": "".join(b),
        "summary": summary,
        "digest": _canonical_digest(
            {"differences": fragments, "window_text": "".join(b), "summary": summary["digest"]}
        ),
    }
