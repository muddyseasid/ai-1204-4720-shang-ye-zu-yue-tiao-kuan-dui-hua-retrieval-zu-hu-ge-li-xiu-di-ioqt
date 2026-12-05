"""Compatibility shim: atomic edition swap API re-exported under the M4 package.

Callers that naturally look for the replacement workflow next to amendment expiry
can import from ``lease_rag_broker.amendment_expiry.swap`` (or directly from
``lease_rag_broker.amendment_expiry`` / ``lease_rag_broker.version_swap``).
"""

from lease_rag_broker.version_swap import (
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
    build_adjudication_report,
    build_handover_receipt,
    classify_receipt,
    adjudicate_receipts,
)
from lease_rag_broker.version_swap.service import (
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
