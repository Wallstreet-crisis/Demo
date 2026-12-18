"""Author-visible claims attached to an intelligence version.

A visible claim is the author's *public* statement about the material (design
21 section 3.2): subject, direction/scope, timeframe and a short summary.  It
is stored append-only per version and is always shown to readers; robots only
ever see this visible claim plus the visible text, never a hidden truth
payload.  Unknown/hidden-looking fields are rejected so that a client cannot
smuggle controller parameters through the claim channel.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple


__all__ = [
    "ClaimValidationError",
    "CLAIM_FIELDS",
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
    labels = {"UP": "看涨", "DOWN": "看跌", "STABLE": "持平"}
    return "；".join(f"{symbol} {labels.get(direction, direction)}" for symbol, direction in map_value.items())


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
        for raw_symbol, raw_direction in raw_map.items():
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
        if claim.get("impact_map"):
            claim_text = "作者主张：" + _direction_labels(claim["impact_map"])
        elif claim.get("direction"):
            label = {"UP": "看涨", "DOWN": "看跌", "STABLE": "持平"}[claim["direction"]]
            subject = claim.get("subject") or "该材料"
            claim_text = f"作者主张：{subject} {label}"
        else:
            parts: List[str] = []
            if claim.get("subject"):
                parts.append(str(claim["subject"]))
            if claim.get("timeframe"):
                parts.append(str(claim["timeframe"]))
            if claim.get("scope"):
                parts.append(str(claim["scope"]))
            claim_text = "作者主张：" + "，".join(parts) if parts else ""
    claim["claim_text"] = claim_text
    canonical = json.dumps(claim, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {"claim": claim, "claim_text": claim_text, "claim_digest": digest}


def claim_from_stored(stored: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Unpack a stored claim row (``news_mutation.get_claim``) for readers."""
    if not stored:
        return None, ""
    claim = stored.get("claim") if isinstance(stored.get("claim"), dict) else {}
    text = str(stored.get("claim_text") or claim.get("claim_text") or "")
    return (claim or None), text
