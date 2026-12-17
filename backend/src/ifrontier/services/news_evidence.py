"""Narrow evidence-reference module for private intelligence and receipts.

Design reference: 设计 18 E01 §1-§10 and E02 §2 ("情报证据材料与权限关联").

This module keeps the public entry point ``NewsEvidenceService`` and the
status constants.  The implementation is split by responsibility:

* ``news_evidence_support``       - tiny shared validation/view helpers
* ``news_evidence_retrieval``     - owner view, scoped view, trace, search
* ``news_evidence_case_adapter``  - attestation case material/manifest adapter
* ``news_evidence_contracts``     - immutable contract version bindings
* ``news_evidence_disclosure``    - explicit scoped disclosure
* ``news_evidence_sources``       - read-only resolution over existing records

What this module is NOT
-----------------------
* It does **not** create a second intelligence inventory: every item is
  resolved from an existing authoritative row.  The snapshot stored inside a
  pack is the immutable "version snapshot" required so later resale/correction
  cannot silently rewrite what was referenced; it is only reachable through
  pack/case/contract/disclosure authorisation.
* It does **not** write world facts or company facts.  ``trace_pack`` keeps
  ``facts_established`` empty and flags statement-only items.
* It does **not** modify news ownership, inbox deliveries, purchase rights,
  contract execution/ledger or attestation state (the only external writes are
  the explicit ``submit_material`` calls and self-recorded declarations).
* It does **not** add a contract DSL syntax or an HTTP route.

Permission model (independent rights, never implied by one another)
-------------------------------------------------------------------
``read``                  the observer may read this version right now
``hold``                  a private copy/possession basis exists (owner, inbox,
                          author, publisher, contract party, controller, ...)
``formal_verification``   may be submitted to an attestation case; still
                          requires an explicit ``submit_pack_to_case`` call and
                          the case's own submitter authorisation
``contract_reference``    may be bound into a contract; still requires an
                          explicit ``bind_to_contract`` call and contract
                          party status
``public_disclosure``     may be explicitly released as ``PUBLIC``; never
                          automatic and never implied by submission/binding
``resale``                current owner of the news card only; evidence
                          submission/binding never changes ownership

``disclose`` scopes are explicit grants: ``PUBLIC`` requires the separate
public-disclosure right (owner/author/originator or already-public material),
while ``CASE``/``CONTRACT``/``READERS`` only require a current private copy
(``hold``) and are still recorded with their scope and base draft.  A recipient
may therefore show their own copy inside a case/contract, but cannot publish it;
non-public attestation statements remain governed by ``disclose_statement``.

Statuses (never leak existence): ``UNAUTHORIZED`` (same answer for forbidden
and missing protected targets), ``VERSION_NOT_FOUND``, ``UNAVAILABLE``,
``INSUFFICIENT_EVIDENCE``, ``CONTRACT_LOCKED``, ``CONFLICT``, ``INVALID``.
"""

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


from ifrontier.services.news_evidence_case_adapter import _CaseAdapterMixin  # noqa: E402
from ifrontier.services.news_evidence_contracts import _ContractEvidenceMixin  # noqa: E402
from ifrontier.services.news_evidence_disclosure import _DisclosureMixin  # noqa: E402
from ifrontier.services.news_evidence_retrieval import _EvidenceRetrievalMixin  # noqa: E402

__all__ = [
    "NewsEvidenceService",
    "EvidenceError",
    "STATUS_OK",
    "STATUS_UNAUTHORIZED",
    "STATUS_VERSION_NOT_FOUND",
    "STATUS_UNAVAILABLE",
    "STATUS_INSUFFICIENT_EVIDENCE",
    "STATUS_CONTRACT_LOCKED",
    "STATUS_CONFLICT",
    "STATUS_INVALID",
    "EVIDENCE_KINDS",
]


class NewsEvidenceService(
    _EvidenceRetrievalMixin,
    _CaseAdapterMixin,
    _ContractEvidenceMixin,
    _DisclosureMixin,
):
    """Evidence references, packs, case/contract adapters and disclosures."""

    def __init__(
        self,
        *,
        event_store: SqliteEventStore | None = None,
        attestation: Any | None = None,
        now: object | None = None,
    ) -> None:
        self._event_store = event_store
        self._attestation = attestation
        self._now = now

    # -- internal plumbing ------------------------------------------------

    def _now_iso(self, now: object | None = None) -> str:
        return now_iso(now if now is not None else self._now)

    def _attestation_service(self) -> Any:
        if self._attestation is None:
            from ifrontier.services.attestation_services import AttestationService

            # Read model default: never register the default world from a
            # query path.  The explicit room world initialisation owns that.
            self._attestation = AttestationService(
                event_store=self._event_store, ensure_defaults=False
            )
        return self._attestation

    def _resolve_spec(self, actor_id: object, spec: Mapping[str, Any], now_dt: str) -> dict[str, Any]:
        if not isinstance(spec, Mapping):
            raise EvidenceError(STATUS_INVALID, "evidence item spec must be an object")
        kind = str(spec.get("kind") or "").strip().lower()
        if not kind:
            if spec.get("variant_id") or spec.get("delivery_id"):
                kind = "news_variant"
            elif spec.get("event_id") or spec.get("right_event_id"):
                kind = "receipt"
            elif spec.get("claim_id"):
                kind = "attestation_claim"
            elif spec.get("message_id"):
                kind = "chat_message"
            elif spec.get("declaration_id"):
                kind = "declaration"
            else:
                raise EvidenceError(STATUS_INVALID, "cannot infer evidence item kind")
        if kind not in EVIDENCE_KINDS:
            raise EvidenceError(STATUS_INVALID, f"unknown evidence item kind: {kind}")
        if kind == "news_variant":
            item = src.resolve_news_variant(
                actor_id,
                variant_id=spec.get("variant_id"),
                card_id=spec.get("card_id"),
                delivery_id=spec.get("delivery_id"),
                now=now_dt,
            )
        elif kind == "receipt":
            item = src.resolve_receipt(
                actor_id,
                event_id=spec.get("event_id"),
                right_event_id=spec.get("right_event_id"),
                now=now_dt,
            )
        elif kind == "attestation_claim":
            item = src.resolve_claim(
                actor_id,
                claim_id=spec.get("claim_id"),
                now=now_dt,
                attestation=self._attestation_service(),
            )
        elif kind == "chat_message":
            item = src.resolve_chat_message(actor_id, message_id=spec.get("message_id"), now=now_dt)
        else:  # declaration
            if spec.get("declaration_id"):
                item = src.resolve_declaration_ref(actor_id, declaration_id=spec.get("declaration_id"))
            elif spec.get("text") is not None:
                declared = self.declare(
                    actor_id,
                    text=str(spec.get("text") or ""),
                    declared_by=spec.get("declared_by"),
                    declared_at=spec.get("declared_at") or now_dt,
                    subject_ref=spec.get("subject_ref"),
                    source_ref=spec.get("source_ref"),
                    request_key=spec.get("request_key"),
                    now=now_dt,
                )
                if not declared.get("ok"):
                    raise EvidenceError(str(declared.get("status") or STATUS_UNAUTHORIZED), str(declared.get("reason") or ""))
                item = declared["item"]
            else:
                raise EvidenceError(STATUS_INVALID, "declaration item requires declaration_id or text")
        group, group_source = src.resolve_source_group_override(spec.get("source_group"), item["source_group"])
        item["source_group"] = group
        item["source_group_source"] = group_source
        item["snapshot"]["source_group"] = group
        return item

    def _resolve_current_item(self, actor: object, item: Mapping[str, Any]) -> dict[str, Any]:
        """Re-resolve a stored item against the live source for ``actor``."""
        snapshot = item.get("snapshot") or {}
        kind = str(item.get("kind") or "")
        if kind == "news_variant":
            return src.resolve_news_variant(
                actor,
                variant_id=snapshot.get("variant_id"),
                card_id=snapshot.get("card_id"),
                now=self._now_iso(),
            )
        if kind == "receipt":
            return src.resolve_receipt(actor, event_id=snapshot.get("event_id"), now=self._now_iso())
        if kind == "attestation_claim":
            return src.resolve_claim(
                actor,
                claim_id=snapshot.get("claim_id"),
                now=self._now_iso(),
                attestation=self._attestation_service(),
            )
        if kind == "chat_message":
            return src.resolve_chat_message(actor, message_id=snapshot.get("message_id"), now=self._now_iso())
        if kind == "declaration":
            return src.resolve_declaration_ref(actor, declaration_id=snapshot.get("declaration_id"))
        raise EvidenceError(STATUS_INVALID, "unsupported evidence item kind")

    # -- reference (read-only preview) -----------------------------------

    def reference_variant(
        self,
        actor_id: str,
        *,
        variant_id: str | None = None,
        card_id: str | None = None,
        delivery_id: str | None = None,
        source_group: str | None = None,
    ) -> dict[str, Any]:
        """Resolve one specific intelligence version the actor may hold/read."""
        try:
            item = self._resolve_spec(
                actor_id,
                {
                    "kind": "news_variant",
                    "variant_id": variant_id,
                    "card_id": card_id,
                    "delivery_id": delivery_id,
                    "source_group": source_group,
                },
                self._now_iso(),
            )
        except EvidenceError as exc:
            return _err(exc.status, exc.reason)
        return {"ok": True, "status": STATUS_OK, "item": item}

    def reference_receipt(
        self,
        actor_id: str,
        *,
        event_id: str | None = None,
        right_event_id: str | None = None,
        source_group: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a contract/ledger/right receipt the actor may read."""
        try:
            item = self._resolve_spec(
                actor_id,
                {
                    "kind": "receipt",
                    "event_id": event_id,
                    "right_event_id": right_event_id,
                    "source_group": source_group,
                },
                self._now_iso(),
            )
        except EvidenceError as exc:
            return _err(exc.status, exc.reason)
        return {"ok": True, "status": STATUS_OK, "item": item}

    def reference_claim(
        self, actor_id: str, *, claim_id: str, source_group: str | None = None
    ) -> dict[str, Any]:
        """Resolve an attestation statement through its public read interface."""
        unavailable = _schema_ready_or_not_initialized("attestation")
        if unavailable is not None:
            return unavailable
        try:
            item = self._resolve_spec(
                actor_id,
                {"kind": "attestation_claim", "claim_id": claim_id, "source_group": source_group},
                self._now_iso(),
            )
        except EvidenceError as exc:
            if "schema_not_initialized" in str(exc.reason):
                return _not_initialized_result("attestation")
            return _err(exc.status, exc.reason)
        return {"ok": True, "status": STATUS_OK, "item": item}

    def reference_chat_message(
        self, actor_id: str, *, message_id: str, source_group: str | None = None
    ) -> dict[str, Any]:
        """Resolve one chat message as history evidence (never as a fact)."""
        try:
            item = self._resolve_spec(
                actor_id,
                {"kind": "chat_message", "message_id": message_id, "source_group": source_group},
                self._now_iso(),
            )
        except EvidenceError as exc:
            return _err(exc.status, exc.reason)
        return {"ok": True, "status": STATUS_OK, "item": item}

    def reference_declaration(self, actor_id: str, *, declaration_id: str) -> dict[str, Any]:
        """Resolve an already-recorded declaration the actor declared/recorded."""
        unavailable = _schema_ready_or_not_initialized("news_evidence")
        if unavailable is not None:
            return unavailable
        try:
            item = src.resolve_declaration_ref(actor_id, declaration_id=declaration_id)
        except EvidenceError as exc:
            if "schema_not_initialized" in str(exc.reason):
                return _not_initialized_result("news_evidence")
            return _err(exc.status, exc.reason)
        return {"ok": True, "status": STATUS_OK, "item": item}

    def declare(
        self,
        actor_id: str,
        *,
        text: str,
        declared_by: str | None = None,
        declared_at: object | None = None,
        subject_ref: str | None = None,
        source_ref: str | None = None,
        request_key: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Record "declarant said X at T"; proves only that the statement was made.

        Only the declarant may record their own declaration (a third party's
        statement must be referenced through its actual record: chat message,
        attestation claim or news version).  The record is assertion-only and
        never writes a world/company fact.
        """
        actor = normalize_identity(actor_id)
        if not actor or is_public_observer(actor):
            return _err(STATUS_UNAUTHORIZED, "declarant requires an authenticated identity")
        text_value = str(text or "").strip()
        if not text_value:
            return _err(STATUS_INVALID, "declaration text is required")
        declarant = normalize_identity(declared_by) if declared_by is not None else actor
        if not identities_match(actor, declarant):
            return _err(STATUS_UNAUTHORIZED, "only the declarant may record this declaration")
        at = iso(declared_at) or self._now_iso(now)
        business = digest(
            {
                "declared_by": declarant,
                "recorded_by": actor,
                "text": text_value,
                "declared_at": at,
                "subject_ref": str(subject_ref or "") or None,
                "source_ref": str(source_ref or "") or None,
            }
        )
        rkey = str(request_key or "").strip() or f"auto:{business}"
        existing = evidence_db.find_declaration_by_key(actor, rkey)
        if existing is not None:
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different declaration")
            return {
                "ok": True,
                "status": STATUS_OK,
                "item": src.declaration_item(existing),
                "declaration": {
                    "declaration_id": existing["declaration_id"],
                    "declared_by": existing["declared_by"],
                    "recorded_by": existing["recorded_by"],
                    "text": existing["text"],
                    "declared_at": existing["declared_at"],
                    "digest": existing["digest"],
                    "assertion_only": True,
                },
                "idempotent": True,
            }
        declaration_id = str(uuid5(NAMESPACE_URL, f"ifrontier:news-evidence:declaration:{actor}:{rkey}"))
        row = {
            "declaration_id": declaration_id,
            "declared_by": declarant,
            "recorded_by": actor,
            "text": text_value,
            "declared_at": at,
            "subject_ref": str(subject_ref or "") or None,
            "source_ref": str(source_ref or "") or None,
            "digest": src.declaration_digest(
                declared_by=declarant,
                recorded_by=actor,
                text=text_value,
                declared_at=at,
                subject_ref=str(subject_ref or "") or None,
                source_ref=str(source_ref or "") or None,
            ),
            "request_key": rkey,
            "request_digest": business,
            "created_at": self._now_iso(now),
            "metadata_json": {"assertion_only": True, "not_a_fact": True},
        }
        try:
            evidence_db.insert_declaration(row)
        except Exception:
            existing = evidence_db.find_declaration_by_key(actor, rkey)
            if existing is None:
                raise
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different declaration")
            return {
                "ok": True,
                "status": STATUS_OK,
                "item": src.declaration_item(existing),
                "declaration": {"declaration_id": existing["declaration_id"], "assertion_only": True},
                "idempotent": True,
            }
        item = src.declaration_item(row)
        item["snapshot"]["origin"] = item["origin"]
        return {
            "ok": True,
            "status": STATUS_OK,
            "item": item,
            "declaration": {
                "declaration_id": declaration_id,
                "declared_by": declarant,
                "recorded_by": actor,
                "text": text_value,
                "declared_at": at,
                "digest": row["digest"],
                "assertion_only": True,
            },
            "idempotent": False,
        }

    # -- evidence packs ---------------------------------------------------

    def build_pack(
        self,
        owner_id: str,
        *,
        items: Sequence[Mapping[str, Any]],
        purpose: str = "DISPUTE",
        case_id: str | None = None,
        contract_id: str | None = None,
        dispute_ref: str | None = None,
        title: str = "",
        summary: str = "",
        request_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Build one immutable evidence pack from resolved version snapshots.

        Repeated calls with the same owner and business identity (target +
        ordered referenced versions, options and sharing) return the same pack;
        an explicit ``request_key`` replayed with different content conflicts.
        """
        owner = normalize_identity(owner_id)
        if not owner or is_public_observer(owner):
            return _err(STATUS_UNAUTHORIZED, "evidence pack requires an authenticated owner")
        try:
            purpose_value = _norm_purpose(purpose)
        except EvidenceError as exc:
            return _err(exc.status, exc.reason)
        if not isinstance(items, (list, tuple)) or not items:
            return _err(STATUS_INSUFFICIENT_EVIDENCE, "an evidence pack needs at least one referenced item")
        cid_target = str(case_id or "").strip() or None
        contract_target = str(contract_id or "").strip() or None
        dispute_target = str(dispute_ref or "").strip() or None
        now_iso_value = self._now_iso(now)

        resolved: list[dict[str, Any]] = []
        for index, spec in enumerate(items):
            if not isinstance(spec, Mapping):
                return {
                    "ok": False,
                    "status": STATUS_INVALID,
                    "reason": "evidence item spec must be an object",
                    "failed_index": index,
                }
            try:
                item = self._resolve_spec(owner, spec, now_iso_value)
            except EvidenceError as exc:
                return {
                    "ok": False,
                    "status": exc.status,
                    "reason": exc.reason,
                    "failed_index": index,
                    "failed_kind": str(spec.get("kind") or ""),
                }
            sharing = str(spec.get("sharing") or _DEFAULT_CASE_VISIBILITY).strip().upper()
            draft = bool(spec.get("draft", False))
            if draft:
                sharing = "WITHHOLD"
            if sharing not in SHARING_VISIBILITIES:
                return {
                    "ok": False,
                    "status": STATUS_INVALID,
                    "reason": "sharing must be CASE, REVIEWER_ONLY, SERVICE_ONLY, PRIVATE or WITHHOLD",
                    "failed_index": index,
                }
            try:
                readers = _normalize_str_list(spec.get("authorized_readers"), name="authorized_readers")
            except EvidenceError as exc:
                return {"ok": False, "status": exc.status, "reason": exc.reason, "failed_index": index}
            label = str(spec.get("label") or item["kind"]).strip() or item["kind"]
            resolved.append(
                {
                    "item": item,
                    "label": label,
                    "sharing": sharing,
                    "draft": draft,
                    "authorized_readers": readers,
                }
            )

        fingerprints = [
            {
                "kind": entry["item"]["kind"],
                "evidence_key": entry["item"]["evidence_key"],
                "content_digest": entry["item"]["content_digest"],
                "source_group": entry["item"]["source_group"],
                "sharing": entry["sharing"],
                "authorized_readers": entry["authorized_readers"],
                "draft": entry["draft"],
            }
            for entry in resolved
        ]
        business = digest(
            {
                "owner": owner,
                "purpose": purpose_value,
                "case_id": cid_target,
                "contract_id": contract_target,
                "dispute_ref": dispute_target,
                "items": fingerprints,
            }
        )
        rkey = str(request_key or "").strip() or f"auto:{business}"
        existing = evidence_db.find_pack_by_key(owner, rkey)
        if existing is not None:
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different evidence pack")
            return {**self._owner_pack_view(existing), "idempotent": True}

        pack_id = str(uuid5(NAMESPACE_URL, f"ifrontier:news-evidence:pack:{owner}:{rkey}"))
        item_rows: list[dict[str, Any]] = []
        for index, entry in enumerate(resolved):
            item = entry["item"]
            snapshot = dict(item["snapshot"])
            snapshot["origin"] = item.get("origin")
            snapshot["source_group"] = item["source_group"]
            item_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"ifrontier:news-evidence:item:{pack_id}:{index}:{item['evidence_key']}",
                )
            )
            item_rows.append(
                {
                    "item_id": item_id,
                    "pack_id": pack_id,
                    "position": index,
                    "kind": item["kind"],
                    "evidence_key": item["evidence_key"],
                    "label": entry["label"],
                    "content_digest": item["content_digest"],
                    "text_digest": item.get("text_digest"),
                    "source_group": item["source_group"],
                    "source_group_source": item.get("source_group_source") or "derived",
                    "visibility_class": item.get("visibility_class") or "PRIVATE",
                    "sharing": entry["sharing"],
                    "authorized_readers_json": entry["authorized_readers"],
                    "assertion_only": bool(item.get("assertion_only")),
                    "draft": entry["draft"],
                    "permissions_json": dict(item.get("permissions") or {}),
                    "permission_basis_json": list(item.get("permission_basis") or []),
                    "obtained_at": item.get("obtained_at"),
                    "delivered_at": item.get("delivered_at"),
                    "disclosed_at": item.get("disclosed_at"),
                    "snapshot_json": snapshot,
                    "share_meta_json": {"requested_sharing": str(items[index].get("sharing") or "")},
                    "created_at": now_iso_value,
                }
            )
        group_info = _dedupe(item_rows)
        pack_digest = digest(
            {
                "owner": owner,
                "purpose": purpose_value,
                "case_id": cid_target,
                "contract_id": contract_target,
                "dispute_ref": dispute_target,
                "title": str(title or ""),
                "summary": str(summary or ""),
                "items": [
                    {
                        "item_id": row["item_id"],
                        "kind": row["kind"],
                        "evidence_key": row["evidence_key"],
                        "content_digest": row["content_digest"],
                        "source_group": row["source_group"],
                        "sharing": row["sharing"],
                        "draft": row["draft"],
                        "authorized_readers": row["authorized_readers_json"],
                    }
                    for row in item_rows
                ],
                "source_groups": group_info["source_groups"],
            }
        )
        pack_row = {
            "pack_id": pack_id,
            "owner_id": owner,
            "purpose": purpose_value,
            "case_id": cid_target,
            "contract_id": contract_target,
            "dispute_ref": dispute_target,
            "title": str(title or ""),
            "summary": str(summary or ""),
            "request_key": rkey,
            "request_digest": business,
            "pack_digest": pack_digest,
            "item_count": len(item_rows),
            "source_group_count": group_info["dedupe"]["unique_source_groups"],
            "independent_group_count": group_info["dedupe"]["independent_group_count"],
            "created_at": now_iso_value,
            "metadata_json": dict(metadata or {}),
        }
        try:
            evidence_db.insert_pack_with_items(pack_row, item_rows)
        except Exception:
            existing = evidence_db.find_pack_by_key(owner, rkey)
            if existing is None:
                raise
            if str(existing.get("request_digest") or "") != business:
                return _err(STATUS_CONFLICT, "request_key already used for a different evidence pack")
            return {**self._owner_pack_view(existing), "idempotent": True}
        pack = evidence_db.get_pack(pack_id)
        return {**self._owner_pack_view(pack), "idempotent": False}


# Re-export the pure permission helper for tests / future callers.
permissions_for = permission_map
