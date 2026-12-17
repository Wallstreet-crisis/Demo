"""Facade for evidence source resolution (public import surface unchanged).

The implementation is split by responsibility for reviewability:

* ``news_evidence_primitives`` - identities, time/digest helpers, permission map
* ``news_evidence_news``       - news variant access/version chains/group roots
* ``news_evidence_records``    - receipts, claims, chat messages, declarations
* ``news_evidence_trace``      - live source re-verification and holdings search

Existing callers may keep using ``from ifrontier.services import
news_evidence_sources as src`` or import the individual names below.
"""

from ifrontier.services.news_evidence_primitives import *  # noqa: F401,F403
from ifrontier.services.news_evidence_news import *  # noqa: F401,F403
from ifrontier.services.news_evidence_records import *  # noqa: F401,F403
from ifrontier.services.news_evidence_trace import *  # noqa: F401,F403

__all__ = [
    "STATUS_OK",
    "STATUS_UNAUTHORIZED",
    "STATUS_VERSION_NOT_FOUND",
    "STATUS_UNAVAILABLE",
    "STATUS_INSUFFICIENT_EVIDENCE",
    "STATUS_CONTRACT_LOCKED",
    "STATUS_CONFLICT",
    "STATUS_INVALID",
    "EVIDENCE_KINDS",
    "SHARING_VISIBILITIES",
    "PUBLIC_OBSERVERS",
    "_SYSTEM_AUTHORS",
    "_MAX_CHAIN",
    "_MAX_VARIANTS",
    "EvidenceError",
    "normalize_identity",
    "identity_variants",
    "is_public_observer",
    "identities_match",
    "_any_identity",
    "parse_dt",
    "iso",
    "now_dt",
    "now_iso",
    "canonical_json",
    "sha256_hex",
    "digest",
    "earliest",
    "_event_aliases",
    "_fetchall",
    "_fetchone",
    "_json_obj",
    "_json_list",
    "permission_map",
    "_variant_row",
    "_card_row",
    "_delivery_rows",
    "_delivery_times",
    "_ownership_row",
    "_ownership_times",
    "_broadcasts_for_variant",
    "_mutation_event",
    "_variant_chain",
    "_root_card",
    "_variant_relation",
    "_news_version_core",
    "_source_class",
    "_news_access",
    "_has_any_news_relation",
    "_card_owner_any",
    "resolve_news_variant",
    "_news_descendants",
    "_redact_event_payload",
    "_receipt_event_ref",
    "_event_contract_id",
    "_receipt_digest",
    "_ledger_entries_for_events",
    "_right_event_access",
    "resolve_receipt",
    "_attestation_service",
    "_claim_public_view",
    "resolve_claim",
    "_chat_message_row",
    "_chat_time",
    "_chat_access",
    "resolve_chat_message",
    "declaration_digest",
    "declaration_item",
    "resolve_declaration_ref",
    "refresh_item_source",
    "_held_variant_entries",
    "_delivery_times_multi",
    "search_holdings",
    "contract_evidence_visible",
    "contract_terms_digest",
    "resolve_source_group_override",
]
