"""Core service identity, case, material and statement registry.

Design 18 E01 prototype (P3/P4).  This module owns the *stateful domain*:

* stable third-party service identities (default NPC ``registry:default`` and
  player agencies share one interface, pricing, bond and liability rules);
* client order requests -> service offers -> accepted cases, with real ledger
  transfers for fees and real bond-account reservations for guarantees;
* versioned, visibility-scoped working papers (materials) and immutable
  structured statements (claims) with append-only correction chains;
* observer/time-scoped reads (``as_of``).  Unauthorised and nonexistent targets
  raise the same generic error so callers cannot probe for existence.

The scheduling / adapter / challenge-review orchestration lives in
:mod:`ifrontier.services.attestation_services` (subclass).  Contract-facing
read-only reference resolution lives in
:mod:`ifrontier.services.attestation_reference`.

Statement lifecycle (claims)
----------------------------
``validity_status`` is derived per ``as_of``:

* ``ACTIVE``     issued, not superseded/withdrawn/expired as of that time;
* ``SUPERSEDED`` a later correction/version has been issued (``superseded_at``);
* ``WITHDRAWN``  the issuer withdrew the statement (``withdrawn_at``);
* ``EXPIRED``    ``valid_until`` has passed;
* before ``issued_at`` the statement is not readable at all.

Conclusions and their meaning
-----------------------------
``FOUND``                 evidence in authorised materials supports the proposition.
``NOT_FOUND``             authorised materials were reviewed and no positive
                          signal was found *within the stated scope* (not proof
                          of non-occurrence beyond that scope).
``INCONCLUSIVE``          materials were reviewed but the reviewer could not
                          determine the proposition.
``INSUFFICIENT_MATERIAL`` required / requested materials were missing.
``INCOMPLETE``            procedure did not reach a substantive determination
                          (e.g. service/reviewer unavailable, material request
                          window expired without review).
``NO_REPORT``             a periodic report was not delivered; recorded by the
                          service layer as a missing-report entry, not a finding.
``DEFAULT_PASS``          no-objection mode: no valid challenge existed by the
                          deadline.  ``investigated`` is always ``False``; this
                          is a procedural pass, never a fabricated investigation.

No statement is ever deleted.  Corrections append a new version and leave the
old row plus its visibility, issue time and observation window intact; old
ledger transfers are never reversed.  Any new economic consequence must be a
new payment/contract (guarantee payouts are new transfers from the service's
reserved bond account).
"""

from __future__ import annotations

import hashlib
import math
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator, Mapping, Sequence
from uuid import NAMESPACE_URL, uuid4, uuid5

from ifrontier.infra.sqlite import attestations as store
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, savepoint, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import ContractTransfer, apply_contract_transfers, get_snapshot
from ifrontier.services.account_authority import (
    account_controller_actors,
    normalize_account,
    normalize_identity,
)
from ifrontier.services.game_time import economic_now, parse_time_utc

from ifrontier.services.attestation_registry_common import (
    GENERIC_NOT_FOUND,
    DEFAULT_SERVICE_ID,
    DEFAULT_REVIEWER_ID,
    DEFAULT_PROTOCOL_VERSION,
    SERVICE_ACTIVE,
    SERVICE_EXITING,
    SERVICE_SUSPENDED,
    SERVICE_TERMINATED,
    QUOTE_REQUESTED,
    QUOTE_OFFERED,
    QUOTE_ACCEPTED,
    QUOTE_REJECTED,
    QUOTE_WITHDRAWN,
    QUOTE_EXPIRED,
    CASE_OPEN,
    CASE_UNDER_REVIEW,
    CASE_AWAITING_MATERIAL,
    CASE_ISSUED,
    CASE_CHALLENGED,
    CASE_SUPERSEDED,
    CASE_CLOSED,
    CASE_AWAITING_SERVICE,
    _CASE_ACTIVE_STATES,
    _CASE_TERMINAL_STATES,
    MODE_PERIODIC,
    MODE_EXCEPTION,
    MODE_NO_OBJECTION,
    MODES,
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
    CONCLUSION_INCONCLUSIVE,
    CONCLUSION_INSUFFICIENT,
    CONCLUSION_INCOMPLETE,
    CONCLUSION_NO_REPORT,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSIONS,
    KIND_PERIOD_REPORT,
    KIND_OPINION,
    KIND_NO_OBJECTION_PASS,
    KIND_MISSING_REPORT,
    KIND_CORRECTION,
    STATEMENT_KINDS,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CLAIM_WITHDRAWN,
    CLAIM_EXPIRED,
    MATERIAL_CASE_PARTIES,
    MATERIAL_SERVICE_ONLY,
    MATERIAL_REVIEWER_ONLY,
    MATERIAL_PRIVATE,
    MATERIAL_VISIBILITIES,
    CHALLENGE_OPEN,
    CHALLENGE_UNDER_REVIEW,
    CHALLENGE_UPHELD,
    CHALLENGE_OVERTURNED,
    CHALLENGE_INSUFFICIENT,
    CHALLENGE_LATE,
    CHALLENGE_NO_REVIEW,
    CHALLENGE_WITHDRAWN,
    CHALLENGE_RULINGS,
    _CHALLENGE_LIVE_STATES,
    SERVICE_KIND_DEFAULT_NPC,
    SERVICE_KIND_DEFAULT_REVIEWER,
    SERVICE_KIND_PLAYER,
    RESERVATION_ACTIVE,
    RESERVATION_RELEASED,
    RESERVATION_CONSUMED,
    AttestationError,
    AttestationValidationError,
    AttestationNotFoundError,
    AttestationConflictError,
    AttestationStateError,
    ServiceUnavailableError,
    BondCapacityError,
    PaymentError,
    ChallengeUnavailableError,
    _deny,
    identity_variants,
    same_identity,
    _identity_in,
    _normalize_identity,
    _parse_dt,
    _iso,
    _now,
    _plus,
    _canonical,
    _digest,
    _float_value,
    _int_value,
    _bool_value,
    _str_list,
    _json_mapping,
    _deep_merge,
    _atomic_write,
    _decode,
    _SERVICE_JSON,
    _QUOTE_JSON,
    _CASE_JSON,
    _MATERIAL_JSON,
    _CLAIM_JSON,
    _CHALLENGE_JSON,
    _DECISION_JSON,
    _PAYMENT_JSON,
    _REVIEW_JSON,
    _load_service,
    _load_quote,
    _load_case,
    _load_material,
    _load_claim,
    _load_challenge,
    _load_decision,
    _load_review,
)
from ifrontier.services.attestation_registry_views import (
    case_reader_ids,
    _case_is_readable,
    _material_readers,
    material_readable_by,
    _claim_as_of_dt,
    claim_as_of_status,
    _claim_public_fields,
    public_claim_view,
    case_claim_view,
    _contract_binding_allows_claim,
    claim_readable_by,
)
from ifrontier.services.attestation_registry_terms import (
    _MODE_DEFAULT_WINDOW,
    _DEFAULT_MATERIAL_WAIT,
    _MAX_REVIEW_LEVELS,
    _normalize_eligible_threshold,
    _normalize_payout_to,
    _normalize_challenge_rule,
    _normalize_policy,
    _normalize_terms,
    _validate_reviewer_ready,
    _validate_case_terms_against_service,
)
from ifrontier.services.attestation_registry_core import _ServiceRegistryMixin
from ifrontier.services.attestation_registry_quotes import _QuoteRegistryMixin
from ifrontier.services.attestation_registry_finance import _FinanceRegistryMixin
from ifrontier.services.attestation_registry_cases import _CaseRegistryMixin
from ifrontier.services.attestation_registry_materials import _MaterialRegistryMixin
from ifrontier.services.attestation_registry_statements import _StatementRegistryMixin


class AttestationRegistry(
    _ServiceRegistryMixin,
    _QuoteRegistryMixin,
    _FinanceRegistryMixin,
    _CaseRegistryMixin,
    _MaterialRegistryMixin,
    _StatementRegistryMixin,
):
    """Stateful attestation registry (see module docstring).

    Public methods accept explicit economic ``now`` values where time matters.
    Reads are observer-scoped; ``observer_id=None`` is the trusted internal path
    used by schedulers and the reference/execution layer, never an HTTP path.

    The implementation is split by responsibility into the mixins above; this
    module stays the stable public import surface, re-exporting every constant,
    error and helper that callers imported from it before the split.
    """

    def __init__(self, event_store: SqliteEventStore | None = None) -> None:
        self._event_store = event_store or SqliteEventStore()
