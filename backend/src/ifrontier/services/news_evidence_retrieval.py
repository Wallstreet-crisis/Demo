"""Evidence pack read side: owner view, scoped disclosure view, trace, search.

Mixin for :class:`NewsEvidenceService`; public methods keep their signatures.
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


class _EvidenceRetrievalMixin:
    """Owner/partial pack reads, source trace and owner-scoped structured search."""

    def _owner_pack_view(self, pack: Mapping[str, Any]) -> dict[str, Any]:
        pack_id = str(pack.get("pack_id") or "")
        items = evidence_db.list_items(pack_id)
        group_info = _dedupe(items)
        item_views = [_item_view(item) for item in items]
        disclosures = [
            _disclosure_owner_view(d) for d in evidence_db.list_disclosures(pack_id=pack_id)
        ]
        submissions = [
            {
                "submission_id": s["submission_id"],
                "case_id": s["case_id"],
                "submitted_by": s["submitted_by"],
                "submitted_at": s["submitted_at"],
                "material_ids": list(s.get("material_ids") or []),
                "item_material_map": dict(s.get("item_material_map") or {}),
                "manifests": dict(s.get("manifests") or {}),
            }
            for s in evidence_db.list_submissions(pack_id=pack_id)
        ]
        bindings = [
            {
                "binding_id": b["binding_id"],
                "contract_id": b["contract_id"],
                "evidence_key": b["evidence_key"],
                "item_id": b["item_id"],
                "version_digest": b["version_digest"],
                "binding_seq": int(b.get("binding_seq") or 1),
                "terms_digest": b.get("terms_digest"),
                "bound_at": b["bound_at"],
            }
            for b in evidence_db.list_bindings_by_pack(pack_id)
        ]
        return {
            "ok": True,
            "status": STATUS_OK,
            "view": "OWNER",
            "pack": {
                "pack_id": pack_id,
                "owner_id": pack["owner_id"],
                "purpose": pack["purpose"],
                "case_id": pack.get("case_id"),
                "contract_id": pack.get("contract_id"),
                "dispute_ref": pack.get("dispute_ref"),
                "title": pack.get("title") or "",
                "summary": pack.get("summary") or "",
                "pack_digest": pack["pack_digest"],
                "item_count": int(pack.get("item_count") or 0),
                "source_group_count": int(pack.get("source_group_count") or 0),
                "independent_group_count": int(pack.get("independent_group_count") or 0),
                "created_at": pack["created_at"],
                "metadata": dict(pack.get("metadata_json") or {}),
            },
            "items": item_views,
            "source_groups": group_info["source_groups"],
            "dedupe": group_info["dedupe"],
            "disclosures": disclosures,
            "submissions": submissions,
            "bindings": bindings,
            "assertion_only_item_ids": [v["item_id"] for v in item_views if v["assertion_only"]],
            "facts_established": [],
            "truth_status": "NOT_ADJUDICATED",
        }

    def get_pack(self, pack_id: str, observer_id: str | None = None, *, include_source_status: bool = False) -> dict[str, Any]:
        """Read a pack: the owner sees everything; others see explicit disclosures only."""
        unavailable = _schema_ready_or_not_initialized("news_evidence")
        if unavailable is not None:
            return unavailable
        pack = evidence_db.get_pack(pack_id)
        if pack is None:
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        actor = normalize_identity(observer_id)
        if identities_match(actor, pack.get("owner_id")):
            view = self._owner_pack_view(pack)
            if include_source_status:
                view = self.trace_pack(pack_id, observer_id)
            return view
        grants = [
            d
            for d in evidence_db.list_disclosures(pack_id=str(pack.get("pack_id") or ""))
            if self._disclosure_applies(d, observer_id)
        ]
        if not grants:
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        items_by_id = {str(i["item_id"]): i for i in evidence_db.list_items(pack["pack_id"])}
        by_item: dict[str, Mapping[str, Any]] = {}
        for grant in sorted(grants, key=lambda d: (str(d.get("granted_at") or ""), str(d.get("disclosure_id") or ""))):
            for item_id in grant.get("item_ids") or []:
                if item_id not in by_item and item_id in items_by_id:
                    by_item[item_id] = grant
        approved_views = []
        for item_id, grant in sorted(
            by_item.items(), key=lambda pair: int(items_by_id[pair[0]].get("position") or 0)
        ):
            view = _item_view(items_by_id[item_id])
            view["disclosure"] = _disclosure_public_view(grant)
            approved_views.append(view)
        return {
            "ok": True,
            "status": STATUS_OK,
            "view": "DISCLOSED_PARTIAL",
            "redacted": True,
            "partial": True,
            "pack": {
                "pack_id": pack["pack_id"],
                "pack_digest": pack["pack_digest"],
                "created_at": pack["created_at"],
            },
            "items": approved_views,
            "disclosed_item_ids": [v["item_id"] for v in approved_views],
            "disclosed_item_count": len(approved_views),
            "disclosures": [_disclosure_public_view(d) for d in grants],
            "facts_established": [],
            "truth_status": "NOT_ADJUDICATED",
        }

    def trace_pack(self, pack_id: str, observer_id: str | None = None) -> dict[str, Any]:
        """Owner-only audit view: version/source checks, groups, drafts and flows.

        It never replaces a referenced version: later corrections appear under
        ``source_check.later_versions`` while the stored digest stays intact.
        ``facts_established`` is always empty; assertion-only items are listed
        as statements only.
        """
        unavailable = _schema_ready_or_not_initialized("news_evidence")
        if unavailable is not None:
            return unavailable
        pack = evidence_db.get_pack(pack_id)
        if pack is None or not identities_match(observer_id, pack.get("owner_id")):
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        items = evidence_db.list_items(pack_id)
        group_info = _dedupe(items)
        trace_items = []
        assertions = []
        unavailable: list[str] = []
        changed: list[str] = []
        for item in items:
            check = src.refresh_item_source(
                item,
                observer_id,
                attestation=self._attestation_service() if item.get("kind") == "attestation_claim" else None,
            )
            view = _item_view(item)
            view["source_check"] = check
            trace_items.append(view)
            if str(check.get("source_status") or "") != STATUS_OK:
                unavailable.append(view["item_id"])
            if check.get("digest_match") is False:
                changed.append(view["item_id"])
            if view["assertion_only"]:
                snapshot = view["snapshot"]
                if item.get("kind") == "attestation_claim":
                    assertions.append(
                        {
                            "item_id": view["item_id"],
                            "kind": "attestation_claim",
                            "declared_by": snapshot.get("issuer_id"),
                            "text": snapshot.get("public_summary") or snapshot.get("proposition_text"),
                            "assertion": snapshot.get("public_summary") or snapshot.get("proposition_text"),
                            "assertion_only": True,
                            "adjudicated": False,
                        }
                    )
                else:
                    statement = snapshot.get("assertion") or {}
                    assertions.append(
                        {
                            "item_id": view["item_id"],
                            "kind": item.get("kind"),
                            "declared_by": statement.get("declared_by"),
                            "text": statement.get("text"),
                            "assertion": statement.get("text"),
                            "assertion_only": True,
                            "adjudicated": False,
                        }
                    )
        unique_groups = group_info["dedupe"]["unique_source_groups"]
        return {
            "ok": True,
            "status": STATUS_OK,
            "view": "TRACE",
            "pack": self._owner_pack_view(pack)["pack"],
            "items": trace_items,
            "source_groups": group_info["source_groups"],
            "dedupe": group_info["dedupe"],
            "disclosures": [
                _disclosure_owner_view(d) for d in evidence_db.list_disclosures(pack_id=pack_id)
            ],
            "submissions": [
                {
                    "submission_id": s["submission_id"],
                    "case_id": s["case_id"],
                    "submitted_by": s["submitted_by"],
                    "submitted_at": s["submitted_at"],
                    "material_ids": list(s.get("material_ids") or []),
                    "item_material_map": dict(s.get("item_material_map") or {}),
                    "manifests": dict(s.get("manifests") or {}),
                }
                for s in evidence_db.list_submissions(pack_id=pack_id)
            ],
            "bindings": [
                {
                    "binding_id": b["binding_id"],
                    "contract_id": b["contract_id"],
                    "evidence_key": b["evidence_key"],
                    "item_id": b["item_id"],
                    "version_digest": b["version_digest"],
                    "binding_seq": int(b.get("binding_seq") or 1),
                    "terms_digest": b.get("terms_digest"),
                    "bound_at": b["bound_at"],
                }
                for b in evidence_db.list_bindings_by_pack(pack_id)
            ],
            "facts_established": [],
            "assertions": assertions,
            "assertion_only_item_ids": [v["item_id"] for v in trace_items if v["assertion_only"]],
            "corroboration": {
                "independent_group_count": unique_groups,
                "independent_corroboration": unique_groups >= 2,
                "same_source_item_count": group_info["dedupe"]["duplicate_items"],
                "warning": None if unique_groups >= 2 else "same_source_only_or_single_source",
                "note": "Same-source retellings/corrections are grouped and never counted as independent corroboration.",
            },
            "source_status": {
                "unavailable_item_ids": unavailable,
                "changed_item_ids": changed,
            },
            "evidence_status": "AVAILABLE" if items else STATUS_INSUFFICIENT_EVIDENCE,
            "version_policy": (
                "Evidence packs store immutable version snapshots; later corrections are reported "
                "as later_versions and never silently replace the referenced version."
            ),
            "truth_status": "NOT_ADJUDICATED",
        }

    # -- structured retrieval --------------------------------------------

    def list_my_evidence(
        self,
        actor_id: str,
        *,
        case_id: str | None = None,
        contract_id: str | None = None,
        purpose: str | None = None,
        kind: str | None = None,
        source_group: str | None = None,
        version_id: str | None = None,
        permission_basis: str | None = None,
        permission: str | None = None,
        since: object | None = None,
        until: object | None = None,
        assertion_only: bool | None = None,
        disclosure: str | None = None,
        include_drafts: bool = True,
        include_content: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Owner-scoped structured query over evidence packs and their items.

        Intended for future secretary retrieval: filter by owner, case,
        contract, source kind, version, acquired-time window, permission basis
        (e.g. ``INBOX``/``OWNERSHIP``/``CONTRACT_PARTY``), same-source group,
        assertion-only flag and disclosure state.  No cross-player search.
        """
        unavailable = _schema_ready_or_not_initialized("news_evidence")
        if unavailable is not None:
            return unavailable
        actor = normalize_identity(actor_id)
        if not actor or is_public_observer(actor):
            return _err(STATUS_UNAUTHORIZED, "evidence search requires an authenticated owner")
        disclosure_filter = str(disclosure or "").strip().upper() or None
        if disclosure_filter not in {None, "PUBLIC", "ANY", "NONE"}:
            return _err(STATUS_INVALID, "disclosure filter must be PUBLIC, ANY or NONE")
        basis_filter = normalize_identity(permission_basis) or None
        permission_filter = normalize_identity(permission) or None
        kind_filter = str(kind or "").strip().lower() or None
        version_filter = str(version_id or "").strip() or None
        group_filter = str(source_group or "").strip() or None
        cid_filter = str(case_id or "").strip() or None
        contract_filter = str(contract_id or "").strip() or None
        purpose_filter = str(purpose or "").strip().upper() or None
        since_iso = iso(since) if since is not None else None
        until_iso = iso(until) if until is not None else None

        candidate_ids: set[str] | None = None
        if cid_filter is not None:
            candidate_ids = {p["pack_id"] for p in evidence_db.list_packs(owner_id=actor, case_id=cid_filter)}
            for sub in evidence_db.list_submissions(case_id=cid_filter):
                owner_pack = evidence_db.get_pack(sub["pack_id"])
                if owner_pack is not None and identities_match(actor, owner_pack.get("owner_id")):
                    candidate_ids.add(sub["pack_id"])
        if contract_filter is not None:
            ids = {p["pack_id"] for p in evidence_db.list_packs(owner_id=actor, contract_id=contract_filter)}
            for binding in evidence_db.list_bindings(contract_id=contract_filter):
                owner_pack = evidence_db.get_pack(binding["pack_id"])
                if owner_pack is not None and identities_match(actor, owner_pack.get("owner_id")):
                    ids.add(binding["pack_id"])
            candidate_ids = ids if candidate_ids is None else (candidate_ids & ids)
        packs = evidence_db.list_packs(
            owner_id=actor,
            case_id=cid_filter if candidate_ids is None else None,
            contract_id=contract_filter if candidate_ids is None else None,
            purpose=None if candidate_ids is not None else purpose_filter,
            since=since_iso,
            until=until_iso,
            limit=500,
        )
        if candidate_ids is not None:
            packs = [p for p in packs if p["pack_id"] in candidate_ids]
            if purpose_filter is not None:
                packs = [p for p in packs if p.get("purpose") == purpose_filter]
        matched_items: list[dict[str, Any]] = []
        matched_packs: list[dict[str, Any]] = []
        for pack in packs:
            pack_id = pack["pack_id"]
            pack_public_items: set[str] = set()
            pack_any_items: set[str] = set()
            if disclosure_filter in {"PUBLIC", "NONE", "ANY"}:
                for grant in evidence_db.list_disclosures(pack_id=pack_id):
                    ids = set(grant.get("item_ids") or [])
                    pack_any_items |= ids
                    if str(grant.get("scope_type") or "").upper() == "PUBLIC":
                        pack_public_items |= ids
            pack_hits: list[dict[str, Any]] = []
            remaining = int(limit) - len(matched_items)
            for item in evidence_db.list_items(pack_id):
                if not include_drafts and item.get("draft"):
                    continue
                if kind_filter and str(item.get("kind") or "") != kind_filter:
                    continue
                if group_filter and str(item.get("source_group") or "") != group_filter:
                    continue
                if version_filter and _version_id(item) != version_filter:
                    continue
                if assertion_only is not None and bool(item.get("assertion_only")) != bool(assertion_only):
                    continue
                if basis_filter:
                    bases = {normalize_identity(b) for b in item.get("permission_basis") or []}
                    if basis_filter not in bases:
                        continue
                if permission_filter:
                    perms = item.get("permissions") or {}
                    if permission_filter in perms:
                        if not perms.get(permission_filter):
                            continue
                    else:
                        bases = {normalize_identity(b) for b in item.get("permission_basis") or []}
                        if permission_filter not in bases:
                            continue
                item_id = str(item.get("item_id") or "")
                if disclosure_filter == "PUBLIC" and item_id not in pack_public_items:
                    continue
                if disclosure_filter == "NONE" and item_id in pack_any_items:
                    continue
                if disclosure_filter == "ANY" and item_id not in pack_any_items:
                    continue
                stamp = item.get("obtained_at") or pack.get("created_at")
                if since_iso and (not stamp or str(stamp) < since_iso):
                    continue
                if until_iso and (not stamp or str(stamp) > until_iso):
                    continue
                summary = _item_view(item)
                if not include_content:
                    summary.pop("snapshot", None)
                summary["pack"] = {
                    "pack_id": pack_id,
                    "title": pack.get("title") or "",
                    "purpose": pack.get("purpose"),
                    "case_id": pack.get("case_id"),
                    "contract_id": pack.get("contract_id"),
                    "pack_digest": pack["pack_digest"],
                }
                pack_hits.append(summary)
                if len(pack_hits) >= remaining:
                    break
            if pack_hits:
                matched_packs.append(
                    {
                        "pack_id": pack_id,
                        "purpose": pack.get("purpose"),
                        "case_id": pack.get("case_id"),
                        "contract_id": pack.get("contract_id"),
                        "title": pack.get("title") or "",
                        "pack_digest": pack["pack_digest"],
                        "created_at": pack.get("created_at"),
                        "item_count": int(pack.get("item_count") or 0),
                        "source_group_count": int(pack.get("source_group_count") or 0),
                        "independent_group_count": int(pack.get("independent_group_count") or 0),
                        "matched_item_count": len(pack_hits),
                    }
                )
                matched_items.extend(pack_hits)
            if len(matched_items) >= int(limit):
                matched_items = matched_items[: int(limit)]
                break
        return {
            "ok": True,
            "status": STATUS_OK,
            "packs": matched_packs,
            "items": matched_items[: int(limit)],
            "total_items": len(matched_items[: int(limit)]),
            "filters": {
                "owner_id": actor,
                "case_id": cid_filter,
                "contract_id": contract_filter,
                "purpose": purpose_filter,
                "kind": kind_filter,
                "source_group": group_filter,
                "version_id": version_filter,
                "permission_basis": basis_filter,
                "permission": permission_filter,
                "since": since_iso,
                "until": until_iso,
                "assertion_only": assertion_only,
                "disclosure": disclosure_filter,
                "include_drafts": bool(include_drafts),
            },
        }

    def search_holdings(
        self,
        actor_id: str,
        *,
        basis: str | None = None,
        card_id: str | None = None,
        variant_id: str | None = None,
        source_group: str | None = None,
        since: object | None = None,
        until: object | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Structured, read-only query over the actor's existing private holdings.

        This is the secretary-facing bridge to the existing news inbox/ownership
        records; it never creates a second inventory.
        """
        actor = normalize_identity(actor_id)
        if not actor or is_public_observer(actor):
            return _err(STATUS_UNAUTHORIZED, "holdings search requires an authenticated owner")
        try:
            holdings = src.search_holdings(
                actor,
                basis=basis,
                card_id=card_id,
                variant_id=variant_id,
                source_group=source_group,
                since=since,
                until=until,
                limit=limit,
            )
        except EvidenceError as exc:
            return _err(exc.status, exc.reason)
        return {"ok": True, "status": STATUS_OK, "holdings": holdings, "count": len(holdings)}

    # -- attestation case adapter ----------------------------------------
