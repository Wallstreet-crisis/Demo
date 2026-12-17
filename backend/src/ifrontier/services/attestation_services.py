"""Attestation scheduling, offline decisions, challenges and review rulings.

This module extends the registry with the *active* half of design 18 E01:

* three service modes with explicit economic time:
  - ``PERIODIC``     one report per half-open period; missing reports are
                     recorded separately as ``NO_REPORT`` (never as a finding);
  - ``EXCEPTION``    nothing happens (and no adapter runs) until a party
                     requests an investigation or a material carries a trigger;
  - ``NO_OBJECTION`` no adapter runs while idle; at the challenge deadline a
                     ``DEFAULT_PASS`` is issued *without* investigation when no
                     valid challenge exists; a valid challenge is reviewed by
                     the independent reviewer instead;
* a retry-safe adapter boundary (``attestation_adapters``): decisions are
  persisted as ``READY`` before a statement is committed, so retries/restarts
  reuse the same judgement instead of re-sampling; failed attempts carry no
  conclusion and may be retried; idle ticks make zero adapter calls;
* challenges and independent review: eligibility, deadlines, real challenge
  deposits in escrow, replacement evidence, reviewer rulings
  (``UPHELD`` / ``OVERTURNED`` / ``INSUFFICIENT_MATERIAL`` / ``LATE`` /
  ``NO_REVIEW``), finite appeal window (at most two levels, no recursion) and
  real economic settlement from the service's reserved bond account;
* idempotent ``tick(now=...)``: repeated ticks/restarts never double-issue
  statements, double-charge fees or double-pay a guarantee.

The adapter only ever sees an abstract proposition and authorised materials;
it returns a judgement and never commands the ledger.  All payments are
separate real CASH transfers from existing accounts; original payments are
never rolled back.

Scope notes / known prototype limits (see docstrings on the functions):

* one exception-mode review per case (later triggers are recorded but do not
  automatically open another opinion);
* a correction creates a new version and never reverses an old payment; any
  new compensation must be a new contract/payment;
* appeal-level review can change the statement and settle the (still reserved)
  guarantee once; a guarantee can never pay twice;
* the offline adapter is deterministic and not an online model.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_adapters as adapters
from ifrontier.services import attestation_registry as reg
from ifrontier.services.attestation_registry import (
    AttestationRegistry,
    AttestationValidationError,
    AttestationStateError,
    AttestationNotFoundError,
    AttestationConflictError,
    BondCapacityError,
    PaymentError,
    ChallengeUnavailableError,
    _deny,
    _load_case,
    _load_challenge,
    _load_claim,
    _load_decision,
    _load_material,
    _load_review,
    _load_service,
    _case_is_readable,
    _iso,
    _now,
    _parse_dt,
    _atomic_write,
    _digest,
    _normalize_identity,
    _identity_in,
    identity_variants,
    same_identity,
    case_claim_view,
    _CHALLENGE_LIVE_STATES,
    _CHALLENGE_JSON,
)

from ifrontier.services import attestation_adapters as _adapters_module
from ifrontier.services.attestation_service_adapter import (
    SUPPORTED_DECISION_TYPES,
    _AdapterDecisionMixin,
)
from ifrontier.services.attestation_service_schedule import _SchedulingMixin
from ifrontier.services.attestation_service_challenges import _ChallengeServiceMixin
from ifrontier.services.attestation_service_review import _ReviewServiceMixin
from ifrontier.services.attestation_service_finance import _ReviewFinanceMixin


class AttestationService(
    _AdapterDecisionMixin,
    _SchedulingMixin,
    _ChallengeServiceMixin,
    _ReviewServiceMixin,
    _ReviewFinanceMixin,
    AttestationRegistry,
):
    """Orchestrator for ``tick``, exception triggers, challenges and review.

    ``adapters`` may be an :class:`AdapterRegistry`, a mapping of adapter id to
    adapter object, or ``None`` for the offline deterministic registry.  Every
    adapter call is recorded in ``attestation_adapter_calls``; use
    :meth:`adapter_call_count` for the authoritative persisted counter.

    Scheduling, adapter decisions, challenges, review and settlement live in the
    mixins above; this module remains the stable public entry point.
    """

    def __init__(
        self,
        event_store=None,
        *,
        adapters: Any = None,
        ensure_defaults: bool = True,
    ) -> None:
        super().__init__(event_store)
        if adapters is None:
            self.adapters = _adapters_module.default_adapter_registry()
        elif isinstance(adapters, _adapters_module.AdapterRegistry):
            self.adapters = adapters
        elif isinstance(adapters, Mapping):
            self.adapters = _adapters_module.AdapterRegistry(adapters)
        else:
            raise TypeError("adapters must be an AdapterRegistry, a mapping or None")
        if ensure_defaults:
            self.ensure_default_agency()
