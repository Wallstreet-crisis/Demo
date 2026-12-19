"""Player-facing intelligence mutation, cumulative billing and paid patch inspection.

See the module docstring in ``news_mutation_pricing`` for the billing formula
and configuration.  This module owns the transactional service: quotes bound
to content + cumulative progress + expiry, atomic charge/version/progress
writes, paid local layer inspection, and authorised publication on a card.

The low-level ``NewsService.mutate_variant`` / ``emit_variant`` helpers remain
for trusted internal callers; all player routes must come through here so
permissions and billing cannot be bypassed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.infra.sqlite.db import get_connection, transaction
from ifrontier.infra.sqlite.ledger import spend_cash
from ifrontier.services import news_patch
from ifrontier.services.news_intelligence import visible_text_polarity
from ifrontier.services.news import NewsService
from ifrontier.services.news_mutation_claims import (
    claim_billing,
    claim_change_view,
    claim_digest as claim_content_digest,
    claim_panel_text,
)
from ifrontier.services.news_mutation_core import (
    InspectionOutcome,
    MutationOutcome,
    _actor,
    _can_issue_on_card,
    _card_row,
    _chain_rows,
    _claim_parts,
    _normalize_claim_for_write,
    _player_key,
    _variant_row,
    can_read_variant,
)
from ifrontier.services.news_mutation_pricing import (
    INSPECTION_OP,
    MUTATION_OP,
    NewsMutationError,
    PricingPolicy,
    _check_budget,
    _cost_cash,
    _ledger_cash,
    _expires_at,
    _GENERIC_PARENT_ERROR,
    _GENERIC_PRICING_STALE,
    _GENERIC_QUOTE_ERROR,
    _GENERIC_STALE_QUOTE,
    _GENERIC_VARIANT_ERROR,
    _iso,
    _max_text_units,
    _max_window_units,
    _now_dt,
    _parse_budget,
    _parse_iso,
    _pricing_for,
    checked_cost_cents,
    pricing_snapshot,
)
from ifrontier.services.news_mutation_views import (
    VersionViewsMixin,
    claim_change_between_rows,
)


@dataclass
class _BilledMutationOutcome(MutationOutcome):
    """``MutationOutcome`` plus the visible claim-layer billing trace.

    Kept here (rather than editing the lead-owned core dataclass) so the
    existing core contract stays untouched; it is still a ``MutationOutcome``.
    """

    claim_panel: str = ""
    text_edit_units: int = 0
    claim_edit_units: int = 0
    claim_waived_units: int = 0
    claim_charged_units: int = 0
    claim_change: Dict[str, Any] = field(default_factory=dict)

    def public(self) -> Dict[str, Any]:
        payload = super().public()
        payload.update(
            {
                "claim_panel": self.claim_panel,
                "text_edit_units": int(self.text_edit_units),
                "claim_edit_units": int(self.claim_edit_units),
                "claim_waived_units": int(self.claim_waived_units),
                "claim_charged_units": int(self.claim_charged_units),
                "claim_change": self.claim_change,
            }
        )
        return payload


@dataclass
class _BilledInspectionOutcome(InspectionOutcome):
    """``InspectionOutcome`` plus readable-layer claim-change metadata."""

    claim_change: Dict[str, Any] = field(default_factory=dict)
    status: str = "READY"
    ready_at: Optional[str] = None

    def public(self) -> Dict[str, Any]:
        payload = super().public()
        payload["claim_change"] = self.claim_change
        payload["status"] = self.status
        payload["ready_at"] = self.ready_at
        return payload


class NewsMutationService(VersionViewsMixin):
    def __init__(self, news_service: Optional[NewsService] = None) -> None:
        self._news = news_service or NewsService.__new__(NewsService)

    @staticmethod
    def _assert_quote_pricing(quote: Dict[str, Any], policy: PricingPolicy) -> None:
        """Reject a quote whose stored pricing snapshot differs from current.

        The snapshot includes the pricing version, op type, rates, limits and
        TTL, so any configuration change invalidates in-flight quotes instead
        of silently re-pricing or charging under a different schedule.
        """
        if str(quote.get("pricing_json") or "") != pricing_snapshot(policy):
            raise NewsMutationError(_GENERIC_PRICING_STALE, status_code=409, code="QUOTE_STALE")

    # -- mutation quote -----------------------------------------------------

    def _prepare_mutation_detail(
        self, *, actor: str, parent_variant_id: str, new_text: Any, visible_claim: Any
    ) -> Dict[str, Any]:
        """Validate one mutation and price its visible text + claim-panel edits.

        The body text and the structured claim panel are both visible, so both
        enter the same cumulative edit-unit count.  The only exception is the
        deterministic direction waiver in ``claim_billing``: when the body-text
        edit itself flips visible polarity and parent/child structured
        directions both agree with their respective body polarity, the
        direction atom's unit is not charged twice.  A claim-only edit is
        accepted when its claim-panel units are positive; an unchanged body and
        unchanged claim is rejected as ``NO_VISIBLE_CHANGE``.
        """
        parent = _variant_row(parent_variant_id)
        if parent is None or not parent.get("card_id") or not can_read_variant(actor, parent):
            raise NewsMutationError(_GENERIC_PARENT_ERROR, status_code=404, code="PARENT_NOT_ACCESSIBLE")
        source_id = str(parent["card_id"])
        parent_id = str(parent["variant_id"])
        parent_text = str(parent.get("text") or "")
        text = str(new_text if new_text is not None else "")
        max_text = _max_text_units()
        if len(parent_text) > max_text or len(text) > max_text:
            raise NewsMutationError("text too long for mutation", code="TEXT_TOO_LONG")
        max_units = _pricing_for(MUTATION_OP).max_units
        text_edit_units = news_patch.edit_distance(parent_text, text, max_units=max_units)
        if text_edit_units > max_units:
            raise NewsMutationError("edit exceeds maximum units", code="EDIT_TOO_LARGE")
        if text_edit_units <= 0:
            # Invisible formatting-only differences are not a visible text
            # edit; keep the parent's visible text byte-for-byte so an
            # accepted claim-only version cannot smuggle invisible body text.
            text_edit_units = 0
            text = parent_text
        claim, claim_text, claim_digest = _normalize_claim_for_write(visible_claim)
        parent_claim, _parent_claim_text, _parent_claim_digest = _claim_parts(parent_id)
        parent_polarity = visible_text_polarity(parent_text)
        child_polarity = visible_text_polarity(text)
        billing = claim_billing(
            parent_claim,
            claim,
            parent_text_polarity=parent_polarity,
            child_text_polarity=child_polarity,
            text_edit_units=text_edit_units,
        )
        edit_units = int(billing["total_edit_units"])
        if edit_units > max_units:
            raise NewsMutationError("edit exceeds maximum units", code="EDIT_TOO_LARGE")
        if edit_units <= 0:
            raise NewsMutationError("no visible change; no new version was created", code="NO_VISIBLE_CHANGE")
        claim_change = claim_change_view(
            parent_claim,
            claim,
            parent_text_polarity=parent_polarity,
            child_text_polarity=child_polarity,
            text_edit_units=text_edit_units,
        )
        return {
            "parent": parent,
            "parent_id": parent_id,
            "source_id": source_id,
            "parent_text": parent_text,
            "text": text,
            "text_edit_units": int(text_edit_units),
            "edit_units": int(edit_units),
            "claim": claim,
            "claim_text": claim_text,
            "claim_digest": claim_digest,
            "claim_panel": claim_panel_text(claim),
            "parent_claim": parent_claim,
            "claim_billing": billing,
            "claim_change": claim_change,
        }

    def _prepare_mutation(self, *, actor: str, parent_variant_id: str, new_text: Any, visible_claim: Any):
        """Backward-compatible tuple view used by the design-21 experiment.

        ``edit_units`` is now the **total** chargeable visible edit units
        (body text + claim panel after the direction waiver).
        """
        detail = self._prepare_mutation_detail(
            actor=actor,
            parent_variant_id=parent_variant_id,
            new_text=new_text,
            visible_claim=visible_claim,
        )
        return (
            detail["parent"],
            detail["source_id"],
            detail["parent_text"],
            detail["text"],
            detail["edit_units"],
            (detail["claim"], detail["claim_text"], detail["claim_digest"]),
        )

    def quote_mutation(
        self,
        *,
        parent_variant_id: str,
        editor_id: str,
        new_text: Any,
        visible_claim: Any = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        actor = _actor(editor_id)
        now_dt = _now_dt(now)
        detail = self._prepare_mutation_detail(
            actor=actor,
            parent_variant_id=parent_variant_id,
            new_text=new_text,
            visible_claim=visible_claim,
        )
        parent = detail["parent"]
        parent_id = detail["parent_id"]
        source_id = detail["source_id"]
        parent_text = detail["parent_text"]
        text = detail["text"]
        edit_units = detail["edit_units"]
        text_edit_units = detail["text_edit_units"]
        claim = detail["claim"]
        claim_text = detail["claim_text"]
        claim_digest = detail["claim_digest"]
        claim_panel = detail["claim_panel"]
        billing = detail["claim_billing"]
        claim_change = detail["claim_change"]
        policy = _pricing_for(MUTATION_OP)
        player_key = _player_key(actor)
        units_before = mut_db.get_progress(player_key, source_id, MUTATION_OP)
        units_after = units_before + edit_units
        if units_after > policy.max_total_units:
            raise NewsMutationError("cumulative edit limit reached for this file", code="CUMULATIVE_LIMIT")
        priced = checked_cost_cents(policy, units_before, units_after, for_charge=False)
        cost_cents = int(priced["cost_cents"])
        chargeable = bool(priced["chargeable"])
        parent_depth = int(parent.get("mutation_depth") or 0)
        quote_id = str(uuid4())
        created = _iso(now_dt)
        expires = _expires_at(now_dt, policy.quote_ttl_seconds)
        row = {
            "quote_id": quote_id,
            "kind": "mutation",
            "account_id": player_key,
            "source_id": source_id,
            "op_type": MUTATION_OP,
            "parent_variant_id": parent_id,
            "variant_id": None,
            "layer": None,
            "window_start": None,
            "window_length": None,
            "new_text_digest": news_patch.text_digest(text),
            "parent_text_digest": news_patch.text_digest(parent_text),
            "claim_digest": claim_digest,
            "edit_units": edit_units,
            "units_before": units_before,
            "units_after": units_after,
            "cost_cents": cost_cents,
            "pricing_json": pricing_snapshot(policy),
            "result_digest": None,
            "expires_at": expires,
            "created_at": created,
        }
        mut_db.save_quote(row)
        return {
            "quote_id": quote_id,
            "kind": "mutation",
            "expires_at": expires,
            "parent_variant_id": parent_id,
            "source_id": source_id,
            "parent_depth": parent_depth,
            "new_depth": parent_depth + 1,
            "edit_units": edit_units,
            "text_edit_units": text_edit_units,
            "claim_edit_units": int(billing["units"]),
            "claim_waived_units": int(billing["waived_units"]),
            "claim_charged_units": int(billing["charged_units"]),
            "units_before": units_before,
            "units_after": units_after,
            "cost_cents": cost_cents,
            "cost_cash": _cost_cash(cost_cents),
            "chargeable": chargeable,
            "cumulative_after_cents": int(priced["cumulative_after_cents"]),
            "pricing": policy.public(),
            "visible_claim": claim,
            "claim_text": claim_text,
            "claim_panel": claim_panel,
            "claim_change": claim_change,
            "max_text_units": _max_text_units(),
        }

    # -- mutation commit ----------------------------------------------------

    def _validate_mutation_quote(
        self,
        *,
        quote_id: str,
        player_key: str,
        source_id: str,
        parent_id: str,
        parent_text: str,
        text: str,
        edit_units: int,
        claim_digest: str,
        units_before: int,
        units_after: int,
        cost_cents: int,
        policy: PricingPolicy,
        now_dt: datetime,
    ) -> Dict[str, Any]:
        quote = mut_db.get_quote(str(quote_id))
        if quote is None or quote.get("kind") != "mutation" or quote.get("op_type") != MUTATION_OP:
            raise NewsMutationError(_GENERIC_QUOTE_ERROR, status_code=409, code="QUOTE_INVALID")
        if quote.get("consumed_at"):
            raise NewsMutationError("quote already used", status_code=409, code="QUOTE_USED")
        expires = _parse_iso(quote.get("expires_at"))
        if expires is None or now_dt > expires:
            raise NewsMutationError("quote expired; re-quote required", status_code=409, code="QUOTE_EXPIRED")
        self._assert_quote_pricing(quote, policy)
        if (
            str(quote.get("account_id") or "") != player_key
            or str(quote.get("parent_variant_id") or "") != parent_id
            or str(quote.get("source_id") or "") != source_id
            or str(quote.get("new_text_digest") or "") != news_patch.text_digest(text)
            or str(quote.get("parent_text_digest") or "") != news_patch.text_digest(parent_text)
            or str(quote.get("claim_digest") or "") != claim_digest
            or int(quote.get("edit_units") or 0) != int(edit_units)
        ):
            raise NewsMutationError(_GENERIC_QUOTE_ERROR, status_code=409, code="QUOTE_MISMATCH")
        if (
            int(quote.get("units_before") or 0) != int(units_before)
            or int(quote.get("units_after") or 0) != int(units_after)
            or int(quote.get("cost_cents") or 0) != int(cost_cents)
        ):
            raise NewsMutationError(_GENERIC_STALE_QUOTE, status_code=409, code="QUOTE_STALE")
        return quote

    def commit_mutation(
        self,
        *,
        editor_id: str,
        new_text: Any,
        parent_variant_id: Optional[str] = None,
        quote_id: Optional[str] = None,
        visible_claim: Any = None,
        max_spend_cash: Any = None,
        risk_roll: Optional[Dict[str, Any]] = None,
        correlation_id: Any = None,
        now: datetime | str | None = None,
    ) -> MutationOutcome:
        actor = _actor(editor_id)
        now_dt = _now_dt(now)
        budget = _parse_budget(max_spend_cash)
        with transaction():
            if quote_id:
                quote = mut_db.get_quote(str(quote_id))
                if quote is None or quote.get("kind") != "mutation" or quote.get("op_type") != MUTATION_OP:
                    raise NewsMutationError(_GENERIC_QUOTE_ERROR, status_code=409, code="QUOTE_INVALID")
                self._assert_quote_pricing(quote, _pricing_for(MUTATION_OP))
                if parent_variant_id is None:
                    parent_variant_id = str(quote.get("parent_variant_id") or "")
                elif str(quote.get("parent_variant_id") or "") != str(parent_variant_id):
                    raise NewsMutationError(_GENERIC_QUOTE_ERROR, status_code=409, code="QUOTE_MISMATCH")
            if not parent_variant_id:
                raise NewsMutationError(_GENERIC_PARENT_ERROR, status_code=404, code="PARENT_NOT_ACCESSIBLE")
            detail = self._prepare_mutation_detail(
                actor=actor,
                parent_variant_id=parent_variant_id,
                new_text=new_text,
                visible_claim=visible_claim,
            )
            parent = detail["parent"]
            parent_id = detail["parent_id"]
            source_id = detail["source_id"]
            parent_text = detail["parent_text"]
            text = detail["text"]
            edit_units = detail["edit_units"]
            text_edit_units = detail["text_edit_units"]
            claim = detail["claim"]
            claim_text = detail["claim_text"]
            claim_digest = detail["claim_digest"]
            claim_panel = detail["claim_panel"]
            billing = detail["claim_billing"]
            claim_change = detail["claim_change"]
            policy = _pricing_for(MUTATION_OP)
            player_key = _player_key(actor)
            units_before = mut_db.get_progress(player_key, source_id, MUTATION_OP)
            units_after = units_before + edit_units
            if units_after > policy.max_total_units:
                raise NewsMutationError("cumulative edit limit reached for this file", code="CUMULATIVE_LIMIT")
            priced = checked_cost_cents(policy, units_before, units_after, for_charge=True)
            cost_cents = int(priced["cost_cents"])
            if quote_id:
                self._validate_mutation_quote(
                    quote_id=str(quote_id),
                    player_key=player_key,
                    source_id=source_id,
                    parent_id=parent_id,
                    parent_text=parent_text,
                    text=text,
                    edit_units=edit_units,
                    claim_digest=claim_digest,
                    units_before=units_before,
                    units_after=units_after,
                    cost_cents=cost_cents,
                    policy=policy,
                    now_dt=now_dt,
                )
            _check_budget(cost_cents, budget)
            if quote_id and not mut_db.consume_quote(
                str(quote_id), consumed_ref=f"mutation:{parent_id}", consumed_at=_iso(now_dt)
            ):
                raise NewsMutationError("quote already used", status_code=409, code="QUOTE_USED")
            if cost_cents > 0:
                try:
                    spend_cash(account_id=actor, amount=_ledger_cash(cost_cents), event_id=str(uuid4()))
                except ValueError as exc:
                    raise NewsMutationError(str(exc), code="INSUFFICIENT_CASH") from exc
            summary = news_patch.diff_summary(parent_text, text)
            summary_for_meta = dict(summary)
            summary_for_meta["claim"] = {
                "changed": bool(billing["units"] > 0),
                "units": int(billing["units"]),
                "waived_units": int(billing["waived_units"]),
                "charged_units": int(billing["charged_units"]),
                "text_edit_units": int(text_edit_units),
                "parent_claim_digest": claim_content_digest(detail["parent_claim"]),
                "child_claim_digest": claim_digest,
            }
            pricing_public = policy.public()
            version_meta = {
                "edit_units": edit_units,
                "diff_digest": str(summary.get("digest") or ""),
                "diff_json": json.dumps(summary_for_meta, ensure_ascii=False),
                "units_before": units_before,
                "units_after": units_after,
                "cost_cents": cost_cents,
                "pricing_json": pricing_snapshot(policy),
                "quote_id": str(quote_id) if quote_id else None,
            }
            new_variant_id, event_json = self._news.mutate_variant(
                parent_variant_id=parent_id,
                editor_id=actor,
                new_text=text,
                influence_cost=0.0,
                risk_roll=risk_roll,
                correlation_id=correlation_id,
                now=now_dt,
                visible_claim=claim,
                version_meta=version_meta,
            )
            mut_db.set_progress(player_key, source_id, MUTATION_OP, units_after)
        return _BilledMutationOutcome(
            new_variant_id=str(new_variant_id),
            parent_variant_id=parent_id,
            source_id=source_id,
            depth=int(parent.get("mutation_depth") or 0) + 1,
            edit_units=edit_units,
            units_before=units_before,
            units_after=units_after,
            cost_cents=cost_cents,
            cost_cash=_ledger_cash(cost_cents),
            visible_claim=claim,
            claim_text=claim_text,
            quote_id=str(quote_id) if quote_id else None,
            pricing=pricing_public,
            diff=summary,
            event_json=event_json,
            claim_panel=claim_panel,
            text_edit_units=text_edit_units,
            claim_edit_units=int(billing["units"]),
            claim_waived_units=int(billing["waived_units"]),
            claim_charged_units=int(billing["charged_units"]),
            claim_change=claim_change,
        )

    # -- emit on existing card (parent -> billed mutation; no parent -> new issuance) ----

    def emit_variant_authorized(
        self,
        *,
        card_id: str,
        author_id: str,
        text: Any,
        parent_variant_id: Optional[str] = None,
        visible_claim: Any = None,
        risk_roll: Optional[Dict[str, Any]] = None,
        correlation_id: Any = None,
        max_spend_cash: Any = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        actor = _actor(author_id)
        now_dt = _now_dt(now)
        if parent_variant_id:
            parent = _variant_row(parent_variant_id)
            if parent is None or str(parent.get("card_id") or "") != str(card_id) or not can_read_variant(actor, parent):
                raise NewsMutationError(_GENERIC_PARENT_ERROR, status_code=404, code="PARENT_NOT_ACCESSIBLE")
            outcome = self.commit_mutation(
                editor_id=actor,
                new_text=text,
                parent_variant_id=str(parent_variant_id),
                quote_id=None,
                visible_claim=visible_claim,
                max_spend_cash=max_spend_cash,
                risk_roll=risk_roll,
                correlation_id=correlation_id,
                now=now_dt,
            )
            payload = outcome.public()
            payload.update(
                {
                    "variant_id": outcome.new_variant_id,
                    "event_type": str(outcome.event_json.event_type),
                    "billed": True,
                }
            )
            payload["event_json"] = outcome.event_json
            return payload
        card = _card_row(card_id)
        if card is None or not _can_issue_on_card(actor, card):
            raise NewsMutationError("card not accessible", status_code=404, code="CARD_NOT_ACCESSIBLE")
        claim, claim_text, claim_digest = _normalize_claim_for_write(visible_claim)
        claim_panel = claim_panel_text(claim)
        variant_id, event_json = self._news.emit_variant(
            card_id=card_id,
            author_id=actor,
            text=str(text if text is not None else ""),
            parent_variant_id=None,
            influence_cost=0.0,
            risk_roll=risk_roll,
            correlation_id=correlation_id,
            now=now_dt,
            visible_claim=claim,
        )
        return {
            "variant_id": str(variant_id),
            "source_id": str(card_id),
            "parent_variant_id": None,
            "depth": 0,
            "edit_units": 0,
            "units_before": 0,
            "units_after": 0,
            "cost_cents": 0,
            "cost_cash": 0.0,
            "visible_claim": claim,
            "claim_text": claim_text,
            "claim_panel": claim_panel,
            "text_edit_units": 0,
            "claim_edit_units": 0,
            "claim_waived_units": 0,
            "claim_charged_units": 0,
            "claim_change": {
                "hidden": False,
                "changed": False,
                "units": 0,
                "waived_units": 0,
                "charged_units": 0,
                "text_edit_units": 0,
                "total_edit_units": 0,
                "before_panel": "",
                "after_panel": claim_panel,
                "before_claim_text": "",
                "after_claim_text": claim_text,
                "direction_changes": [],
                "atoms": [],
            },
            "billed": False,
            "event_type": str(event_json.event_type),
            "event_id": str(event_json.event_id),
            "correlation_id": str(event_json.correlation_id) if event_json.correlation_id else None,
            "event_json": event_json,
        }

    # -- version views ------------------------------------------------------


    def _prepare_inspection(
        self, *, actor: str, variant_id: str, layer: Any, window_start: Any, window_length: Any
    ):
        row = _variant_row(variant_id)
        if row is None or not can_read_variant(actor, row):
            raise NewsMutationError(_GENERIC_VARIANT_ERROR, status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        chain, missing = _chain_rows(row, allow_missing=True)
        depth = len(chain) - 1
        if missing:
            raise NewsMutationError("inspection unavailable for this version", status_code=409, code="INSPECTION_UNAVAILABLE")
        try:
            layer_i = int(layer)
            start_i = int(window_start)
            length_i = int(window_length)
        except (TypeError, ValueError) as exc:
            raise NewsMutationError("invalid inspection window", code="INVALID_WINDOW") from exc
        if layer_i < 1 or layer_i > depth:
            raise NewsMutationError("layer out of range", code="INVALID_LAYER")
        if start_i < 0 or length_i < 1:
            raise NewsMutationError("invalid inspection window", code="INVALID_WINDOW")
        max_window = _max_window_units()
        if length_i > max_window:
            raise NewsMutationError("inspection window exceeds maximum length", code="INVALID_WINDOW")
        current_units = news_patch.visible_units(chain[-1].get("text") or "")
        if start_i >= len(current_units):
            raise NewsMutationError("inspection window outside visible text", code="INVALID_WINDOW")
        actual_length = min(len(current_units), start_i + length_i) - start_i
        child_idx = depth - layer_i + 1
        parent_idx = child_idx - 1
        child_row = chain[child_idx]
        parent_row = chain[parent_idx]
        free = can_read_variant(actor, child_row) and can_read_variant(actor, parent_row)
        return {
            "row": row,
            "chain": chain,
            "depth": depth,
            "layer": layer_i,
            "start": start_i,
            "length": actual_length,
            "current_units": current_units,
            "child_row": child_row,
            "parent_row": parent_row,
            "free": free,
            "source_id": str(row.get("card_id") or ""),
        }

    @staticmethod
    def _uncovered_positions(
        covered: Sequence[Tuple[int, int]], start: int, end: int
    ) -> List[int]:
        if end <= start:
            return []
        covered_set = set()
        for cov_start, cov_end in covered:
            lo = max(start, int(cov_start))
            hi = min(end, int(cov_end))
            if hi > lo:
                covered_set.update(range(lo, hi))
        return [pos for pos in range(start, end) if pos not in covered_set]

    @staticmethod
    def _covered_intervals(positions: Sequence[int]) -> List[Tuple[int, int]]:
        intervals: List[Tuple[int, int]] = []
        for pos in positions:
            if intervals and pos == intervals[-1][1]:
                intervals[-1] = (intervals[-1][0], pos + 1)
            else:
                intervals.append((pos, pos + 1))
        return intervals

    def quote_inspection(
        self,
        *,
        variant_id: str,
        player_id: str,
        layer: int,
        window_start: int,
        window_length: int,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        actor = _actor(player_id)
        now_dt = _now_dt(now)
        ctx = self._prepare_inspection(
            actor=actor,
            variant_id=variant_id,
            layer=layer,
            window_start=window_start,
            window_length=window_length,
        )
        policy = _pricing_for(INSPECTION_OP)
        player_key = _player_key(actor)
        source_id = ctx["source_id"]
        layer_i = ctx["layer"]
        start = ctx["start"]
        length = ctx["length"]
        variant_id = str(ctx["row"].get("variant_id") or "")
        parent_id = str(ctx["parent_row"].get("variant_id") or "")
        child_id = str(ctx["child_row"].get("variant_id") or "")
        existing = mut_db.find_inspection(player_key, variant_id, layer_i, start, length)
        units_before = mut_db.get_progress(player_key, source_id, INSPECTION_OP)
        if ctx["free"]:
            units_to_charge = 0
            free = True
        elif existing is not None:
            units_to_charge = 0
            free = False
        else:
            covered = mut_db.list_coverage(player_key, source_id, variant_id, layer_i)
            new_positions = self._uncovered_positions(covered, start, start + length)
            units_to_charge = len(new_positions)
            free = False
        units_after = units_before + units_to_charge
        chargeable = True
        cost_cents = 0
        if units_to_charge > 0 and not free and existing is None:
            priced = checked_cost_cents(policy, units_before, units_after, for_charge=False)
            cost_cents = int(priced["cost_cents"])
            chargeable = bool(priced["chargeable"])
        quote_id = str(uuid4())
        created = _iso(now_dt)
        expires = _expires_at(now_dt, policy.quote_ttl_seconds)
        row = {
            "quote_id": quote_id,
            "kind": "inspection",
            "account_id": player_key,
            "source_id": source_id,
            "op_type": INSPECTION_OP,
            "parent_variant_id": parent_id,
            "variant_id": variant_id,
            "layer": layer_i,
            "window_start": start,
            "window_length": length,
            "new_text_digest": news_patch.text_digest(ctx["row"].get("text") or ""),
            "parent_text_digest": news_patch.text_digest(ctx["parent_row"].get("text") or ""),
            "claim_digest": None,
            "edit_units": units_to_charge,
            "units_before": units_before,
            "units_after": units_after,
            "cost_cents": cost_cents,
            "pricing_json": pricing_snapshot(policy),
            "result_digest": None,
            "expires_at": expires,
            "created_at": created,
        }
        mut_db.save_quote(row)
        claim_change = claim_change_between_rows(
            ctx["parent_row"], ctx["child_row"], hidden=not bool(ctx["free"])
        )
        return {
            "quote_id": quote_id,
            "kind": "inspection",
            "expires_at": expires,
            "variant_id": variant_id,
            "layer": layer_i,
            "depth": ctx["depth"],
            "window": {"start": start, "length": length},
            "current_units": len(ctx["current_units"]),
            "has_earlier_layer": layer_i < ctx["depth"],
            "has_later_layer": layer_i > 1,
            "free": bool(free),
            "replayed": bool(existing is not None),
            "edit_units": units_to_charge,
            "units_before": units_before,
            "units_after": units_after,
            "cost_cents": cost_cents,
            "cost_cash": _cost_cash(cost_cents),
            "chargeable": bool(chargeable),
            "pricing": policy.public(),
            "max_window_units": _max_window_units(),
            "claim_change": claim_change,
        }

    def _validate_inspection_quote(
        self,
        *,
        quote_id: str,
        player_key: str,
        ctx: Dict[str, Any],
        units_to_charge: int,
        units_before: int,
        units_after: int,
        cost_cents: int,
        policy: PricingPolicy,
        now_dt: datetime,
    ) -> None:
        quote = mut_db.get_quote(str(quote_id))
        if quote is None or quote.get("kind") != "inspection" or quote.get("op_type") != INSPECTION_OP:
            raise NewsMutationError(_GENERIC_QUOTE_ERROR, status_code=409, code="QUOTE_INVALID")
        if quote.get("consumed_at"):
            raise NewsMutationError("quote already used", status_code=409, code="QUOTE_USED")
        expires = _parse_iso(quote.get("expires_at"))
        if expires is None or now_dt > expires:
            raise NewsMutationError("quote expired; re-quote required", status_code=409, code="QUOTE_EXPIRED")
        self._assert_quote_pricing(quote, policy)
        row = ctx["row"]
        if (
            str(quote.get("account_id") or "") != player_key
            or str(quote.get("variant_id") or "") != str(row.get("variant_id") or "")
            or int(quote.get("layer") or 0) != int(ctx["layer"])
            or int(quote.get("window_start") or 0) != int(ctx["start"])
            or int(quote.get("window_length") or 0) != int(ctx["length"])
            or str(quote.get("new_text_digest") or "") != news_patch.text_digest(row.get("text") or "")
            or str(quote.get("parent_text_digest") or "") != news_patch.text_digest(ctx["parent_row"].get("text") or "")
            or str(quote.get("parent_variant_id") or "") != str(ctx["parent_row"].get("variant_id") or "")
            or int(quote.get("edit_units") or 0) != int(units_to_charge)
        ):
            raise NewsMutationError(_GENERIC_QUOTE_ERROR, status_code=409, code="QUOTE_MISMATCH")
        if (
            int(quote.get("units_before") or 0) != int(units_before)
            or int(quote.get("units_after") or 0) != int(units_after)
            or int(quote.get("cost_cents") or 0) != int(cost_cents)
        ):
            raise NewsMutationError(_GENERIC_STALE_QUOTE, status_code=409, code="QUOTE_STALE")

    def commit_inspection(
        self,
        *,
        variant_id: str,
        player_id: str,
        layer: int,
        window_start: int,
        window_length: int,
        quote_id: Optional[str] = None,
        max_spend_cash: Any = None,
        now: datetime | str | None = None,
        defer: Optional[bool] = None,
    ) -> InspectionOutcome:
        actor = _actor(player_id)
        now_dt = _now_dt(now)
        budget = _parse_budget(max_spend_cash)
        if defer is None:
            # Direct service callers keep the historical synchronous contract
            # (legacy billing/inspection tests and scenario scripts).  The
            # player-facing HTTP route opts into the design-28 delayed
            # completion explicitly; production HTTP never reveals in-request.
            defer = False
        pending = False
        pending_ready_at: Optional[str] = None
        with transaction():
            ctx = self._prepare_inspection(
                actor=actor,
                variant_id=variant_id,
                layer=layer,
                window_start=window_start,
                window_length=window_length,
            )
            policy = _pricing_for(INSPECTION_OP)
            player_key = _player_key(actor)
            source_id = ctx["source_id"]
            layer_i = ctx["layer"]
            start = ctx["start"]
            length = ctx["length"]
            current_id = str(ctx["row"].get("variant_id") or "")
            parent_id = str(ctx["parent_row"].get("variant_id") or "")
            chain_texts = [str(item.get("text") or "") for item in ctx["chain"]]
            free = bool(ctx["free"])
            existing = mut_db.find_inspection(player_key, current_id, layer_i, start, length)
            covered = mut_db.list_coverage(player_key, source_id, current_id, layer_i)
            new_positions = [] if free else self._uncovered_positions(covered, start, start + length)
            units_to_charge = 0 if (free or existing is not None) else len(new_positions)
            units_before = mut_db.get_progress(player_key, source_id, INSPECTION_OP)
            units_after = units_before + units_to_charge
            if quote_id:
                early_quote = mut_db.get_quote(str(quote_id))
                if (
                    early_quote is not None
                    and early_quote.get("kind") == "inspection"
                    and early_quote.get("op_type") == INSPECTION_OP
                ):
                    self._assert_quote_pricing(early_quote, policy)
            cost_cents = 0
            if units_to_charge > 0 and not free and existing is None:
                priced = checked_cost_cents(policy, units_before, units_after, for_charge=True)
                cost_cents = int(priced["cost_cents"])
            if quote_id:
                self._validate_inspection_quote(
                    quote_id=str(quote_id),
                    player_key=player_key,
                    ctx=ctx,
                    units_to_charge=units_to_charge,
                    units_before=units_before,
                    units_after=units_after,
                    cost_cents=cost_cents,
                    policy=policy,
                    now_dt=now_dt,
                )
            _check_budget(cost_cents, budget)
            if quote_id and not mut_db.consume_quote(
                str(quote_id), consumed_ref=f"inspection:{current_id}:{layer_i}", consumed_at=_iso(now_dt)
            ):
                raise NewsMutationError("quote already used", status_code=409, code="QUOTE_USED")
            if cost_cents > 0:
                try:
                    spend_cash(account_id=actor, amount=_ledger_cash(cost_cents), event_id=str(uuid4()))
                except ValueError as exc:
                    raise NewsMutationError(str(exc), code="INSUFFICIENT_CASH") from exc
            inspection_id: Optional[str] = None
            replayed = False
            if existing is not None:
                existing_status = str(existing.get("status") or "READY").upper()
                if existing_status == "FAILED":
                    raise NewsMutationError(
                        "inspection unavailable", status_code=409, code="INSPECTION_FAILED"
                    )
                if existing_status == "PENDING":
                    pending = True
                    pending_ready_at = str(existing.get("ready_at") or "")
                    result = {}
                else:
                    result = existing.get("result") if isinstance(existing.get("result"), dict) else {}
                inspection_id = str(existing.get("inspection_id") or "")
                replayed = True
            elif defer and not free:
                # M3: accept/charge now, compute the hidden layer only when the
                # durable completion task runs 6-12s later.  Pending rows carry
                # no result text/digest and grant no coverage/progress yet.
                from ifrontier.services.news_inspection import (
                    KIND_INSPECTION_COMPLETE,
                    sample_inspection_delay,
                )
                from ifrontier.services import news_time as _news_time

                inspection_id = str(uuid4())
                delay = sample_inspection_delay(inspection_id)
                ready_at = now_dt + timedelta(seconds=delay)
                pending_ready_at = _iso(ready_at)
                mut_db.save_inspection(
                    inspection_id=inspection_id,
                    account_id=player_key,
                    source_id=source_id,
                    variant_id=current_id,
                    layer=layer_i,
                    window_start=start,
                    window_length=length,
                    units_charged=units_to_charge,
                    cost_cents=cost_cents,
                    quote_id=str(quote_id) if quote_id else None,
                    result_digest="",
                    result_json="{}",
                    created_at=_iso(now_dt),
                    status="PENDING",
                    ready_at=pending_ready_at,
                )
                _news_time.enqueue_task(
                    kind=KIND_INSPECTION_COMPLETE,
                    dedupe_key=f"inspection:{inspection_id}:complete",
                    due_at=ready_at,
                    payload={
                        "inspection_id": inspection_id,
                        "variant_id": current_id,
                        "source_id": source_id,
                        "player_id": player_key,
                        "layer": layer_i,
                        "window_start": start,
                        "window_length": length,
                        "accepted_at": _iso(now_dt),
                        "delay_seconds": delay,
                        "ready_at": pending_ready_at,
                        "units_charged": units_to_charge,
                        "units_after": units_after,
                        "cost_cents": cost_cents,
                        "new_intervals": [
                            [int(a), int(b)] for a, b in self._covered_intervals(new_positions)
                        ],
                    },
                    now=now_dt,
                    variant_id=current_id,
                    target_id=player_key,
                    actor_id=player_key,
                    correlation_id=inspection_id,
                )
                pending = True
                result = {}
            else:
                result = news_patch.inspect_layer(
                    chain_texts,
                    layer_i,
                    start,
                    length,
                    max_window_units=_max_window_units(),
                    cap_hidden=not free,
                )
                # Consistency: the computed actual window length must match.
                if int(result["window"]["length"]) != length:
                    raise NewsMutationError("inspection window changed; re-quote required", status_code=409, code="QUOTE_STALE")
                if not free:
                    inspection_id = str(uuid4())
                    mut_db.save_inspection(
                        inspection_id=inspection_id,
                        account_id=player_key,
                        source_id=source_id,
                        variant_id=current_id,
                        layer=layer_i,
                        window_start=start,
                        window_length=length,
                        units_charged=units_to_charge,
                        cost_cents=cost_cents,
                        quote_id=str(quote_id) if quote_id else None,
                        result_digest=str(result.get("digest") or ""),
                        result_json=json.dumps(result, ensure_ascii=False),
                        created_at=_iso(now_dt),
                    )
                    if units_to_charge > 0:
                        mut_db.add_coverage(
                            player_key,
                            source_id,
                            current_id,
                            layer_i,
                            self._covered_intervals(new_positions),
                        )
                        mut_db.set_progress(player_key, source_id, INSPECTION_OP, units_after)
            claim_change = claim_change_between_rows(
                ctx["parent_row"], ctx["child_row"], hidden=not free
            )
        return _BilledInspectionOutcome(
            variant_id=current_id,
            layer=layer_i,
            depth=int(ctx["depth"]),
            window={"start": start, "length": length},
            window_text=str(result.get("window_text") or ""),
            changed=bool(result.get("changed")),
            differences=list(result.get("differences") or []),
            truncated=bool(result.get("truncated")),
            has_earlier_layer=bool(result.get("has_earlier_layer")),
            has_later_layer=bool(result.get("has_later_layer")),
            digest=str(result.get("digest") or ""),
            free=free,
            replayed=replayed,
            units_charged=units_to_charge,
            units_before=units_before,
            units_after=units_after,
            cost_cents=cost_cents,
            cost_cash=_ledger_cash(cost_cents) if cost_cents > 0 else 0.0,
            quote_id=str(quote_id) if quote_id else None,
            inspection_id=inspection_id,
            pricing=policy.public(),
            claim_change=claim_change,
            status="PENDING" if pending else "READY",
            ready_at=pending_ready_at,
        )




# ---------------------------------------------------------------------------
# Module-level conveniences for the legacy API route / router
# ---------------------------------------------------------------------------


def mutate_variant_charged(
    news_service: NewsService,
    *,
    parent_variant_id: str,
    editor_id: str,
    new_text: Any,
    max_spend_cash: Any = None,
    visible_claim: Any = None,
    risk_roll: Optional[Dict[str, Any]] = None,
    correlation_id: Any = None,
    now: datetime | str | None = None,
) -> MutationOutcome:
    """Drop-in billed mutation replacement for the legacy route.

    Call inside the route's existing idempotency/transaction block; the
    caller's ``spend_cash`` block and client-side cost calculation must be
    removed so the server quote is the only charge.
    """
    return NewsMutationService(news_service).commit_mutation(
        editor_id=editor_id,
        new_text=new_text,
        parent_variant_id=parent_variant_id,
        quote_id=None,
        visible_claim=visible_claim,
        max_spend_cash=max_spend_cash,
        risk_roll=risk_roll,
        correlation_id=correlation_id,
        now=now,
    )


def emit_variant_authorized(
    news_service: NewsService,
    *,
    card_id: str,
    author_id: str,
    text: Any,
    parent_variant_id: Optional[str] = None,
    visible_claim: Any = None,
    risk_roll: Optional[Dict[str, Any]] = None,
    correlation_id: Any = None,
    max_spend_cash: Any = None,
    now: datetime | str | None = None,
) -> Dict[str, Any]:
    """Authorised emit: parent-linked emit is billed as a mutation."""
    return NewsMutationService(news_service).emit_variant_authorized(
        card_id=card_id,
        author_id=author_id,
        text=text,
        parent_variant_id=parent_variant_id,
        visible_claim=visible_claim,
        risk_roll=risk_roll,
        correlation_id=correlation_id,
        max_spend_cash=max_spend_cash,
        now=now,
    )
