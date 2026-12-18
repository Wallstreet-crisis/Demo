"""Restricted references to issued attestation outcomes in contract conditions.

Design 18 E01 §5/§6/§10, design 13 §5, design 14 §7.  This is the P3 minimal,
read-only prototype that lets a contract condition compare one *fixed,
committed* attestation result with a status string.  It deliberately does not
grow a general oracle, natural-language resolution, model calls, future facts,
wildcards or arithmetic.  Contracts without ``attestation_bindings`` and without
an ``attestation:`` reference behave exactly as before; this module is then
neither consulted for attestation data nor importing the attestation store.

Terms
-----

A contract declares the certification sources it accepts under
``terms["attestation_bindings"]`` (the same canonical shape that
:mod:`ifrontier.services.attestation_reference` already normalises)::

    {
      "attestation_bindings": [
        {
          "case_id": "<case uuid>",              # required
          "claim_id": "<statement id>",          # optional: pin one statement/version
          "period_index": 0,                     # optional: periodic report index
          "observation_start": "2026-...Z",      # optional pinned half-open window
          "observation_end": "2026-...Z",
          "protocol_version": "attest-v1",       # required
          "accept_corrections": false,           # true -> follow corrections as of evaluation
          "accepted_conclusions": ["FOUND"],     # optional whitelist (omitted = any)
          "accepted_statement_kinds": ["FINDING"]  # optional whitelist
        }
      ],
      "rules": [
        {
          "rule_id": "r1",
          "schedule": {"type": "once"},
          "condition": {
            "op": "==",
            "left": {"var": "attestation:<binding_digest>"},
            "right": "ACCEPTED"
          },
          "actions": {"transfers": [...]}
        }
      ]
    }

``<binding_digest>`` is :func:`attestation_reference.binding_digest` of the
canonical binding.  A contract binds only what it lists: the digest is not a
capability to read arbitrary cases.

Syntax (minimal extension)
--------------------------

* ``attestation:<digest>`` is a read-only *string* variable.  It is accepted
  only as a direct operand of ``==`` or ``!=`` in a rule ``condition``.
  The other operand is either a string constant or another attestation
  variable.  ``{"var": "attestation:<digest>"}`` and the legacy
  ``{"op": "var", "args": ...}`` spelling are both recognised.
* The reference may be nested under ``and`` / ``or`` / ``not``.  It may not be
  used with ``>`` / ``>=`` / ``<`` / ``<=``, in arithmetic, as a transfer
  quantity, in a schedule, in any other term, or compared with a number /
  boolean / expression / ``cash:`` variable.
* At most :data:`MAX_ATTESTATION_BINDINGS` (16) bindings may be declared; a
  duplicate digest is rejected.  A single condition may contain at most
  :data:`MAX_ATTESTATION_REFS_PER_CONDITION` (16) attestation operand
  occurrences (repeated references are allowed inside the budget and are
  evaluated deterministically; over-budget use is rejected).  Binding syntax,
  duplicate digests, unbound references and illegal uses raise
  :class:`AttestationReferenceError` (a ``ValueError``) at activation and
  before any rule executes.  Execution therefore fails closed: no payment, no
  event and no rule-state change.
* Evaluation order is the condition's own ``left`` then ``right`` order; each
  distinct digest is resolved once per condition (cached) and all reads are
  pure.

Value semantics
---------------

Resolution reuses the public
:func:`attestation_reference.resolve_binding` with
``observer_id=None`` (trusted internal path), ``as_of`` = the contract
execution's economic ``now`` and the executing ``contract_id``:

* ``ACCEPTED`` - the binding is resolved *and* accepted.  "Accepted" includes
  the reference's rules for pinned versions, ``accepted_conclusions``,
  ``accepted_statement_kinds`` and WITHDRAWN/EXPIRED declarations.  With
  ``accept_corrections=False`` a pinned/root version stays authoritative after
  a later correction (``SUPERSEDED`` is still accepted for that pinned
  version).  With ``accept_corrections=True`` the latest correction issued by
  ``as_of`` is used; an old ``as_of`` still sees the old version.
* ``NOT_ACCEPTED`` - resolved, but not accepted (for example the conclusion is
  outside ``accepted_conclusions``, the statement kind is outside the
  whitelist, or the statement is WITHDRAWN/EXPIRED).  The detailed reason from
  ``resolve_binding`` (which may name a claim/validity) is intentionally *not*
  written into condition evidence.
* ``NOT_YET_ISSUED`` - the targeted statement exists structurally but its
  ``issued_at`` is after the evaluation time.
* ``NOT_FOUND`` - the bound case/window/period/protocol/claim was not found.
* ``MISMATCH`` - a statement was selected but does not match the pinned
  binding chain.
* ``NOT_ACCESSIBLE`` - generic denial from the reference layer.  The contract
  engine uses the trusted internal path, so this is a defensive mapping only;
  it never grants access to another party's working papers.

The status strings are a closed set (:data:`ATTESTATION_STATUSES`).  The
reference layer decides everything about the target; this module never
overrides case, claim, period, protocol, observation window, corrections or
conclusion whitelists.

The engine reads do *not* require a contract party to have working-paper
access, and never call an adapter, start an investigation, write a fact or
append an event.  Attestation results also never depend on contract execution,
so a contract condition cannot trigger certification or recurse.

Evidence and privacy
--------------------

The rule-executed ``condition_evidence`` records only
``{"ref": "attestation:<digest>", "value": "<status>"}`` and the comparison of
those status strings (plus the contract's own expression).  It never records a
claim id, case id, evidence ref, material, working paper, actor or conclusion.
The digest is a SHA-256 of the binding the contract already carries in its
terms; it does not reveal the target.  ``explanations.access`` authorises the
``attestation:`` reference for readers of the contract and keeps the existing
``insufficient_permission`` redaction for non-readers.  Past payment and
history are never rewritten by later corrections: an old receipt keeps the
status recorded when it ran, and a new contract may bind a new digest.

Not supported (by design)
-------------------------

Wildcards or "any statement about X", arbitrary natural-language resolution,
model/Agent interpretation at settlement time, future facts, reading a case
outside the declared bindings, arithmetic or amount use of a result, string
operations beyond ``==`` / ``!=``, and condition-triggered investigations.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

__all__ = [
    "BINDING_TERMS_KEY",
    "ATTESTATION_VAR_PREFIX",
    "MAX_ATTESTATION_BINDINGS",
    "MAX_ATTESTATION_REFS_PER_CONDITION",
    "STATUS_ACCEPTED",
    "STATUS_NOT_ACCEPTED",
    "STATUS_NOT_YET_ISSUED",
    "STATUS_NOT_FOUND",
    "STATUS_MISMATCH",
    "STATUS_NOT_ACCESSIBLE",
    "ATTESTATION_STATUSES",
    "AttestationReferenceError",
    "AttestationDependencyPending",
    "attestation_ref_of_operand",
    "declared_bindings",
    "validate_condition_usage",
    "validate_contract_terms",
    "ContractAttestationSpec",
    "AttestationEvaluationContext",
    "attestation_status_for_result",
    "attestation_cycle_deferred",
    "new_dependency_snapshot",
    "evaluate_ref",
]

# Mirrors ``attestation_reference.BINDING_TERMS_KEY``.  Kept as a literal so
# contracts without this key never import the attestation modules at all.
BINDING_TERMS_KEY = "attestation_bindings"
ATTESTATION_VAR_PREFIX = "attestation:"

MAX_ATTESTATION_BINDINGS = 16
MAX_ATTESTATION_REFS_PER_CONDITION = 16

STATUS_ACCEPTED = "ACCEPTED"
STATUS_NOT_ACCEPTED = "NOT_ACCEPTED"
STATUS_NOT_YET_ISSUED = "NOT_YET_ISSUED"
STATUS_NOT_FOUND = "NOT_FOUND"
STATUS_MISMATCH = "MISMATCH"
STATUS_NOT_ACCESSIBLE = "NOT_ACCESSIBLE"

ATTESTATION_STATUSES = frozenset(
    {
        STATUS_ACCEPTED,
        STATUS_NOT_ACCEPTED,
        STATUS_NOT_YET_ISSUED,
        STATUS_NOT_FOUND,
        STATUS_MISMATCH,
        STATUS_NOT_ACCESSIBLE,
    }
)
_UNRESOLVED_STATUSES = frozenset(
    {STATUS_NOT_YET_ISSUED, STATUS_NOT_FOUND, STATUS_MISMATCH, STATUS_NOT_ACCESSIBLE}
)


class AttestationReferenceError(ValueError):
    """Raised when restricted attestation usage in contract terms is invalid."""


class AttestationDependencyPending(RuntimeError):
    """Internal control-flow signal: a bound certification result is pending.

    Raised by :func:`evaluate_ref` *before* resolving when the bound case's
    result for this cycle is unknown because of a system computation failure
    (persisted FAILED/PENDING decision, local tick/review exception or a
    whole-cycle failure marker).  It is deliberately not a
    :class:`ValueError` (invalid terms keep failing closed) and does not add a
    status to :data:`ATTESTATION_STATUSES`; ``run_rules`` catches it per rule
    and defers that rule without payment, rule-state increment or default.
    """

    def __init__(
        self,
        ref: str,
        *,
        failure_kind: str = "computation",
        reason: str = "attestation_computation_pending",
    ) -> None:
        self.ref = str(ref)
        self.failure_kind = str(failure_kind or "computation")
        self.reason = str(reason or "attestation_computation_pending")
        super().__init__(
            f"attestation dependency pending for {self.ref}: {self.failure_kind}"
        )

    def safe_evidence(self) -> dict[str, str]:
        """Audit-safe description: digest ref + failure category only."""

        return {"ref": self.ref, "reason": self.failure_kind}


def attestation_cycle_deferred(*, snapshot: Any = None) -> bool:
    """Whether a whole-tick/cycle failure marker is active (read-only)."""

    from ifrontier.services import attestation_reference as reference

    return reference.attestation_cycle_failed(snapshot=snapshot)


def new_dependency_snapshot() -> Any:
    """Fresh per-execution failure/claims snapshot for a ``run_rules`` call."""

    from ifrontier.services import attestation_reference as reference

    return reference.new_dependency_snapshot()


# ---------------------------------------------------------------------------
# Operand / AST helpers (pure; no attestation imports)
# ---------------------------------------------------------------------------


def attestation_ref_of_operand(operand: Any) -> Optional[str]:
    """Return the ``attestation:<digest>`` ref if ``operand`` is such a variable.

    Recognises the two variable spellings understood by the existing evaluator:
    ``{"var": "<ref>"}`` and ``{"op": "var", "args": ...}``.  Returns ``None``
    for every other value, including plain strings and ``cash:`` variables.
    """

    if not isinstance(operand, Mapping):
        return None
    if "var" in operand:
        raw = operand.get("var")
        if isinstance(raw, str) and raw.startswith(ATTESTATION_VAR_PREFIX):
            return raw
        return None
    if operand.get("op") == "var":
        args = operand.get("args")
        raw_text: Optional[str] = None
        if isinstance(args, str):
            raw_text = args
        elif isinstance(args, (list, tuple)) and len(args) == 1 and isinstance(args[0], str):
            raw_text = args[0]
        elif isinstance(args, Mapping):
            inner = args.get("var")
            if isinstance(inner, str):
                raw_text = inner
        if raw_text is not None and raw_text.startswith(ATTESTATION_VAR_PREFIX):
            return raw_text
    return None


def _contains_attestation_var(node: Any) -> bool:
    if attestation_ref_of_operand(node) is not None:
        return True
    if isinstance(node, Mapping):
        return any(_contains_attestation_var(value) for value in node.values())
    if isinstance(node, (list, tuple)):
        return any(_contains_attestation_var(item) for item in node)
    return False


def _error(message: str, *, contract_id: Optional[str] = None) -> AttestationReferenceError:
    if contract_id:
        return AttestationReferenceError(f"contract {contract_id!r}: {message}")
    return AttestationReferenceError(message)


# ---------------------------------------------------------------------------
# Binding declaration validation
# ---------------------------------------------------------------------------


def declared_bindings(terms: Any) -> Dict[str, Dict[str, Any]]:
    """Return ``digest -> canonical binding`` for ``terms["attestation_bindings"]``.

    Pure validation.  Raises :class:`AttestationReferenceError` for malformed
    entries, duplicate digests or more than :data:`MAX_ATTESTATION_BINDINGS`
    bindings.  An absent/``None``/empty declaration returns ``{}`` without
    importing the attestation modules.  Only the canonical
    ``attestation_bindings`` key is part of this DSL; the reference module's
    convenience aliases are deliberately not consulted here.
    """

    if not isinstance(terms, Mapping):
        return {}
    if BINDING_TERMS_KEY not in terms:
        return {}
    raw = terms.get(BINDING_TERMS_KEY)
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        items: List[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise AttestationReferenceError(
            f"terms.{BINDING_TERMS_KEY} must be a list of binding objects"
        )
    if len(items) > MAX_ATTESTATION_BINDINGS:
        raise AttestationReferenceError(
            f"too many attestation bindings: at most {MAX_ATTESTATION_BINDINGS} are allowed "
            f"(got {len(items)})"
        )
    if not items:
        return {}

    # Lazy import: only contracts that actually declare bindings touch this
    # module's dependency.  ``normalize_binding`` / ``binding_digest`` are pure.
    from ifrontier.services import attestation_reference as reference

    bindings: Dict[str, Dict[str, Any]] = {}
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise AttestationReferenceError(
                f"terms.{BINDING_TERMS_KEY}[{index}] must be a binding object"
            )
        try:
            binding = reference.normalize_binding(item)
            digest = reference.binding_digest(binding)
        except (ValueError, TypeError) as exc:
            raise AttestationReferenceError(
                f"terms.{BINDING_TERMS_KEY}[{index}] is malformed: {exc}"
            ) from exc
        if digest in bindings:
            raise AttestationReferenceError(
                f"duplicate attestation binding digest {digest} in terms.{BINDING_TERMS_KEY}"
            )
        bindings[digest] = binding
    return bindings


# ---------------------------------------------------------------------------
# Condition usage validation
# ---------------------------------------------------------------------------


def _register_ref(
    ref: str,
    *,
    bindings: Mapping[str, Mapping[str, Any]],
    state: Dict[str, int],
    refs: List[str],
    contract_id: Optional[str],
) -> None:
    state["count"] += 1
    if state["count"] > MAX_ATTESTATION_REFS_PER_CONDITION:
        raise _error(
            "attestation reference budget exceeded: a condition may reference at most "
            f"{MAX_ATTESTATION_REFS_PER_CONDITION} attestation results",
            contract_id=contract_id,
        )
    digest = ref[len(ATTESTATION_VAR_PREFIX) :]
    if digest not in bindings:
        raise _error(
            f"unbound attestation reference {ref!r}: its digest is not declared in "
            f"terms.{BINDING_TERMS_KEY}",
            contract_id=contract_id,
        )
    refs.append(ref)


def _validate_condition_node(
    node: Any,
    *,
    bindings: Mapping[str, Mapping[str, Any]],
    refs: List[str],
    state: Dict[str, int],
    contract_id: Optional[str],
) -> None:
    if isinstance(node, bool):
        return
    if not isinstance(node, Mapping):
        if _contains_attestation_var(node):
            raise _error(
                "attestation reference is only allowed as a direct ==/!= operand",
                contract_id=contract_id,
            )
        return

    op = str(node.get("op") or "")
    if op in {"and", "or"}:
        args = node.get("args")
        if isinstance(args, list):
            for arg in args:
                _validate_condition_node(
                    arg,
                    bindings=bindings,
                    refs=refs,
                    state=state,
                    contract_id=contract_id,
                )
        elif _contains_attestation_var(node):
            raise _error(
                "attestation reference is only allowed as a direct ==/!= operand",
                contract_id=contract_id,
            )
        return
    if op == "not":
        _validate_condition_node(
            node.get("arg"),
            bindings=bindings,
            refs=refs,
            state=state,
            contract_id=contract_id,
        )
        return

    if op in {"==", "!="}:
        left = node.get("left")
        right = node.get("right")
        left_ref = attestation_ref_of_operand(left)
        right_ref = attestation_ref_of_operand(right)
        if left_ref is None and right_ref is None:
            if _contains_attestation_var(left) or _contains_attestation_var(right):
                raise _error(
                    "attestation reference is only allowed as a direct ==/!= operand; "
                    "arithmetic, ordering and computed operands are not allowed",
                    contract_id=contract_id,
                )
            return
        for ref in (left_ref, right_ref):
            if ref is not None:
                _register_ref(
                    ref,
                    bindings=bindings,
                    state=state,
                    refs=refs,
                    contract_id=contract_id,
                )
        if left_ref is not None and right_ref is None and not isinstance(right, str):
            raise _error(
                "attestation comparisons only allow a string constant or another "
                "attestation variable on the other side",
                contract_id=contract_id,
            )
        if right_ref is not None and left_ref is None and not isinstance(left, str):
            raise _error(
                "attestation comparisons only allow a string constant or another "
                "attestation variable on the other side",
                contract_id=contract_id,
            )
        return

    if _contains_attestation_var(node):
        raise _error(
            "attestation reference only supports ==/!= comparisons; arithmetic, "
            "ordering and amount/quantity use are not allowed",
            contract_id=contract_id,
        )


def validate_condition_usage(
    condition: Any,
    *,
    bindings: Mapping[str, Mapping[str, Any]],
    contract_id: Optional[str] = None,
) -> Tuple[str, ...]:
    """Validate one (already normalised) rule condition's attestation usage.

    Returns the attestation reference occurrences in evaluation order.  Raises
    :class:`AttestationReferenceError` for unbound digests, arithmetic/ordering/
    amount use, comparisons with non-string operands, or over-budget use.
    Conditions without any attestation reference are accepted unchanged.
    """

    refs: List[str] = []
    state = {"count": 0}
    _validate_condition_node(
        condition,
        bindings=bindings,
        refs=refs,
        state=state,
        contract_id=contract_id,
    )
    return tuple(refs)


# ---------------------------------------------------------------------------
# Whole-terms validation and execution context
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContractAttestationSpec:
    """Validated attestation surface of one contract's terms."""

    contract_id: Optional[str]
    bindings: Mapping[str, Dict[str, Any]]
    bindings_declared: bool
    refs: Tuple[str, ...] = ()

    @property
    def has_attestation(self) -> bool:
        """Whether this contract declares or references attestation at all."""

        return bool(self.bindings_declared or self.refs)

    def new_context(
        self,
        *,
        contract_id: Optional[str] = None,
        as_of: Any = None,
        max_refs: int = MAX_ATTESTATION_REFS_PER_CONDITION,
        dependency_snapshot: Any = None,
    ) -> "AttestationEvaluationContext":
        return AttestationEvaluationContext(
            contract_id=str(contract_id or self.contract_id or ""),
            as_of=as_of,
            bindings=self.bindings,
            max_refs=max_refs,
            dependency_snapshot=dependency_snapshot,
        )


def validate_contract_terms(
    terms: Any,
    *,
    contract_id: Optional[str] = None,
    normalize_condition: Any = None,
) -> ContractAttestationSpec:
    """Validate the attestation surface of contract ``terms``.

    * ``attestation_bindings`` is validated with ``normalize_binding`` /
      ``binding_digest`` and capped at :data:`MAX_ATTESTATION_BINDINGS`.
    * Every rule condition is checked; ``normalize_condition`` (the contract
      service's canonicaliser) is applied first when provided so legacy
      ``{"==": [a, b]}`` spellings are seen in canonical form.
    * Attestation variables anywhere outside rule conditions (top-level terms,
      transfers, schedules, quantities, ...) are rejected.

    Returns a :class:`ContractAttestationSpec`.  Terms without bindings and
    without attestation references return an empty spec and trigger no
    attestation import or read.  Raises :class:`AttestationReferenceError`
    (``ValueError``) on any violation.
    """

    if not isinstance(terms, Mapping):
        return ContractAttestationSpec(
            contract_id=contract_id, bindings={}, bindings_declared=False, refs=()
        )

    bindings = declared_bindings(terms)
    bindings_declared = BINDING_TERMS_KEY in terms and terms.get(BINDING_TERMS_KEY) is not None

    for key, value in terms.items():
        if key in {BINDING_TERMS_KEY, "rules"}:
            continue
        if _contains_attestation_var(value):
            raise _error(
                f"attestation reference is only allowed in rule conditions; found under terms.{key}",
                contract_id=contract_id,
            )

    all_refs: List[str] = []
    rules = terms.get("rules")
    if isinstance(rules, (list, tuple)):
        for index, rule in enumerate(rules):
            if not isinstance(rule, Mapping):
                if _contains_attestation_var(rule):
                    raise _error(
                        "attestation reference is only allowed in rule conditions; "
                        f"found under rules[{index}]",
                        contract_id=contract_id,
                    )
                continue
            for key, value in rule.items():
                if key == "condition":
                    continue
                if _contains_attestation_var(value):
                    raise _error(
                        "attestation reference is only allowed in rule.condition; "
                        f"found under rules[{index}].{key}",
                        contract_id=contract_id,
                    )
            raw_condition = rule.get("condition", True)
            condition = (
                normalize_condition(raw_condition)
                if callable(normalize_condition)
                else raw_condition
            )
            all_refs.extend(
                validate_condition_usage(
                    condition, bindings=bindings, contract_id=contract_id
                )
            )
    elif _contains_attestation_var(rules):
        raise _error(
            "attestation reference is only allowed in rule conditions; found under terms.rules",
            contract_id=contract_id,
        )

    return ContractAttestationSpec(
        contract_id=contract_id,
        bindings=bindings,
        bindings_declared=bindings_declared,
        refs=tuple(all_refs),
    )


class AttestationEvaluationContext:
    """Per-condition read context: bindings, evaluation time, budget and cache.

    A fresh context is created for each rule condition so the reference budget
    is enforced per condition and evaluation is deterministic.  It is read-only
    with respect to the database.
    """

    __slots__ = (
        "contract_id",
        "as_of",
        "bindings",
        "max_refs",
        "used",
        "_cache",
        "dependency_snapshot",
    )

    def __init__(
        self,
        *,
        contract_id: str,
        as_of: Any,
        bindings: Mapping[str, Mapping[str, Any]],
        max_refs: int = MAX_ATTESTATION_REFS_PER_CONDITION,
        dependency_snapshot: Any = None,
    ) -> None:
        self.contract_id = str(contract_id or "")
        self.as_of = as_of
        self.bindings: Dict[str, Dict[str, Any]] = {
            str(digest): dict(binding) for digest, binding in dict(bindings or {}).items()
        }
        self.max_refs = int(max_refs)
        self.used = 0
        self._cache: Dict[str, str] = {}
        # Optional per-``run_rules`` failure/claims cache (never shared across
        # ticks); None keeps a fresh read for direct evaluate_ref callers.
        self.dependency_snapshot = dependency_snapshot


def attestation_status_for_result(result: Mapping[str, Any]) -> str:
    """Map one ``resolve_binding`` result to the closed condition status set."""

    if not isinstance(result, Mapping):
        raise AttestationReferenceError("attestation resolution returned a malformed result")
    if bool(result.get("resolved")) and bool(result.get("accepted")):
        return STATUS_ACCEPTED
    if not bool(result.get("resolved")):
        raw = str(result.get("status") or "").strip().upper()
        if raw in _UNRESOLVED_STATUSES:
            return raw
        return STATUS_NOT_ACCEPTED
    return STATUS_NOT_ACCEPTED


def evaluate_ref(ref: str, context: AttestationEvaluationContext) -> str:
    """Resolve one ``attestation:<digest>`` reference for a running condition.

    Uses only the declared, digest-matched binding; calls
    ``attestation_reference.resolve_binding(..., observer_id=None,
    contract_id=..., as_of=context.as_of)`` (trusted internal read; no adapter,
    no event, no write, no investigation) and returns one of
    :data:`ATTESTATION_STATUSES`.

    Raises :class:`AttestationReferenceError` when the reference is malformed,
    unbound, over budget, or when resolution returns a binding whose digest
    does not match the declared one.  Any reference-layer exception propagates
    so the caller's rule transaction rolls back without side effects.

    Raises :class:`AttestationDependencyPending` (internal, caught per rule by
    the contract runner) before resolution when the bound cases' result for
    this cycle is unknown because of a system computation failure.  Ordinary
    certification results (including NOT_FOUND / NO_REPORT / DEFAULT_PASS /
    NOT_YET_ISSUED) and fixed historical versions resolve normally.
    """

    if not isinstance(context, AttestationEvaluationContext):
        raise AttestationReferenceError(
            "attestation references can only be evaluated inside contract rule execution"
        )
    if not isinstance(ref, str) or not ref.startswith(ATTESTATION_VAR_PREFIX):
        raise AttestationReferenceError(f"invalid attestation reference {ref!r}")
    context.used += 1
    if context.used > context.max_refs:
        raise AttestationReferenceError(
            "attestation reference budget exceeded: a condition may reference at most "
            f"{context.max_refs} attestation results"
        )
    digest = ref[len(ATTESTATION_VAR_PREFIX) :]
    binding = context.bindings.get(digest)
    if binding is None:
        raise AttestationReferenceError(
            f"unbound attestation reference {ref!r}: its digest is not declared in "
            f"terms.{BINDING_TERMS_KEY}"
        )
    cached = context._cache.get(digest)
    if cached is not None:
        return cached

    # Lazy import keeps legacy contracts entirely free of attestation imports.
    from ifrontier.services import attestation_reference as reference

    dependency = reference.binding_dependency_deferred(
        binding,
        as_of=context.as_of,
        contract_id=context.contract_id,
        snapshot=getattr(context, "dependency_snapshot", None),
    )
    if dependency.get("deferred"):
        raise AttestationDependencyPending(
            ref,
            failure_kind=str(dependency.get("failure_kind") or "computation"),
            reason=str(dependency.get("reason") or "attestation_computation_pending"),
        )

    result = reference.resolve_binding(
        binding,
        as_of=context.as_of,
        observer_id=None,
        contract_id=context.contract_id,
    )
    if not isinstance(result, Mapping):
        raise AttestationReferenceError("attestation resolution returned a malformed result")
    if result.get("resolved"):
        returned = result.get("binding")
        if not isinstance(returned, Mapping):
            raise AttestationReferenceError(
                "attestation resolution omitted the resolved binding"
            )
        try:
            returned_digest = reference.binding_digest(returned)
        except (ValueError, TypeError) as exc:
            raise AttestationReferenceError(
                f"attestation resolution returned a malformed binding: {exc}"
            ) from exc
        if returned_digest != digest:
            raise AttestationReferenceError(
                f"attestation resolution returned a different binding than {ref!r}; "
                "refusing to use it"
            )
    status = attestation_status_for_result(result)
    context._cache[digest] = status
    return status
