"""Amendment expiry module for half-open effective windows, overlap detection, and expiry."""

from lease_rag_broker.amendment_expiry.contracts import (
    AmendmentWindowStatus,
    CacheDigestBundle,
    ExpiryMutationRequest,
    ExpiryMutationResult,
    WindowOverlapConflict,
    WindowResolutionResult,
)
from lease_rag_broker.amendment_expiry.service import AmendmentExpiryService
# Atomic version replacement / handover / ledger adjudication (M8) is re-exported
# here so callers can use the natural M4 entry point. The version_swap package has
# no import-time dependency back on this package (window math is lazily imported).
from lease_rag_broker.version_swap import (
    AtomicReplaceRequest,
    AtomicReplaceResult,
    ConflictDetail,
    EditionConflictError,
    HandoverReceipt,
    LedgerAdjudicationReport,
    AdjudicationItem,
    TermComparison,
    VersionSwapService,
    build_handover_receipt,
    classify_receipt,
    adjudicate_receipts,
)

__all__ = [
    "AmendmentExpiryService",
    "AmendmentWindowStatus",
    "CacheDigestBundle",
    "ExpiryMutationRequest",
    "ExpiryMutationResult",
    "WindowOverlapConflict",
    "WindowResolutionResult",
    # Atomic swap & handover & adjudication
    "VersionSwapService",
    "AtomicReplaceRequest",
    "AtomicReplaceResult",
    "HandoverReceipt",
    "TermComparison",
    "ConflictDetail",
    "EditionConflictError",
    "AdjudicationItem",
    "LedgerAdjudicationReport",
    "build_handover_receipt",
    "classify_receipt",
    "adjudicate_receipts",
]
