"""Attestation case adapter: pack -> per-item working papers + manifests.

Mixin for :class:`NewsEvidenceService`.  It only calls the existing public
``AttestationService.submit_material`` interface; per-item visibility, audited
manifests, draft withholding and idempotent request keys live here.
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


class _CaseAdapterMixin:
    """Submit an evidence pack into an attestation case and build challenge indexes."""

    def _map_attestation_error(self, exc: BaseException) -> str:
        name = type(exc).__name__
        if name in {"AttestationNotFoundError"}:
            return STATUS_UNAUTHORIZED
        if name in {"AttestationConflictError"}:
            return STATUS_CONFLICT
        if name in {"AttestationValidationError"}:
            return STATUS_INVALID
        return STATUS_UNAVAILABLE

    @staticmethod
    def _item_material_text(item: Mapping[str, Any]) -> str:
        snapshot = item.get("snapshot") or {}
        kind = str(item.get("kind") or "")
        if kind == "news_variant":
            return str(snapshot.get("text") or "")
        if kind == "receipt":
            pieces = [f"交易凭证 {snapshot.get('event_type')} @ {snapshot.get('occurred_at')}"]
            if snapshot.get("contract_title"):
                pieces.append(f"合约：{snapshot.get('contract_title')}")
            if snapshot.get("contract_id"):
                pieces.append(f"contract_id={snapshot.get('contract_id')}")
            pieces.append(f"event_id={snapshot.get('event_id')}")
            return "；".join(pieces)
        if kind == "attestation_claim":
            summary = str(snapshot.get("public_summary") or "").strip()
            base = f"{snapshot.get('proposition_text') or ''} => {snapshot.get('conclusion') or ''}".strip()
            return f"{summary}\n{base}".strip() if summary else base
        if kind == "chat_message":
            return str(snapshot.get("content") or "")
        if kind == "declaration":
            return str(snapshot.get("text") or "")
        return ""

    @staticmethod
    def _item_material_content(
        item: Mapping[str, Any],
        pack: Mapping[str, Any],
        *,
        signals: Sequence[str] | None = None,
        submitted_by: str | None = None,
    ) -> dict[str, Any]:
        snapshot = dict(item.get("snapshot") or {})
        content: dict[str, Any] = {
            "schema": "news_evidence.material.v1",
            "pack_id": pack["pack_id"],
            "pack_digest": pack["pack_digest"],
            "case_id": pack.get("case_id"),
            "item_id": item["item_id"],
            "position": int(item.get("position") or 0),
            "label": item.get("label") or "",
            "kind": item["kind"],
            "evidence_key": item["evidence_key"],
            "version_id": _version_id(item),
            "content_digest": item["content_digest"],
            "text_digest": item.get("text_digest"),
            "source_group": item.get("source_group"),
            "source_group_source": item.get("source_group_source") or "derived",
            "visibility_class": item.get("visibility_class") or "PRIVATE",
            "sharing": item.get("sharing") or "CASE",
            "assertion_only": bool(item.get("assertion_only")),
            "not_a_fact": bool(item.get("assertion_only")),
            "permissions_at_submission": dict(item.get("permissions") or {}),
            "permission_basis_at_submission": list(item.get("permission_basis") or []),
            "obtained_at": item.get("obtained_at"),
            "delivered_at": item.get("delivered_at"),
            "disclosed_at": item.get("disclosed_at"),
            "source_public": str(item.get("visibility_class") or "") == "PUBLIC",
            "snapshot": snapshot,
            "facts_established": [],
            "truth_status": "NOT_ADJUDICATED",
            "note": (
                "Immutable version snapshot submitted as a working paper. It does not assert a "
                "world/company fact; same-source versions are grouped, not independent corroboration."
            ),
        }
        if signals:
            normalized = sorted({str(s).strip().lower() for s in signals if str(s or "").strip()})
            if normalized:
                content["signals"] = normalized
                content["submitter_review_signals"] = {
                    "provided_by": submitted_by,
                    "note": (
                        "Adapter-facing metadata supplied by the submitting party for the offline "
                        "deterministic adapter; it is not a fact asserted by the evidence module."
                    ),
                }
        return content

    @staticmethod
    def _manifest_content(
        *,
        audience: str,
        pack: Mapping[str, Any],
        items: Sequence[Mapping[str, Any]],
        item_materials: Mapping[str, str],
        submitted_by: str,
    ) -> dict[str, Any]:
        dedupe = _dedupe(items)
        entries = []
        for item in items:
            entries.append(
                {
                    "item_id": item["item_id"],
                    "position": int(item.get("position") or 0),
                    "label": item.get("label") or "",
                    "kind": item["kind"],
                    "evidence_key": item["evidence_key"],
                    "version_id": _version_id(item),
                    "content_digest": item["content_digest"],
                    "source_group": item.get("source_group"),
                    "sharing": item.get("sharing"),
                    "assertion_only": bool(item.get("assertion_only")),
                    "obtained_at": item.get("obtained_at"),
                    "disclosed_at": item.get("disclosed_at"),
                    "material_id": item_materials.get(item["item_id"]),
                    "material_title": f"证据材料[{item.get('label') or item['kind']}] {item['item_id'][:8]}",
                }
            )
        return {
            "schema": "news_evidence.manifest.v1",
            "pack_id": pack["pack_id"],
            "pack_digest": pack["pack_digest"],
            "purpose": pack.get("purpose"),
            "case_id": pack.get("case_id"),
            "audience": audience,
            "submitted_by": submitted_by,
            "item_count": len(entries),
            "items": entries,
            "source_groups": dedupe["source_groups"],
            "dedupe": dedupe["dedupe"],
            "facts_established": [],
            "assertion_only_item_ids": [i["item_id"] for i in items if i.get("assertion_only")],
            "notes": [
                "Same-source retellings/corrections are grouped and are not independent corroboration.",
                "Assertions are recorded statements only; this pack does not write world or company facts.",
                "This index lists only materials authorised for its audience; drafts are never submitted.",
            ],
        }

    def submit_pack_to_case(
        self,
        pack_id: str,
        *,
        case_id: str,
        actor_id: str,
        item_ids: Sequence[str] | None = None,
        request_key: str | None = None,
        adapter_signals: Mapping[str, Sequence[str]] | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Submit an evidence pack into an attestation case as working papers.

        Each submitted item becomes one ``attestation_materials`` row through
        the existing ``submit_material`` interface.  Its material visibility is
        derived from the item's pack sharing:

        * ``CASE``          -> ``CASE_PARTIES`` (case readers)
        * ``REVIEWER_ONLY`` -> ``REVIEWER_ONLY`` (independent reviewer + submitter)
        * ``SERVICE_ONLY``  -> ``SERVICE_ONLY`` (issuing service + submitter)
        * ``PRIVATE``       -> ``PRIVATE`` (submitter + explicit readers)
        * ``WITHHOLD``/draft -> never submitted (kept in the pack as working paper)

        A case-visible manifest lists only case-visible items; a separate
        reviewer manifest exists when reviewer-only items are present.  Drafts,
        reviewer-only items and their digests never enter the case manifest.
        ``adapter_signals`` is optional adapter-facing metadata for the offline
        deterministic adapter; it is recorded as submitter-supplied, not a fact.
        """
        pack = evidence_db.get_pack(pack_id)
        actor = normalize_identity(actor_id)
        if pack is None or not identities_match(actor, pack.get("owner_id")):
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        cid = str(case_id or "").strip()
        if not cid:
            return _err(STATUS_INVALID, "case_id is required")
        if pack.get("case_id") and str(pack.get("case_id")) != cid:
            return _err(STATUS_CONFLICT, "evidence pack was built for a different case")
        all_items = evidence_db.list_items(pack_id)
        by_id = {str(i["item_id"]): i for i in all_items}
        if item_ids is not None:
            selected_ids = [str(i) for i in item_ids]
            unknown = [i for i in selected_ids if i not in by_id]
            if unknown:
                return _err(STATUS_INVALID, "unknown item_ids for this pack")
            selected = [by_id[i] for i in selected_ids]
        else:
            selected = list(all_items)
        shareable = [i for i in selected if not i.get("draft") and str(i.get("sharing") or "CASE") != "WITHHOLD"]
        if not shareable:
            return _err(STATUS_INSUFFICIENT_EVIDENCE, "no case-submittable evidence items (drafts/withheld only)")
        withheld_ids = [str(i["item_id"]) for i in selected if i not in shareable]

        signal_map: dict[str, list[str]] = {}
        for item_id, values in (adapter_signals or {}).items():
            if item_id not in {str(i["item_id"]) for i in shareable}:
                return _err(STATUS_INVALID, "adapter_signals references an item not submitted")
            signal_map[str(item_id)] = sorted({str(v).strip().lower() for v in values if str(v or "").strip()})

        business = digest(
            {
                "pack_id": pack["pack_id"],
                "pack_digest": pack["pack_digest"],
                "case_id": cid,
                "submitted_by": actor,
                "items": [
                    {
                        "item_id": i["item_id"],
                        "content_digest": i["content_digest"],
                        "sharing": i.get("sharing"),
                        "authorized_readers": list(i.get("authorized_readers") or []),
                        "signals": signal_map.get(str(i["item_id"]), []),
                    }
                    for i in shareable
                ],
            }
        )
        rkey = str(request_key or "").strip() or f"auto:{business}"
        existing = evidence_db.find_submission(pack_id=pack["pack_id"], case_id=cid, submitted_by=actor, request_key=rkey)
        if existing is not None:
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different case submission")
            return self._submission_result(existing, idempotent=True)

        svc = self._attestation_service()
        now_dt = parse_dt(now if now is not None else self._now)
        item_map: dict[str, str] = {}
        item_material_ids: list[str] = []
        material_ids: list[str] = []
        try:
            for item in shareable:
                item_id = str(item["item_id"])
                visibility = SHARING_VISIBILITIES.get(str(item.get("sharing") or "CASE"), "CASE_PARTIES")
                if visibility is None:
                    continue
                signals = signal_map.get(item_id)
                content = self._item_material_content(item, pack, signals=signals, submitted_by=actor)
                material_key = "news-evidence:" + digest(
                    {
                        "pack_id": pack["pack_id"],
                        "pack_digest": pack["pack_digest"],
                        "case_id": cid,
                        "item_id": item_id,
                        "visibility": visibility,
                        "readers": list(item.get("authorized_readers") or []),
                        "signals": signals or [],
                    }
                )[:28]
                submitted = svc.submit_material(
                    case_id=cid,
                    actor_id=actor,
                    title=f"证据材料[{item.get('label') or item['kind']}] {item_id[:8]}",
                    text=self._item_material_text(item),
                    content=content,
                    visibility=visibility,
                    authorized_readers=list(item.get("authorized_readers") or []) or None,
                    request_key=material_key,
                    related_ref=pack["pack_id"],
                    now=now_dt,
                )
                material_id = str(submitted["material_id"])
                item_map[item_id] = material_id
                item_material_ids.append(material_id)
                material_ids.append(material_id)
            case_items = [i for i in shareable if str(i.get("sharing") or "CASE") == "CASE"]
            reviewer_only = [i for i in shareable if str(i.get("sharing") or "CASE") == "REVIEWER_ONLY"]
            service_only = [i for i in shareable if str(i.get("sharing") or "CASE") == "SERVICE_ONLY"]
            private_items = [i for i in shareable if str(i.get("sharing") or "CASE") == "PRIVATE"]
            manifests: dict[str, Any] = {}
            if case_items:
                manifests["CASE"] = self._submit_manifest(
                    svc,
                    case_id=cid,
                    actor_id=actor,
                    pack=pack,
                    audience="CASE",
                    items=case_items,
                    item_materials=item_map,
                    visibility="CASE_PARTIES",
                    readers=sorted({r for i in case_items for r in (i.get("authorized_readers") or [])}),
                    now_dt=now_dt,
                )
                material_ids.append(manifests["CASE"]["material_id"])
            if reviewer_only:
                reviewer_items = case_items + reviewer_only
                manifests["REVIEWER"] = self._submit_manifest(
                    svc,
                    case_id=cid,
                    actor_id=actor,
                    pack=pack,
                    audience="REVIEWER",
                    items=reviewer_items,
                    item_materials=item_map,
                    visibility="REVIEWER_ONLY",
                    readers=sorted({r for i in reviewer_items for r in (i.get("authorized_readers") or [])}),
                    now_dt=now_dt,
                )
                material_ids.append(manifests["REVIEWER"]["material_id"])
            if service_only:
                service_items = case_items + service_only
                manifests["SERVICE"] = self._submit_manifest(
                    svc,
                    case_id=cid,
                    actor_id=actor,
                    pack=pack,
                    audience="SERVICE",
                    items=service_items,
                    item_materials=item_map,
                    visibility="SERVICE_ONLY",
                    readers=sorted({r for i in service_items for r in (i.get("authorized_readers") or [])}),
                    now_dt=now_dt,
                )
                material_ids.append(manifests["SERVICE"]["material_id"])
            _ = private_items  # private materials are reachable only by submitter/readers
        except Exception as exc:
            return {
                "ok": False,
                "status": self._map_attestation_error(exc),
                "reason": f"attestation material submission failed: {type(exc).__name__}",
                "partial_item_material_map": item_map,
                "partial_material_ids": material_ids,
            }

        submission_id = str(
            uuid5(NAMESPACE_URL, f"ifrontier:news-evidence:submission:{pack['pack_id']}:{cid}:{actor}:{rkey}")
        )
        row = {
            "submission_id": submission_id,
            "pack_id": pack["pack_id"],
            "case_id": cid,
            "submitted_by": actor,
            "request_key": rkey,
            "request_digest": business,
            "submitted_at": self._now_iso(now),
            "pack_digest": pack["pack_digest"],
            "material_ids_json": material_ids,
            "manifests_json": manifests,
            "item_material_map_json": item_map,
            "metadata_json": {
                "submitted_item_ids": [str(i["item_id"]) for i in shareable],
                "withheld_item_ids": withheld_ids,
                "adapter_annotated_item_ids": sorted(signal_map),
                "audience_counts": {
                    "CASE": len(case_items),
                    "REVIEWER_ONLY": len(reviewer_only),
                    "SERVICE_ONLY": len(service_only),
                    "PRIVATE": len(private_items),
                },
            },
        }
        try:
            evidence_db.insert_submission(row)
        except Exception:
            existing = evidence_db.find_submission(
                pack_id=pack["pack_id"], case_id=cid, submitted_by=actor, request_key=rkey
            )
            if existing is None:
                raise
            return self._submission_result(existing, idempotent=True)
        stored = evidence_db.get_submission(submission_id)
        return self._submission_result(stored or row, idempotent=False)

    def _submit_manifest(
        self,
        svc: Any,
        *,
        case_id: str,
        actor_id: str,
        pack: Mapping[str, Any],
        audience: str,
        items: Sequence[Mapping[str, Any]],
        item_materials: Mapping[str, str],
        visibility: str,
        readers: Sequence[str],
        now_dt: Any,
    ) -> dict[str, Any]:
        content = self._manifest_content(
            audience=audience,
            pack=pack,
            items=items,
            item_materials=item_materials,
            submitted_by=actor_id,
        )
        labels = {"CASE": "案件可见", "REVIEWER": "复核人完整", "SERVICE": "服务方完整"}
        template = "news-evidence:" + digest(
            {
                "pack_id": pack["pack_id"],
                "pack_digest": pack["pack_digest"],
                "case_id": case_id,
                "audience": audience,
                "items": [i["item_id"] for i in items],
                "readers": list(readers),
            }
        )[:28]
        submitted = svc.submit_material(
            case_id=case_id,
            actor_id=actor_id,
            title=f"证据包索引 {pack['pack_id'][:8]}（{labels.get(audience, audience)}）",
            text=(
                f"证据包 {pack['pack_id']}：{len(items)} 项材料、{content['dedupe']['unique_source_groups']} 个来源组"
                f"（同源材料不重复计为独立证据）。本索引仅列出本受众可读材料；底稿不在此列。"
            ),
            content=content,
            visibility=visibility,
            authorized_readers=list(readers) or None,
            request_key=template,
            related_ref=pack["pack_id"],
            now=now_dt,
        )
        return {
            "material_id": str(submitted["material_id"]),
            "audience": audience,
            "item_ids": [str(i["item_id"]) for i in items],
            "visibility": visibility,
            "idempotent": bool(submitted.get("idempotent")),
        }

    @staticmethod
    def _submission_result(row: Mapping[str, Any], *, idempotent: bool) -> dict[str, Any]:
        metadata = dict(row.get("metadata_json") or {})
        item_map = dict(row.get("item_material_map_json") or {})
        manifests = dict(row.get("manifests_json") or {})
        return {
            "ok": True,
            "status": STATUS_OK,
            "submission_id": row["submission_id"],
            "pack_id": row["pack_id"],
            "pack_digest": row["pack_digest"],
            "case_id": row["case_id"],
            "submitted_by": row["submitted_by"],
            "submitted_at": row.get("submitted_at"),
            "material_ids": list(row.get("material_ids_json") or []),
            "item_material_map": item_map,
            "manifests": manifests,
            "submitted_item_ids": list(metadata.get("submitted_item_ids") or item_map.keys()),
            "withheld_item_ids": list(metadata.get("withheld_item_ids") or []),
            "adapter_annotated_item_ids": list(metadata.get("adapter_annotated_item_ids") or []),
            "audience_counts": dict(metadata.get("audience_counts") or {}),
            "idempotent": bool(idempotent),
        }

    def challenge_material_spec(
        self,
        pack_id: str,
        *,
        actor_id: str,
        grounds: str = "",
        now: object | None = None,
    ) -> dict[str, Any]:
        """Build one ``submit_challenge(materials=[...])`` spec for a pack.

        The summary lists only case-visible items (never reviewer-only items,
        private material or drafts) and only version ids/digests/source groups.
        It does not expand reader access; use ``submit_pack_to_case`` first so
        the referenced materials exist in the case record.
        """
        unavailable = _schema_ready_or_not_initialized("news_evidence")
        if unavailable is not None:
            return unavailable
        pack = evidence_db.get_pack(pack_id)
        if pack is None or not identities_match(actor_id, pack.get("owner_id")):
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        items = [
            i
            for i in evidence_db.list_items(pack_id)
            if not i.get("draft") and str(i.get("sharing") or "CASE") == "CASE"
        ]
        if not items:
            return _err(STATUS_INSUFFICIENT_EVIDENCE, "no case-visible evidence for a challenge summary")
        dedupe = _dedupe(items)
        content = {
            "schema": "news_evidence.challenge_summary.v1",
            "pack_id": pack["pack_id"],
            "pack_digest": pack["pack_digest"],
            "case_id": pack.get("case_id"),
            "submitted_by": normalize_identity(actor_id),
            "grounds": str(grounds or ""),
            "items": [
                {
                    "item_id": i["item_id"],
                    "label": i.get("label") or "",
                    "kind": i["kind"],
                    "version_id": _version_id(i),
                    "content_digest": i["content_digest"],
                    "source_group": i.get("source_group"),
                    "assertion_only": bool(i.get("assertion_only")),
                    "material_id": None,
                }
                for i in items
            ],
            "source_groups": dedupe["source_groups"],
            "dedupe": dedupe["dedupe"],
            "assertion_only_item_ids": [i["item_id"] for i in items if i.get("assertion_only")],
            "facts_established": [],
            "note": (
                "Index only: it lists the case-visible evidence materials already submitted to the "
                "case record. It does not expand reader access; reviewer-only material, private "
                "material and drafts are not listed."
            ),
        }
        return {
            "ok": True,
            "status": STATUS_OK,
            "material": {
                "title": f"迟到的举报：证据包索引 {pack['pack_id'][:8]}",
                "text": str(grounds or "见证据包索引与案件材料。"),
                "content": content,
                "visibility": "CASE_PARTIES",
            },
        }

    # -- contract historical-version bindings ----------------------------
