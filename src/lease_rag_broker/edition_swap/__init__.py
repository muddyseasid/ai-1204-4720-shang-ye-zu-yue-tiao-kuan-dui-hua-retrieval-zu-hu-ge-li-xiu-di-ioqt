"""Compatibility package alias for :mod:`lease_rag_broker.version_swap`.

The canonical implementation lives in ``lease_rag_broker.version_swap`` (M8); this
package re-exports its public API for callers using the "edition swap" vocabulary.
"""

from lease_rag_broker.version_swap import (  # noqa: F401
    ADJUDICATION_POLICY_NOTE,
    AtomicReplaceRequest,
    AtomicReplaceResult,
    ConflictDetail,
    EditionConflictError,
    HandoverReceipt,
    LedgerAdjudicationReport,
    AdjudicationItem,
    TermComparison,
    VersionSwapService,
    adjudicate_receipts,
    build_adjudication_report,
    build_handover_receipt,
    classify_receipt,
)
from lease_rag_broker.version_swap.service import (  # noqa: F401
    AtomicSwapService,
    EditionSwapService,
    SwapService,
    VersionReplacementService,
)

__all__ = [
    "VersionSwapService",
    "EditionSwapService",
    "VersionReplacementService",
    "AtomicSwapService",
    "SwapService",
    "AtomicReplaceRequest",
    "AtomicReplaceResult",
    "HandoverReceipt",
    "TermComparison",
    "ConflictDetail",
    "EditionConflictError",
    "AdjudicationItem",
    "LedgerAdjudicationReport",
    "build_handover_receipt",
    "build_adjudication_report",
    "classify_receipt",
    "adjudicate_receipts",
    "ADJUDICATION_POLICY_NOTE",
]
