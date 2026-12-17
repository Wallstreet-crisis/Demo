"""Immutable contract evidence-version bindings (DRAFT-only writes, locked later).

Mixin for :class:`NewsEvidenceService`; no contract DSL change and no contract
execution side effects.  Binding metadata is visible to contract parties while
private content requires ownership/current read access or an explicit
CONTRACT-scope disclosure.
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


class _ContractEvidenceMixin:
    """Bind evidence versions to a DRAFT contract and read effective bindings."""

    @staticmethod
    def _binding_version_fields(item: Mapping[str, Any]) -> dict[str, Any]:
        snapshot = item.get("snapshot") or {}
        return {
            "variant_id": snapshot.get("variant_id"),
            "card_id": snapshot.get("card_id"),
            "evidence_ref": _version_id(item),
        }

    def bind_to_contract(
        self,
        contract_id: str,
        *,
        actor_id: str,
        pack_id: str,
        item_ids: Sequence[str] | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Bind evidence versions into a DRAFT contract as immutable references.

        Bindings are append-only version snapshots carrying the version id,
        content digest, ``obtained_at``, binding time, contract terms digest and
        contract status at binding time.  Once the contract is SIGNED/ACTIVE,
        adding or changing a reference is refused with ``CONTRACT_LOCKED``;
        later corrections can only be referenced by a new contract (or, while
        still DRAFT, by an explicit new binding).  This module does not add DSL
        syntax and does not execute contract rules.
        """
        actor = normalize_identity(actor_id)
        cid = str(contract_id or "").strip()
        contract_row = get_contract_record(cid) if cid else None
        if contract_row is None or is_public_observer(actor) or not contract_readable_by(actor, cid, row=contract_row):
            return _err(STATUS_UNAUTHORIZED, "contract not accessible")
        pack = evidence_db.get_pack(pack_id)
        if pack is None or not identities_match(actor, pack.get("owner_id")):
            return _err(STATUS_UNAUTHORIZED, "evidence pack not accessible")
        all_items = evidence_db.list_items(pack_id)
        by_id = {str(i["item_id"]): i for i in all_items}
        if item_ids is not None:
            selected_ids = [str(i) for i in item_ids]
            if any(i not in by_id for i in selected_ids):
                return _err(STATUS_INVALID, "unknown item_ids for this pack")
            selected = [by_id[i] for i in selected_ids]
        else:
            selected = [i for i in all_items if not i.get("draft") and str(i.get("sharing") or "CASE") != "WITHHOLD"]
        if any(i.get("draft") or str(i.get("sharing") or "CASE") == "WITHHOLD" for i in selected):
            return _err(STATUS_INVALID, "draft/withheld working papers cannot be referenced by a contract")
        if not selected:
            return _err(STATUS_INSUFFICIENT_EVIDENCE, "no referenceable evidence items in this pack")

        terms = {}
        try:
            terms = json.loads(contract_row.terms_json) if contract_row.terms_json else {}
        except (TypeError, ValueError):
            terms = {}
        terms_digest = src.contract_terms_digest(terms)
        status = str(contract_row.status or "DRAFT").upper()
        bound_at = self._now_iso(now)
        current: dict[str, dict[str, Any]] = {}
        for row in evidence_db.list_bindings(contract_id=cid):
            current[str(row["evidence_key"])] = row

        new_rows: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        for item in selected:
            key = str(item["evidence_key"])
            prev = current.get(key)
            same = bool(
                prev is not None
                and str(prev.get("version_digest") or "") == str(item["content_digest"])
                and str(prev.get("terms_digest") or "") == str(terms_digest or "")
            )
            if same:
                continue
            if status != _BINDABLE_CONTRACT_STATUS:
                blocked.append(
                    {
                        "evidence_key": key,
                        "item_id": item["item_id"],
                        "existing_binding_id": (prev or {}).get("binding_id"),
                    }
                )
                continue
            seq = int((prev or {}).get("binding_seq") or 0) + 1
            binding_id = str(
                uuid5(NAMESPACE_URL, f"ifrontier:news-evidence:binding:{cid}:{key}:{seq}")
            )
            version_fields = self._binding_version_fields(item)
            version_digest = str(item["content_digest"])
            binding_core = {
                "contract_id": cid,
                "owner_id": actor,
                "pack_id": pack["pack_id"],
                "item_id": item["item_id"],
                "evidence_key": key,
                "version_digest": version_digest,
                "terms_digest": terms_digest,
                "binding_seq": seq,
                "supersedes_binding_id": (prev or {}).get("binding_id"),
                "bound_at": bound_at,
            }
            row = {
                "binding_id": binding_id,
                "contract_id": cid,
                "owner_id": actor,
                "pack_id": pack["pack_id"],
                "item_id": item["item_id"],
                "evidence_key": key,
                "kind": item["kind"],
                "variant_id": version_fields["variant_id"],
                "card_id": version_fields["card_id"],
                "evidence_ref": version_fields["evidence_ref"],
                "version_digest": version_digest,
                "obtained_at": item.get("obtained_at"),
                "source_group": item.get("source_group"),
                "terms_digest": terms_digest,
                "contract_status_at_bind": status,
                "binding_seq": seq,
                "supersedes_binding_id": (prev or {}).get("binding_id"),
                "bound_at": bound_at,
                "snapshot_json": dict(item.get("snapshot") or {}),
                "permission_basis_json": list(item.get("permission_basis") or []),
                "request_key": f"bind:{binding_id}",
                "request_digest": digest(binding_core),
                "metadata_json": {
                    "pack_digest": pack["pack_digest"],
                    "label": item.get("label") or "",
                    "sharing": item.get("sharing"),
                    "binding_core": binding_core,
                },
            }
            new_rows.append(row)
        if blocked:
            return {
                "ok": False,
                "status": STATUS_CONTRACT_LOCKED,
                "reason": (
                    "contract is not DRAFT; existing evidence references cannot be silently changed. "
                    "Reference a corrected/new version in a new contract or a new binding while DRAFT."
                ),
                "contract_id": cid,
                "contract_status": status,
                "blocked_items": blocked,
            }
        if new_rows:
            evidence_db.insert_bindings(new_rows)
        evidence = self.get_contract_evidence(cid, actor_id=actor)
        return {
            "ok": True,
            "status": STATUS_OK,
            "contract_id": cid,
            "contract_status": status,
            "terms_digest": terms_digest,
            "locked": status != _BINDABLE_CONTRACT_STATUS,
            "idempotent": not new_rows,
            "created_binding_ids": [r["binding_id"] for r in new_rows],
            "contract_evidence": evidence,
        }

    def get_contract_evidence(self, contract_id: str, *, actor_id: str) -> dict[str, Any]:
        """Read effective contract evidence bindings for a contract party.

        Parties see which version/digest/source group is referenced and whether
        the terms digest still matches.  The private content of a referenced
        item is shown only to the binding owner, to observers who can currently
        read that version, or when the owner explicitly disclosed it to this
        contract scope.  Non-public attestation statements and private working
        papers therefore stay hidden from the counterparty by default.
        """
        actor = normalize_identity(actor_id)
        cid = str(contract_id or "").strip()
        contract_row = get_contract_record(cid) if cid else None
        if contract_row is None or is_public_observer(actor) or not contract_readable_by(actor, cid, row=contract_row):
            return _err(STATUS_UNAUTHORIZED, "contract not accessible")
        unavailable = _schema_ready_or_not_initialized("news_evidence")
        if unavailable is not None:
            return unavailable
        try:
            terms = json.loads(contract_row.terms_json) if contract_row.terms_json else {}
        except (TypeError, ValueError):
            terms = {}
        terms_digest = src.contract_terms_digest(terms)
        status = str(contract_row.status or "").upper()
        rows = evidence_db.list_bindings(contract_id=cid)
        effective: dict[str, dict[str, Any]] = {}
        superseded_ids: list[str] = []
        for row in rows:
            key = str(row["evidence_key"])
            if key in effective:
                superseded_ids.append(str(effective[key]["binding_id"]))
            effective[key] = row

        disclosure_cache: dict[str, list[dict[str, Any]]] = {}

        def _contract_disclosed(pack_id: str, item_id: str) -> bool:
            grants = disclosure_cache.get(pack_id)
            if grants is None:
                grants = evidence_db.list_disclosures(pack_id=pack_id)
                disclosure_cache[pack_id] = grants
            for grant in grants:
                if str(grant.get("scope_type") or "").upper() != "CONTRACT":
                    continue
                if str(grant.get("scope_ref") or "") != cid:
                    continue
                if item_id in (grant.get("item_ids") or []) and self._disclosure_applies(grant, actor):
                    return True
            return False

        bindings: list[dict[str, Any]] = []
        for key in sorted(effective):
            row = effective[key]
            owner_view = identities_match(actor, row.get("owner_id"))
            snapshot = dict(row.get("snapshot_json") or {})
            item_stub = {
                "item_id": row["item_id"],
                "kind": row["kind"],
                "content_digest": row["version_digest"],
                "snapshot": snapshot,
            }
            content_visible = bool(owner_view)
            content_source = "OWNER" if owner_view else None
            resolved: dict[str, Any] | None = None
            if not content_visible and _contract_disclosed(str(row["pack_id"]), str(row["item_id"])):
                content_visible = True
                content_source = "CONTRACT_DISCLOSURE"
            if not content_visible:
                try:
                    resolved = self._resolve_current_item(actor, item_stub)
                except EvidenceError:
                    resolved = None
                if resolved is not None:
                    content_visible = True
                    content_source = "CURRENT_READ_ACCESS"
            elif owner_view:
                try:
                    resolved = self._resolve_current_item(actor, item_stub)
                except EvidenceError:
                    resolved = None
            terms_match = bool(row.get("terms_digest") and terms_digest and row["terms_digest"] == terms_digest)
            binding_view: dict[str, Any] = {
                "binding_id": row["binding_id"],
                "contract_id": cid,
                "pack_id": row["pack_id"],
                "item_id": row["item_id"],
                "evidence_key": row["evidence_key"],
                "kind": row["kind"],
                "version_id": row.get("evidence_ref") or row.get("variant_id"),
                "variant_id": row.get("variant_id"),
                "card_id": row.get("card_id"),
                "content_digest": row["version_digest"],
                "obtained_at": row.get("obtained_at"),
                "source_group": row.get("source_group"),
                "binding_seq": int(row.get("binding_seq") or 1),
                "supersedes_binding_id": row.get("supersedes_binding_id"),
                "bound_at": row["bound_at"],
                "bound_by": row.get("owner_id"),
                "contract_status_at_bind": row.get("contract_status_at_bind"),
                "terms_digest": row.get("terms_digest"),
                "terms_binding": {
                    "terms_digest_at_bind": row.get("terms_digest"),
                    "terms_digest_current": terms_digest,
                    "status": "MATCH" if terms_match else ("TERMS_CHANGED" if row.get("terms_digest") and terms_digest else "UNKNOWN"),
                },
                "content_visible": content_visible,
                "content_source": content_source,
            }
            if content_visible and resolved is not None:
                binding_view["snapshot"] = resolved.get("snapshot")
                binding_view["item"] = {
                    k: v
                    for k, v in resolved.items()
                    if k
                    in {
                        "kind",
                        "evidence_key",
                        "version_id",
                        "content_digest",
                        "text_digest",
                        "source_group",
                        "visibility_class",
                        "assertion_only",
                        "obtained_at",
                        "delivered_at",
                        "disclosed_at",
                        "permissions",
                        "permission_basis",
                        "snapshot",
                    }
                }
            elif content_visible:
                binding_view["snapshot"] = snapshot
                binding_view["item"] = {
                    "kind": row["kind"],
                    "evidence_key": row["evidence_key"],
                    "version_id": row.get("evidence_ref") or row.get("variant_id"),
                    "content_digest": row["version_digest"],
                    "source_group": row.get("source_group"),
                    "snapshot": snapshot,
                }
            else:
                binding_view["snapshot"] = None
                binding_view["item"] = None
            if owner_view:
                binding_view["permission_basis"] = list(row.get("permission_basis_json") or [])
                binding_view["label"] = str((row.get("metadata_json") or {}).get("label") or "")
            bindings.append(binding_view)
        return {
            "ok": True,
            "status": STATUS_OK,
            "contract_id": cid,
            "contract_status": status,
            "terms_digest": terms_digest,
            "locked": status != _BINDABLE_CONTRACT_STATUS,
            "bindings": bindings,
            "all_bindings_count": len(rows),
            "superseded_binding_ids": superseded_ids,
            "note": (
                "Contract references are immutable historical-version snapshots. Binding metadata "
                "(version id, digest, source group, times, terms digest) is visible to contract "
                "parties; private content is visible only to its owner, current readers, or an "
                "explicit CONTRACT-scope disclosure."
            ),
        }

    # -- explicit disclosure ---------------------------------------------
