"""Explicit scoped disclosure and its access checks.

Mixin for :class:`NewsEvidenceService`.  ``PUBLIC`` requires the separate
public-disclosure right; CASE/CONTRACT/READERS scopes are still explicit grants
but only require a current private copy.  Every grant retains its base draft.
"""

from __future__ import annotations

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence
from uuid import NAMESPACE_URL, uuid5

from ifrontier.infra.sqlite import news_evidence as evidence_db
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import news_evidence_sources as src
from ifrontier.services.attestation_world import attestation_schema_status
from ifrontier.services.explanations.access import contract_readable_by
from ifrontier.services.news_evidence_sources import (
    EVIDENCE_KINDS,
    SHARING_VISIBILITIES,
    STATUS_CONFLICT,
    STATUS_CONTRACT_LOCKED,
    STATUS_INSUFFICIENT_EVIDENCE,
    STATUS_INVALID,
    STATUS_OK,
    STATUS_UNAUTHORIZED,
    STATUS_UNAVAILABLE,
    STATUS_VERSION_NOT_FOUND,
    EvidenceError,
    canonical_json,
    digest,
    earliest,
    identities_match,
    identity_variants,
    is_public_observer,
    iso,
    normalize_identity,
    now_iso,
    parse_dt,
    permission_map,
)

from ifrontier.services.news_evidence_support import *  # noqa: F401,F403


class _DisclosureMixin:
    """Explicit disclosure grants, scope eligibility and public-disclosure rights."""

    def _case_readable(self, observer: object, case_id: object) -> bool:
        if is_public_observer(observer):
            return False
        cid = str(case_id or "").strip()
        if not cid:
            return False
        if not attestation_schema_status()["schema_ready"]:
            # Missing attestation schema: deny without attempting any read/DDL.
            return False
        try:
            self._attestation_service().get_case(observer, cid)
        except Exception:
            return False
        return True

    def _disclosure_applies(self, disclosure: Mapping[str, Any], observer: object) -> bool:
        scope = str(disclosure.get("scope_type") or "").upper()
        if scope == "PUBLIC":
            return True
        if is_public_observer(observer):
            return False
        if scope == "READERS":
            return any(identities_match(observer, r) for r in disclosure.get("reader_ids") or [])
        if scope == "CASE":
            return self._case_readable(observer, disclosure.get("scope_ref"))
        if scope == "CONTRACT":
            return contract_readable_by(observer, disclosure.get("scope_ref"))
        return False

    def _disclosure_right(self, actor: object, item: Mapping[str, Any], *, scope: str) -> tuple[bool, str | None]:
        """Whether the actor may currently release this item under ``scope``.

        ``PUBLIC`` is the separate public-disclosure right (owner/author/
        originator or already-public material).  Limited scopes (CASE,
        CONTRACT, READERS) only require a current private copy (``hold``) and
        are still explicit, recorded grants: a recipient may show their own
        copy to a case/contract, but may not publish it.  Non-public
        attestation statements remain discloseable only through the
        attestation service's own ``disclose_statement`` authority.
        """
        key = "public_disclosure" if scope == "PUBLIC" else "hold"
        try:
            resolved = self._resolve_current_item(actor, item)
        except EvidenceError as exc:
            if exc.status in {STATUS_UNAVAILABLE, STATUS_VERSION_NOT_FOUND}:
                # The immutable snapshot is now the only copy; rely on the
                # right recorded when the version was lawfully held.
                permissions = item.get("permissions") or {}
                if str(item.get("kind") or "") == "attestation_claim":
                    allowed = bool(permissions.get("public_disclosure"))
                else:
                    allowed = bool(permissions.get(key)) or str(item.get("visibility_class") or "") == "PUBLIC"
                return allowed, "snapshot_fallback_source_unavailable" if allowed else exc.status
            return False, exc.status
        permissions = resolved.get("permissions") or {}
        kind = str(item.get("kind") or "")
        if kind == "declaration":
            snapshot = item.get("snapshot") or {}
            allowed = identities_match(actor, snapshot.get("declared_by"))
            return allowed, None if allowed else STATUS_UNAUTHORIZED
        if kind == "attestation_claim":
            allowed = bool(permissions.get("public_disclosure"))
            return allowed, None if allowed else STATUS_UNAUTHORIZED
        allowed = bool(permissions.get(key)) or str(resolved.get("visibility_class") or "") == "PUBLIC"
        return allowed, None if allowed else STATUS_UNAUTHORIZED

    def disclose(
        self,
        pack_id: str,
        *,
        actor_id: str,
        scope_type: str = "PUBLIC",
        scope_ref: str | None = None,
        item_ids: Sequence[str] | None = None,
        reader_ids: Sequence[str] | None = None,
        request_key: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Explicitly disclose selected pack items under a recorded scope.

        The caller chooses the items and scope; this is the explicit
        authorisation.  It records the scope, the base pack digest and the base
        draft (what was disclosed, what stayed hidden) and never mutates news
        ownership, broadcast state or other items.

        ``PUBLIC`` requires the separate public-disclosure right (owner,
        author, publisher, declarant, chat sender, or already-public material):
        an inbox recipient cannot publish someone else's private news here.
        ``CASE``/``CONTRACT``/``READERS`` are limited scopes that only require a
        current private copy (``hold``): a holder may show their own copy to a
        case/contract under an explicit, recorded grant.  Drafts are excluded
        unless explicitly selected; non-public attestation statements must be
        disclosed through the attestation service's own ``disclose_statement``.
        """
        pack = evidence_db.get_pack(pack_id)
        actor = normalize_identity(actor_id)
        if pack is None or not identities_match(actor, pack.get("owner_id")):
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        scope = str(scope_type or "PUBLIC").strip().upper()
        if scope not in SCOPE_TYPES:
            return _err(STATUS_INVALID, "scope_type must be PUBLIC, CASE, CONTRACT or READERS")
        ref = str(scope_ref or "").strip() or None
        readers = _normalize_str_list(reader_ids, name="reader_ids")
        if scope == "PUBLIC":
            ref = None
            readers = []
        elif scope == "READERS":
            if not readers:
                return _err(STATUS_INVALID, "READERS disclosure requires reader_ids")
            ref = None
        else:
            if not ref:
                return _err(STATUS_INVALID, f"{scope} disclosure requires scope_ref")
            if scope == "CASE" and not self._case_readable(actor, ref):
                return _err(STATUS_UNAUTHORIZED, "case not accessible")
            if scope == "CONTRACT" and not contract_readable_by(actor, ref):
                return _err(STATUS_UNAUTHORIZED, "contract not accessible")
        all_items = evidence_db.list_items(pack_id)
        by_id = {str(i["item_id"]): i for i in all_items}
        explicit_ids = [str(i) for i in item_ids] if item_ids is not None else None
        if explicit_ids is not None:
            if any(i not in by_id for i in explicit_ids):
                return _err(STATUS_INVALID, "unknown item_ids for this pack")
            candidates = [by_id[i] for i in explicit_ids]
        else:
            candidates = [i for i in all_items if not i.get("draft")]
        if not candidates:
            return _err(STATUS_INSUFFICIENT_EVIDENCE, "no disclosable evidence items")
        selected: list[dict[str, Any]] = []
        denied: list[str] = []
        for item in candidates:
            allowed, _reason = self._disclosure_right(actor, item, scope=scope)
            if allowed:
                selected.append(item)
            else:
                denied.append(str(item["item_id"]))
        if explicit_ids is not None and denied:
            return _err(STATUS_UNAUTHORIZED, "actor lacks public-disclosure right for one or more requested items")
        if not selected:
            return _err(STATUS_UNAUTHORIZED, "actor lacks public-disclosure right for the pack items")

        selected_ids = [str(i["item_id"]) for i in selected]
        base_items = {str(i["item_id"]): str(i["content_digest"]) for i in selected}
        hidden_ids = [str(i["item_id"]) for i in all_items if str(i["item_id"]) not in set(selected_ids)]
        business = digest(
            {
                "pack_id": pack["pack_id"],
                "pack_digest": pack["pack_digest"],
                "granted_by": actor,
                "scope_type": scope,
                "scope_ref": ref,
                "reader_ids": sorted(readers),
                "items": [{"item_id": i["item_id"], "content_digest": i["content_digest"]} for i in selected],
            }
        )
        rkey = str(request_key or "").strip() or f"auto:{business}"
        existing = evidence_db.find_disclosure_by_key(actor, rkey)
        if existing is not None:
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different disclosure")
            return {
                "ok": True,
                "status": STATUS_OK,
                "disclosure": _disclosure_owner_view(existing),
                "disclosed_item_ids": list(existing.get("item_ids") or []),
                "idempotent": True,
            }
        disclosure_id = str(uuid5(NAMESPACE_URL, f"ifrontier:news-evidence:disclosure:{actor}:{rkey}"))
        row = {
            "disclosure_id": disclosure_id,
            "pack_id": pack["pack_id"],
            "granted_by": actor,
            "scope_type": scope,
            "scope_ref": ref,
            "reader_ids_json": readers,
            "item_ids_json": selected_ids,
            "base_pack_digest": pack["pack_digest"],
            "base_items_json": base_items,
            "base_draft_json": {
                "pack_digest": pack["pack_digest"],
                "pack_item_count": len(all_items),
                "disclosed_item_ids": selected_ids,
                "disclosed_items": [
                    {
                        "item_id": i["item_id"],
                        "evidence_key": i["evidence_key"],
                        "version_id": _version_id(i),
                        "content_digest": i["content_digest"],
                        "source_group": i.get("source_group"),
                    }
                    for i in selected
                ],
                "hidden_item_ids": hidden_ids,
                "hidden_item_count": len(hidden_ids),
                "note": (
                    "Base draft retained for audit: only disclosed_items are released under this "
                    "grant; hidden_item_ids (drafts/other items) are never exposed by this grant."
                ),
            },
            "granted_at": self._now_iso(now),
            "request_key": rkey,
            "request_digest": business,
            "metadata_json": {"selected_count": len(selected_ids), "scope": scope},
        }
        try:
            evidence_db.insert_disclosure(row)
        except Exception:
            existing = evidence_db.find_disclosure_by_key(actor, rkey)
            if existing is None:
                raise
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different disclosure")
            return {
                "ok": True,
                "status": STATUS_OK,
                "disclosure": _disclosure_owner_view(existing),
                "disclosed_item_ids": list(existing.get("item_ids") or []),
                "idempotent": True,
            }
        stored = evidence_db.get_disclosure(disclosure_id) or row
        return {
            "ok": True,
            "status": STATUS_OK,
            "disclosure": _disclosure_owner_view(stored),
            "disclosed_item_ids": selected_ids,
            "hidden_item_ids": hidden_ids,
            "idempotent": False,
        }


# Re-export the pure permission helper for tests / future callers.
permissions_for = permission_map
