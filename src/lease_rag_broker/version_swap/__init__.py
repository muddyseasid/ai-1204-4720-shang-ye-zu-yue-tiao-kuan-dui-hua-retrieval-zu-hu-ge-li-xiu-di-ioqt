"""M8 version_swap: atomic edition replacement, handover receipts, and ledger re-adjudication.

The module consolidates the legacy two-step replacement (expire old -> ingest new,
during which queries fall back to the master lease and overlaps are only flagged)
into a single validated atomic transaction, plus certified side-by-side handover
receipts and an append-only ledger adjudication of historical conclusions.
"""

from lease_rag_broker.version_swap.adjudication import (
    ADJUDICATION_POLICY_NOTE,
    AdjudicationItem,
    LedgerAdjudicationReport,
    adjudicate_receipts,
    build_adjudication_report,
    classify_receipt,
)
from lease_rag_broker.version_swap.contracts import (
    CONFLICT_CANDIDATE_DEPRECATED,
    CONFLICT_DUPLICATE_ACTIVE_ID,
    CONFLICT_EDITION_ALREADY_DEPRECATED,
    CONFLICT_INVALID_WINDOW,
    CONFLICT_LEASE_MISMATCH,
    CONFLICT_MISSING_FIELD,
    CONFLICT_OLD_NOT_FOUND,
    CONFLICT_OVERLAP_WINDOW,
    CONFLICT_UNKNOWN_LEASE,
    DEPRECATED_EDITION_STATUSES,
    DISPOSITION_CHANGED,
    DISPOSITION_MAINTAINED,
    VERDICT_CHANGED,
    VERDICT_MAINTAINED,
    AtomicReplaceRequest,
    AtomicReplaceResult,
    ConflictDetail,
    EditionConflictError,
    EditionIngestConflictError,
    HandoverReceipt,
    ReplacementConflictError,
    SwapConflictError,
    TermComparison,
    VersionConflictError,
)
from lease_rag_broker.version_swap.handover import build_handover_receipt
from lease_rag_broker.version_swap.service import (
    AtomicSwapService,
    EditionSwapService,
    SwapService,
    VersionReplacementService,
    VersionSwapService,
)

__all__ = [
    # Service
    "VersionSwapService",
    "EditionSwapService",
    "VersionReplacementService",
    "AtomicSwapService",
    "SwapService",
    # Requests / results / receipts
    "AtomicReplaceRequest",
    "AtomicReplaceResult",
    "HandoverReceipt",
    "TermComparison",
    "ConflictDetail",
    "EditionConflictError",
    "EditionIngestConflictError",
    "VersionConflictError",
    "SwapConflictError",
    "ReplacementConflictError",
    "AdjudicationItem",
    "LedgerAdjudicationReport",
    # Builders / adjudication
    "build_handover_receipt",
    "adjudicate_receipts",
    "build_adjudication_report",
    "classify_receipt",
    "ADJUDICATION_POLICY_NOTE",
    # Codes / constants
    "CONFLICT_OVERLAP_WINDOW",
    "CONFLICT_EDITION_ALREADY_DEPRECATED",
    "CONFLICT_CANDIDATE_DEPRECATED",
    "CONFLICT_DUPLICATE_ACTIVE_ID",
    "CONFLICT_INVALID_WINDOW",
    "CONFLICT_UNKNOWN_LEASE",
    "CONFLICT_OLD_NOT_FOUND",
    "CONFLICT_LEASE_MISMATCH",
    "CONFLICT_MISSING_FIELD",
    "DEPRECATED_EDITION_STATUSES",
    "DISPOSITION_CHANGED",
    "DISPOSITION_MAINTAINED",
    "VERDICT_CHANGED",
    "VERDICT_MAINTAINED",
]
