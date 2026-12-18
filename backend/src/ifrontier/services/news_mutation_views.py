"""Permission-filtered version detail and version-chain views."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_patch
from ifrontier.services.news_intelligence import visible_text_polarity
from ifrontier.services.news_mutation_claims import claim_change_view, claim_panel_text
from ifrontier.services.news_mutation_core import (
    _card_kind,
    _card_row,
    _card_symbols,
    _chain_depth,
    _chain_rows,
    _claim_parts,
    _free_layers,
    _is_root,
    _iso_row_time,
    _actor,
    _variant_row,
    can_read_variant,
)
from ifrontier.services.news_mutation_pricing import (
    NewsMutationError,
    _GENERIC_VARIANT_ERROR,
    _max_window_units,
)


def claim_change_between_rows(
    parent_row: Dict[str, Any],
    child_row: Dict[str, Any],
    *,
    hidden: bool = False,
) -> Dict[str, Any]:
    """Claim-layer change metadata for one version layer.

    Only called with ``hidden=True`` when the actor may not read both sides;
    in that case no claim content, count or digest is returned.  When both
    sides are readable the fixed claim panels and the deterministic billing
    breakdown (including any direction waiver) are shown, so inspectors and
    chain readers see exactly what a structured-claim edit changed.
    """
    if hidden:
        return {"hidden": True}
    parent_id = str(parent_row.get("variant_id") or "")
    child_id = str(child_row.get("variant_id") or "")
    parent_claim, _parent_text, _parent_digest = _claim_parts(parent_id)
    child_claim, _child_text, _child_digest = _claim_parts(child_id)
    parent_text = str(parent_row.get("text") or "")
    child_text = str(child_row.get("text") or "")
    meta = mut_db.get_version_meta(child_id)
    if meta is not None:
        diff = meta.get("diff") if isinstance(meta.get("diff"), dict) else {}
        if "edit_units" in diff:
            text_edit_units = int(diff.get("edit_units") or 0)
        else:
            # Legacy/incomplete metadata: recompute the body-text edit so the
            # direction waiver still sees the real visible text change.
            text_edit_units = int(news_patch.edit_distance(parent_text, child_text))
    else:
        text_edit_units = int(news_patch.edit_distance(parent_text, child_text))
    return claim_change_view(
        parent_claim,
        child_claim,
        parent_text_polarity=visible_text_polarity(parent_text),
        child_text_polarity=visible_text_polarity(child_text),
        text_edit_units=text_edit_units,
    )


class VersionViewsMixin:
    @staticmethod
    def _redact_hidden_parent(actor: str, view: Dict[str, Any]) -> Dict[str, Any]:
        """Never expose the opaque id of a parent the reader may not read."""
        parent_id = str(view.get("parent_variant_id") or "").strip()
        if parent_id:
            parent_row = _variant_row(parent_id)
            if parent_row is None or not can_read_variant(actor, parent_row):
                view["parent_variant_id"] = None
                view["parent_hidden"] = True
        return view

    def _variant_view(self, actor: str, row: Dict[str, Any], *, card: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        variant_id = str(row.get("variant_id") or "")
        card = card if card is not None else _card_row(str(row.get("card_id") or ""))
        claim, claim_text, _claim_digest = _claim_parts(variant_id)
        parent_id = str(row.get("parent_variant_id") or "").strip() or None
        return {
            "variant_id": variant_id,
            "source_id": str(row.get("card_id") or ""),
            "parent_variant_id": parent_id,
            "depth": int(row.get("mutation_depth") or 0),
            "is_rewritten": bool(parent_id),
            "rewrite_layers": int(row.get("mutation_depth") or 0),
            "issuance": "rewritten" if parent_id else "original_issuance",
            "author_id": str(row.get("author_id") or ""),
            "kind": _card_kind(card, row),
            "symbols": _card_symbols(card),
            "text": str(row.get("text") or ""),
            "published_at": _iso_row_time(row),
            "visible_claim": claim,
            "claim_text": claim_text,
            "claim_panel": claim_panel_text(claim),
            "can_mutate": True,
        }

    def version_detail(self, *, variant_id: str, player_id: str) -> Dict[str, Any]:
        actor = _actor(player_id)
        row = _variant_row(variant_id)
        if row is None or not can_read_variant(actor, row):
            raise NewsMutationError(_GENERIC_VARIANT_ERROR, status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        chain, missing = _chain_rows(row, allow_missing=True)
        depth = _chain_depth(chain, row)
        parent_id = str(row.get("parent_variant_id") or "").strip() or None
        parent_row: Optional[Dict[str, Any]] = None
        if parent_id:
            if len(chain) > 1 and str(chain[-2].get("variant_id") or "") == str(parent_id):
                parent_row = chain[-2]
            else:
                parent_row = _variant_row(parent_id)
        parent_readable = bool(parent_row is not None and can_read_variant(actor, parent_row))
        root_row = chain[0]
        root_readable = can_read_variant(actor, root_row)
        free_layers = _free_layers(actor, chain) if not missing else []
        card = _card_row(str(row.get("card_id") or ""))
        detail = self._variant_view(actor, row, card=card)
        self._redact_hidden_parent(actor, detail)
        if parent_row is None:
            claim_change: Dict[str, Any] = {
                "hidden": False,
                "changed": False,
                "units": 0,
                "waived_units": 0,
                "charged_units": 0,
                "text_edit_units": 0,
                "total_edit_units": 0,
                "before_panel": "",
                "after_panel": "",
                "before_claim_text": "",
                "after_claim_text": "",
                "direction_changes": [],
                "atoms": [],
            }
        elif parent_readable:
            claim_change = claim_change_between_rows(parent_row, row)
        else:
            claim_change = {"hidden": True}
        detail.update(
            {
                "depth": depth,
                "is_rewritten": bool(parent_id),
                "rewrite_layers": depth,
                "issuance": ("rewritten" if parent_id else "original_issuance") if not missing else "source_unverified",
                "source_unverified": bool(missing),
                "parent": (
                    {"readable": True, "variant_id": str(parent_row.get("variant_id")), "depth": max(depth - 1, 0)}
                    if parent_readable and parent_row is not None
                    else {"readable": False, "hidden": True}
                ),
                "root": (
                    {"readable": True, "variant_id": str(root_row.get("variant_id")), "author_id": str(root_row.get("author_id") or "")}
                    if root_readable
                    else {"readable": False, "hidden": True}
                ),
                "has_earlier_layer": bool(parent_id),
                "inspection": {
                    "available": bool(parent_id and not missing and depth > 0),
                    "layers": depth,
                    "free_layers": free_layers,
                    "max_window_units": _max_window_units(),
                },
                "can_inspect": bool(parent_id and not missing and depth > 0),
                "claim_change": claim_change,
            }
        )
        return detail

    def version_chain(self, *, variant_id: str, player_id: str) -> Dict[str, Any]:
        actor = _actor(player_id)
        row = _variant_row(variant_id)
        if row is None or not can_read_variant(actor, row):
            raise NewsMutationError(_GENERIC_VARIANT_ERROR, status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        chain, missing = _chain_rows(row, allow_missing=True)
        depth = _chain_depth(chain, row)
        source_id = str(row.get("card_id") or "")
        card = _card_row(source_id)
        readable_flags = [can_read_variant(actor, item) for item in chain]
        free_layers = _free_layers(actor, chain) if not missing else []

        # Root -> current ancestor entries, with hidden ancestors redacted.
        ancestors: List[Dict[str, Any]] = []
        for index, item in enumerate(chain[:-1]):
            item_depth = index
            if readable_flags[index]:
                entry = self._variant_view(actor, item, card=card)
                self._redact_hidden_parent(actor, entry)
                entry["depth"] = item_depth
                entry["is_rewritten"] = bool(str(item.get("parent_variant_id") or "").strip())
                entry["rewrite_layers"] = item_depth
                entry["issuance"] = "rewritten" if entry["is_rewritten"] else "original_issuance"
                entry["hidden"] = False
                ancestors.append(entry)
            else:
                ancestors.append({"hidden": True, "depth": item_depth})

        # Patch trace in inspection-layer order (layer 1 = direct parent patch).
        patch_trace: List[Dict[str, Any]] = []
        for layer in range(1, depth + 1) if not missing else []:
            child_idx = depth - layer + 1
            parent_idx = child_idx - 1
            child_row = chain[child_idx]
            parent_row = chain[parent_idx]
            both_readable = readable_flags[child_idx] and readable_flags[parent_idx]
            if not both_readable:
                patch_trace.append(
                    {
                        "layer": layer,
                        "hidden": True,
                        "inspectable": True,
                        "claim_change": {"hidden": True},
                    }
                )
                continue
            meta = mut_db.get_version_meta(str(child_row.get("variant_id") or ""))
            diff = meta.get("diff") if meta else {}
            claim_change = claim_change_between_rows(parent_row, child_row)
            text_units = int(claim_change.get("text_edit_units") or 0)
            claim_charged = int(claim_change.get("charged_units") or 0)
            total_units = (
                int(meta.get("edit_units") or 0)
                if meta is not None
                else text_units + claim_charged
            )
            patch_trace.append(
                {
                    "layer": layer,
                    "hidden": False,
                    "inspectable": True,
                    "free_compare": True,
                    "child_variant_id": str(child_row.get("variant_id") or ""),
                    "parent_variant_id": str(parent_row.get("variant_id") or ""),
                    "editor_id": str(child_row.get("author_id") or ""),
                    "created_at": _iso_row_time(child_row),
                    "edit_units": total_units,
                    "text_edit_units": text_units,
                    "claim_edit_units": int(claim_change.get("units") or 0),
                    "claim_waived_units": int(claim_change.get("waived_units") or 0),
                    "claim_charged_units": claim_charged,
                    "claim_change": claim_change,
                    "diff": {
                        "digest": str((meta or {}).get("diff_digest") or diff.get("digest") or ""),
                        "insert": int(diff.get("insert") or 0),
                        "delete": int(diff.get("delete") or 0),
                        "replace": int(diff.get("replace") or 0),
                        "changes": diff.get("changes") or [],
                    },
                }
            )

        # Readable versions of the same source (branches included); hidden
        # versions are omitted entirely, not even counted.
        conn = get_connection()
        rows = conn.execute(
            "SELECT * FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY COALESCE(published_at, created_at) ASC, rowid ASC",
            (source_id,),
        ).fetchall()
        visible_versions: List[Dict[str, Any]] = []
        for raw in rows:
            item = dict(raw)
            if not can_read_variant(actor, item):
                continue
            view = self._variant_view(actor, item, card=card)
            self._redact_hidden_parent(actor, view)
            view["is_current"] = str(item.get("variant_id") or "") == str(row.get("variant_id") or "")
            view["hidden"] = False
            visible_versions.append(view)

        current_view = self._variant_view(actor, row, card=card)
        self._redact_hidden_parent(actor, current_view)
        current_view["is_current"] = True
        current_view["hidden"] = False
        root_readable = readable_flags[0] if chain else False
        root_row = chain[0]
        parent_id = str(row.get("parent_variant_id") or "").strip() or None
        provenance = {
            "relation": "original" if not parent_id else "correction",
            "root_variant_id": str(root_row.get("variant_id")) if (root_readable and not missing) else None,
            "root_author_id": str(root_row.get("author_id") or "") if (root_readable and not missing) else None,
            "editors": [str(item.get("author_id") or "") for item, ok in zip(chain, readable_flags) if ok],
        }
        return {
            "variant_id": str(row.get("variant_id") or ""),
            "current": current_view,
            "ancestors": ancestors,
            "patch_trace": patch_trace,
            "versions": visible_versions,
            "source": {
                "source_id": source_id,
                "current_depth": depth,
                "depth": depth,
                "is_rewritten": bool(parent_id),
                "rewrite_layers": depth,
                "layer_count": depth,
                "issuance": ("rewritten" if parent_id else "original_issuance") if not missing else "source_unverified",
                "source_unverified": bool(missing),
                "root_variant_id": str(root_row.get("variant_id")) if (root_readable and not missing) else None,
            },
            "state": {
                "is_rewritten": bool(parent_id),
                "mutation_depth": depth,
                "rewrite_layers": depth,
                "known_layers": depth,
                "issuance": ("rewritten" if parent_id else "original_issuance") if not missing else "source_unverified",
                "source_unverified": bool(missing),
            },
            "provenance": provenance,
            "permissions": {
                "read": True,
                "can_mutate": True,
                "can_inspect": bool(parent_id and not missing and depth > 0),
                "inspectable_layers": depth,
                "free_layers": free_layers,
                "max_window_units": _max_window_units(),
            },
        }

    # -- patch inspection ---------------------------------------------------
