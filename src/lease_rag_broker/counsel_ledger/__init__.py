"""Counsel ledger module for multi-hop tracing, certification receipts, and end-to-end brokerage."""

from lease_rag_broker.counsel_ledger.contracts import (
    CounselQueryRequest,
    CounselReceipt,
    HopTrace,
    LedgerSummary,
)
from lease_rag_broker.counsel_ledger.service import CounselLedgerService
from lease_rag_broker.version_swap import (
    AtomicReplaceRequest,
    AtomicReplaceResult,
    ConflictDetail,
    EditionConflictError,
    HandoverReceipt,
    LedgerAdjudicationReport,
    VersionSwapService,
)

__all__ = [
    "CounselLedgerService",
    "CounselQueryRequest",
    "CounselReceipt",
    "HopTrace",
    "LedgerSummary",
    # M8 atomic swap / handover / adjudication
    "VersionSwapService",
    "AtomicReplaceRequest",
    "AtomicReplaceResult",
    "HandoverReceipt",
    "ConflictDetail",
    "EditionConflictError",
    "LedgerAdjudicationReport",
]
