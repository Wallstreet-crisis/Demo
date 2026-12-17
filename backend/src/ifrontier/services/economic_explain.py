"""Deterministic, read-only economic explanations (设计 14 §2/§3/§7/§8).

This module is deliberately *read-only*: every function only issues SELECTs
against the existing SQLite tables (accounts, positions, ledger_entries,
contracts, events, rights, right_events, game_meta).  It never calls
``ContractService``/``ledger``/``rights`` write helpers, never advances the
game clock, never sends messages and never contacts a model.  In particular it
does not call ``rights.get_credential`` because that helper persists lazy
expiry and would turn a read into a write.

The unit of authority is the caller-supplied observer (private view) or the
public view.  Unauthorised callers receive the same generic denial regardless
of whether the target exists.  Public history only exposes explicitly public
entries and never leaks internal identifiers.

"""

from .explanations.sources import (
    SCHEMA_VERSION,
)
from .explanations.receipts import (
    explain_contract_execution,
)
from .explanations.contracts import (
    explain_contract,
    explain_settlement_event,
)
from .explanations.accounts import (
    compare_account_paths,
    explain_account_period,
)
from .explanations.history import (
    explain_public_history,
    explain_role_review,
)
from .explanations.counterfactual import (
    simulate_contract_rule_choice,
)

__all__ = ['SCHEMA_VERSION', 'explain_contract_execution', 'explain_contract', 'explain_settlement_event', 'compare_account_paths', 'explain_account_period', 'explain_public_history', 'explain_role_review', 'simulate_contract_rule_choice']
