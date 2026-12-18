"""Author-visible claims attached to an intelligence version.

A visible claim is the author's *public* statement about the material (design
21 section 3.2): subject, direction/scope, timeframe and a short summary.  It
is stored append-only per version and is always shown to readers; robots only
ever see this visible claim plus the visible text, never a hidden truth
payload.  Unknown/hidden-looking fields are rejected so that a client cannot
smuggle controller parameters through the claim channel.

Readers see two separate things:

* ``claim_text`` - the author's short summary.  When the author does not write
  one, it is derived deterministically from the structured fields
  (``default_claim_text``) so readers never have to parse the structured data.
* ``claim_panel_text`` - a fixed-format panel rendered from every structured
  field in the claim.  It is rendered next to the summary and can never be
  hidden or overridden by a custom ``claim_text``.

Claim-panel billing (design 21 section 10 and design 22 line 51)
----------------------------------------------------------------
Structured claim edits are visible edits and therefore enter the same
cumulative per-player, per-source-file pricing as body edits.  The claim
panel's visible edit units are deterministic:

* every changed ``impact_map`` entry (symbol added/removed, or its direction
  changed) is **1 unit**;
* a changed top-level ``direction`` field is **1 unit**;
* a changed ``confidence`` / ``intensity`` / ``market_bias`` / ``ttl_seconds``
  scalar is **1 unit** each (they are author self-reports, visible only);
* free-text fields (``subject``, ``timeframe``, ``scope``) are billed by their
  visible grapheme edit distance, like body text;
* an author-written summary that differs from ``default_claim_text`` is
  billed by its visible grapheme edit distance; an auto-derived summary is
  never billed because it is derived from already-billed structured fields.

The direction waiver is the one deliberate double-charge exception.  When the body
text edit already changes the visible direction (polarity sign flip) and both
the parent and child structured directions for a symbol are consistent with
their respective body-text polarity, that direction atom's **1 unit is
waived**.  Adding/removing a symbol, changing subject/timeframe/scope,
changing a scalar self-report, or writing a custom summary is never waived.
The waiver is computed in ``claim_billing`` from the same deterministic
``visible_text_polarity`` used by readers; a punctuation-only edit cannot flip
polarity, so the "same text, opposite impact_map" exploit pays the full
claim units.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from ifrontier.services.news_patch import edit_distance


__all__ = [
    "ClaimValidationError",
    "CLAIM_FIELDS",
    "CLAIM_PANEL_HEADER",
    "DIRECTION_LABELS",
    "claim_billing",
    "claim_change_view",
    "claim_digest",
    "claim_edit_units",
    "claim_panel_text",
    "default_claim_text",
    "normalize_visible_claim",
    "normalize_direction",
]


class ClaimValidationError(ValueError):
    """Invalid visible-claim input (safe to return to the caller)."""


CLAIM_FIELDS = frozenset(
    {
        "direction",
        "impact_map",
        "claim_text",
        "subject",
        "timeframe",
        "scope",
        "confidence",
        "intensity",
        "market_bias",
        "ttl_seconds",
    }
)

_DIRECTION_ALIASES = {
    "UP": "UP",
    "BULL": "UP",
    "BULLISH": "UP",
    "BUY": "UP",
    "RISING": "UP",
    "涨": "UP",
    "看涨": "UP",
    "DOWN": "DOWN",
    "BEAR": "DOWN",
    "BEARISH": "DOWN",
    "SELL": "DOWN",
    "FALLING": "DOWN",
    "跌": "DOWN",
    "看跌": "DOWN",
    "STABLE": "STABLE",
    "NEUTRAL": "STABLE",
    "HOLD": "STABLE",
    "FLAT": "STABLE",
    "平": "STABLE",
    "持平": "STABLE",
}

DIRECTION_LABELS = {"UP": "看涨", "DOWN": "看跌", "STABLE": "持平"}
CLAIM_PANEL_HEADER = "【结构化主张】"
_TEXT_FIELDS = (("subject", "主体"), ("timeframe", "时点"), ("scope", "范围"))
_SCALAR_FIELDS = (
    ("confidence", "置信度（作者自述）"),
    ("intensity", "强度（作者自述，不决定系统强度）"),
    ("market_bias", "市场倾向（作者自述，不决定系统强度）"),
    ("ttl_seconds", "时效（作者自述，不决定系统时效）"),
)


def normalize_direction(value: Any) -> Optional[str]:
    """Return UP/DOWN/STABLE for a public claim direction (or None)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 0.2:
            return "UP"
        if number < -0.2:
            return "DOWN"
        return "STABLE"
    text = str(value).strip().upper()
    if not text:
        return None
    return _DIRECTION_ALIASES.get(text)


def _bounded_number(value: Any, *, name: str, low: float, high: float) -> float:
    if isinstance(value, bool):
        raise ClaimValidationError(f"invalid {name}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ClaimValidationError(f"invalid {name}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ClaimValidationError(f"invalid {name}")
    if number < low or number > high:
        raise ClaimValidationError(f"{name} out of range")
    return number


def _bounded_text(value: Any, *, name: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)):
        raise ClaimValidationError(f"invalid {name}")
    text = str(value).strip()
    if len(text) > limit:
        raise ClaimValidationError(f"{name} too long")
    return text


def _direction_labels(map_value: Dict[str, str]) -> str:
    return "；".join(
        f"{symbol} {DIRECTION_LABELS.get(direction, direction)}"
        for symbol, direction in map_value.items()
    )


def _direction_label(direction: str) -> str:
    return f"{DIRECTION_LABELS.get(direction, direction)} ({direction})"


def default_claim_text(claim: Optional[Dict[str, Any]]) -> str:
    """The summary readers get when the author did not write their own.

    Deterministic from the structured fields only.  A stored ``claim_text``
    equal to this value is treated as derived (not separately billed).
    """
    if not isinstance(claim, dict) or not claim:
        return ""
    impact_map = claim.get("impact_map") if isinstance(claim.get("impact_map"), dict) else {}
    if impact_map:
        return "作者主张：" + _direction_labels(impact_map)
    direction = normalize_direction(claim.get("direction")) if claim.get("direction") is not None else None
    if direction:
        subject = str(claim.get("subject") or "").strip() or "该材料"
        return f"作者主张：{subject} {DIRECTION_LABELS.get(direction, direction)}"
    parts: List[str] = []
    for field in ("subject", "timeframe", "scope"):
        value = str(claim.get(field) or "").strip()
        if value:
            parts.append(value)
    return "作者主张：" + "，".join(parts) if parts else ""


def claim_panel_text(claim: Optional[Dict[str, Any]]) -> str:
    """Fixed, reader-visible rendering of every structured claim field.

    Deliberately independent of ``claim_text``: a custom summary can never
    hide, reorder or override this panel.  Returns ``""`` when the claim has no
    structured fields (e.g. only a free-text summary).
    """
    if not isinstance(claim, dict) or not claim:
        return ""
    lines: List[str] = []
    direction = normalize_direction(claim.get("direction")) if claim.get("direction") is not None else None
    if direction:
        lines.append("方向：" + _direction_label(direction))
    impact_map = claim.get("impact_map") if isinstance(claim.get("impact_map"), dict) else {}
    if impact_map:
        entries: List[str] = []
        for symbol in sorted(impact_map):
            mapped = normalize_direction(impact_map[symbol])
            if mapped:
                entries.append(f"{symbol} {_direction_label(mapped)}")
        if entries:
            lines.append("标的：" + "；".join(entries))
    for field, label in _TEXT_FIELDS:
        value = str(claim.get(field) or "").strip()
        if value:
            lines.append(f"{label}：{value}")
    if claim.get("confidence") is not None:
        try:
            lines.append(f"置信度（作者自述）：{float(claim['confidence']):.2f}")
        except (TypeError, ValueError):
            pass
    for field, label in _SCALAR_FIELDS[1:]:
        value = claim.get(field)
        if value is None:
            continue
        try:
            if field == "ttl_seconds":
                lines.append(f"{label}：{int(value)} 秒")
            else:
                lines.append(f"{label}：{float(value):.2f}")
        except (TypeError, ValueError):
            continue
    if not lines:
        return ""
    return CLAIM_PANEL_HEADER + "\n" + "\n".join(lines)


def claim_digest(claim: Optional[Dict[str, Any]]) -> str:
    """Canonical digest of a stored/normalised structured claim."""
    if not isinstance(claim, dict) or not claim:
        return ""
    canonical = json.dumps(claim, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_visible_claim(value: Any) -> Optional[Dict[str, Any]]:
    """Validate/normalise a visible claim.

    Returns ``None`` when the claim is absent/empty; otherwise a dict with
    ``claim`` (canonical structured fields), ``claim_text`` (reader-facing
    summary) and ``claim_digest`` (stable binding for quotes).
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ClaimValidationError("visible_claim must be an object")
    if not value:
        return None
    unknown = sorted(str(key) for key in value if key not in CLAIM_FIELDS)
    if unknown:
        raise ClaimValidationError("unsupported visible claim field: " + ", ".join(unknown))
    claim: Dict[str, Any] = {}
    direction = normalize_direction(value.get("direction"))
    if "direction" in value and value.get("direction") is not None and direction is None:
        raise ClaimValidationError("invalid direction")
    if direction:
        claim["direction"] = direction
    if "impact_map" in value and value.get("impact_map") is not None:
        raw_map = value.get("impact_map")
        if not isinstance(raw_map, dict):
            raise ClaimValidationError("invalid impact_map")
        if len(raw_map) > 32:
            raise ClaimValidationError("impact_map too large")
        impact_map: Dict[str, str] = {}
        # Canonical symbol order makes the panel, the auto summary and the
        # quote digest independent of client JSON insertion order.
        for raw_symbol in sorted(raw_map, key=lambda key: str(key or "").strip().upper()):
            raw_direction = raw_map[raw_symbol]
            symbol = str(raw_symbol or "").strip().upper()
            if not symbol or len(symbol) > 32:
                raise ClaimValidationError("invalid impact_map symbol")
            mapped = normalize_direction(raw_direction)
            if mapped is None:
                raise ClaimValidationError("invalid impact_map direction")
            impact_map[symbol] = mapped
        if impact_map:
            claim["impact_map"] = impact_map
    for field, limit in (("subject", 160), ("timeframe", 80), ("scope", 160)):
        if field in value and value.get(field) is not None:
            text = _bounded_text(value.get(field), name=field, limit=limit)
            if text:
                claim[field] = text
    if "claim_text" in value and value.get("claim_text") is not None:
        text = _bounded_text(value.get("claim_text"), name="claim_text", limit=600)
        if text:
            claim["claim_text"] = text
    if "confidence" in value and value.get("confidence") is not None:
        claim["confidence"] = _bounded_number(value.get("confidence"), name="confidence", low=0.0, high=1.0)
    if "intensity" in value and value.get("intensity") is not None:
        claim["intensity"] = _bounded_number(value.get("intensity"), name="intensity", low=0.0, high=1.0)
    if "market_bias" in value and value.get("market_bias") is not None:
        claim["market_bias"] = _bounded_number(value.get("market_bias"), name="market_bias", low=-1.0, high=1.0)
    if "ttl_seconds" in value and value.get("ttl_seconds") is not None:
        raw_ttl = value.get("ttl_seconds")
        if isinstance(raw_ttl, bool):
            raise ClaimValidationError("invalid ttl_seconds")
        try:
            ttl = int(raw_ttl)
        except (TypeError, ValueError) as exc:
            raise ClaimValidationError("invalid ttl_seconds") from exc
        if ttl < 30 or ttl > 7 * 24 * 3600:
            raise ClaimValidationError("ttl_seconds out of range")
        claim["ttl_seconds"] = ttl
    if not claim:
        return None
    claim_text = str(claim.get("claim_text") or "").strip()
    if not claim_text:
        claim_text = default_claim_text(claim)
    claim["claim_text"] = claim_text
    return {
        "claim": claim,
        "claim_text": claim_text,
        "claim_digest": claim_digest(claim),
        "claim_panel": claim_panel_text(claim),
    }


def claim_from_stored(stored: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Unpack a stored claim row (``news_mutation.get_claim``) for readers."""
    if not stored:
        return None, ""
    claim = stored.get("claim") if isinstance(stored.get("claim"), dict) else {}
    text = str(stored.get("claim_text") or claim.get("claim_text") or "")
    return (claim or None), text


# ---------------------------------------------------------------------------
# Claim-panel visible edit units and direction-waiver billing
# ---------------------------------------------------------------------------


def _claim_dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _normalized_impact_map(claim: Dict[str, Any]) -> Dict[str, str]:
    raw = claim.get("impact_map") if isinstance(claim.get("impact_map"), dict) else {}
    out: Dict[str, str] = {}
    for raw_symbol, raw_direction in raw.items():
        symbol = str(raw_symbol or "").strip().upper()
        direction = normalize_direction(raw_direction)
        if symbol and direction:
            out[symbol] = direction
    return out


def _normalized_claim_direction(claim: Dict[str, Any]) -> Optional[str]:
    if claim.get("direction") is None:
        return None
    return normalize_direction(claim.get("direction"))


def _custom_summary(claim: Dict[str, Any]) -> str:
    """Author-written summary, or "" when the summary is auto-derived."""
    text = str(claim.get("claim_text") or "").strip()
    if not text:
        return ""
    if text == default_claim_text(claim):
        return ""
    return text


def claim_edit_units(
    parent_claim: Optional[Dict[str, Any]], child_claim: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Raw visible claim-panel edit units before the direction waiver.

    See the module docstring for the exact unit rule.  Deterministic for the
    same two (stored/normalised) claims; independent of JSON key order.
    """
    parent = _claim_dict(parent_claim)
    child = _claim_dict(child_claim)
    atoms: List[Dict[str, Any]] = []
    direction_changes: List[Dict[str, Any]] = []

    # 1. impact_map: one unit per changed symbol entry (add / remove / redirect).
    parent_map = _normalized_impact_map(parent)
    child_map = _normalized_impact_map(child)
    impact_map_units = 0
    for symbol in sorted(set(parent_map) | set(child_map)):
        before = parent_map.get(symbol)
        after = child_map.get(symbol)
        if before == after:
            continue
        impact_map_units += 1
        if before and after:
            kind = "direction_change"
        elif after:
            kind = "entry_add"
        else:
            kind = "entry_remove"
        atom = {
            "field": "impact_map",
            "symbol": symbol,
            "kind": kind,
            "before": before,
            "after": after,
            "units": 1,
        }
        atoms.append(atom)
        if kind == "direction_change":
            direction_changes.append(atom)

    # 2. top-level direction field.
    parent_direction = _normalized_claim_direction(parent)
    child_direction = _normalized_claim_direction(child)
    direction_units = 0
    if parent_direction != child_direction:
        direction_units = 1
        if parent_direction and child_direction:
            kind = "direction_change"
        elif child_direction:
            kind = "entry_add"
        else:
            kind = "entry_remove"
        atom = {
            "field": "direction",
            "symbol": None,
            "kind": kind,
            "before": parent_direction,
            "after": child_direction,
            "units": 1,
        }
        atoms.append(atom)
        if kind == "direction_change":
            direction_changes.append(atom)

    # 3. free-text fields: visible grapheme edit distance, like body text.
    text_field_units = 0
    for field in ("subject", "timeframe", "scope"):
        before = str(parent.get(field) or "")
        after = str(child.get(field) or "")
        if before == after:
            continue
        units = edit_distance(before, after)
        if units <= 0:
            continue
        text_field_units += units
        atoms.append(
            {
                "field": field,
                "symbol": None,
                "kind": "text_field",
                "before": before,
                "after": after,
                "units": units,
            }
        )

    # 4. bounded scalar self-reports: one unit each when changed.
    scalar_field_units = 0
    for field in ("confidence", "intensity", "market_bias", "ttl_seconds"):
        before = parent.get(field)
        after = child.get(field)
        if before == after:
            continue
        scalar_field_units += 1
        atoms.append(
            {
                "field": field,
                "symbol": None,
                "kind": "scalar_field",
                "before": before,
                "after": after,
                "units": 1,
            }
        )

    # 5. an author-written summary pays its own visible grapheme edits; the
    #    auto-derived summary is free because it is derived from the atoms
    #    above (no double charge for the same auto-extracted direction).
    parent_summary = _custom_summary(parent)
    child_summary = _custom_summary(child)
    custom_summary_units = 0
    if parent_summary != child_summary:
        units = edit_distance(parent_summary, child_summary)
        if units > 0:
            custom_summary_units = units
            atoms.append(
                {
                    "field": "claim_text",
                    "symbol": None,
                    "kind": "custom_summary",
                    "before": parent_summary,
                    "after": child_summary,
                    "units": units,
                }
            )

    units = (
        impact_map_units
        + direction_units
        + text_field_units
        + scalar_field_units
        + custom_summary_units
    )
    return {
        "units": units,
        "impact_map_units": impact_map_units,
        "direction_field_units": direction_units,
        "direction_change_units": sum(int(atom["units"]) for atom in direction_changes),
        "text_field_units": text_field_units,
        "scalar_field_units": scalar_field_units,
        "custom_summary_units": custom_summary_units,
        "direction_changes": direction_changes,
        "atoms": atoms,
    }


def _direction_consistent(direction: Optional[str], text_polarity: float) -> bool:
    """Whether a structured direction agrees with the visible body polarity."""
    score = {"UP": 1.0, "DOWN": -1.0}.get(str(direction or "").upper(), 0.0)
    if score == 0.0:
        return False
    return float(text_polarity) * score > 0.15


def claim_billing(
    parent_claim: Optional[Dict[str, Any]],
    child_claim: Optional[Dict[str, Any]],
    *,
    parent_text_polarity: float = 0.0,
    child_text_polarity: float = 0.0,
    text_edit_units: int = 0,
) -> Dict[str, Any]:
    """Chargeable claim units with the deterministic direction waiver.

    A direction atom (``impact_map`` symbol redirect or top-level ``direction``
    change, both sides present) is waived **only** when all of the following
    hold:

    1. the body text actually changed (``text_edit_units > 0``);
    2. the parent and child body-text polarities have opposite signs (the
       visible text edit expresses a direction change, not a punctuation tweak);
    3. the parent structured direction agrees in sign with the parent body
       polarity and the child structured direction agrees in sign with the
       child body polarity (``STABLE`` never qualifies).

    Every other claim edit (symbol add/remove, direction self-report, free-text
    field, custom summary) is always charged.  The waiver is capped at the
    number of changed direction atoms.
    """
    raw = claim_edit_units(parent_claim, child_claim)
    parent_polarity = float(parent_text_polarity or 0.0)
    child_polarity = float(child_text_polarity or 0.0)
    waived = 0
    sign_flipped = (
        int(text_edit_units) > 0
        and abs(parent_polarity) > 0.15
        and abs(child_polarity) > 0.15
        and parent_polarity * child_polarity < 0
    )
    if sign_flipped:
        for atom in raw["direction_changes"]:
            if _direction_consistent(atom["before"], parent_polarity) and _direction_consistent(
                atom["after"], child_polarity
            ):
                waived += 1
    waived = min(waived, int(raw["direction_change_units"]))
    charged = int(raw["units"]) - waived
    total = int(text_edit_units) + charged
    return {
        **raw,
        "waived_units": waived,
        "charged_units": charged,
        "text_edit_units": int(text_edit_units),
        "total_edit_units": total,
        "parent_text_polarity": parent_polarity,
        "child_text_polarity": child_polarity,
    }


def claim_change_view(
    parent_claim: Optional[Dict[str, Any]],
    child_claim: Optional[Dict[str, Any]],
    *,
    parent_text_polarity: float = 0.0,
    child_text_polarity: float = 0.0,
    text_edit_units: int = 0,
    hidden: bool = False,
) -> Dict[str, Any]:
    """Reader-facing claim change metadata for one readable version layer.

    ``hidden=True`` returns only ``{"hidden": True}`` so callers never leak a
    parent claim the actor may not read.
    """
    if hidden:
        return {"hidden": True}
    parent = _claim_dict(parent_claim)
    child = _claim_dict(child_claim)
    billing = claim_billing(
        parent,
        child,
        parent_text_polarity=parent_text_polarity,
        child_text_polarity=child_text_polarity,
        text_edit_units=text_edit_units,
    )
    return {
        "hidden": False,
        "changed": bool(billing["units"] > 0),
        "units": int(billing["units"]),
        "waived_units": int(billing["waived_units"]),
        "charged_units": int(billing["charged_units"]),
        "text_edit_units": int(text_edit_units),
        "total_edit_units": int(billing["total_edit_units"]),
        "before_panel": claim_panel_text(parent),
        "after_panel": claim_panel_text(child),
        "before_claim_text": str(parent.get("claim_text") or ""),
        "after_claim_text": str(child.get("claim_text") or ""),
        "direction_changes": [
            {"symbol": atom.get("symbol"), "before": atom["before"], "after": atom["after"]}
            for atom in billing["direction_changes"]
        ],
        "atoms": billing["atoms"],
    }
