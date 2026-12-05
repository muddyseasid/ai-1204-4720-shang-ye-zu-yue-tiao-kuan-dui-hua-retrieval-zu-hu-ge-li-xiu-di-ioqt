"""Contracts for atomic edition replacement, handover receipts, and ledger adjudication."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

DEPRECATED_EDITION_STATUSES: frozenset[str] = frozenset({"superseded", "expired", "revoked"})

# Machine-readable conflict codes returned when a replacement/ingest candidate is rejected.
CONFLICT_OVERLAP_WINDOW = "OVERLAP_WINDOW"
CONFLICT_EDITION_ALREADY_DEPRECATED = "EDITION_ALREADY_DEPRECATED"
CONFLICT_CANDIDATE_DEPRECATED = "CANDIDATE_DEPRECATED"
CONFLICT_DUPLICATE_ACTIVE_ID = "DUPLICATE_ACTIVE_EDITION_ID"
CONFLICT_INVALID_WINDOW = "INVALID_EFFECTIVE_WINDOW"
CONFLICT_UNKNOWN_LEASE = "UNKNOWN_LEASE"
CONFLICT_OLD_NOT_FOUND = "OLD_EDITION_NOT_FOUND"
CONFLICT_LEASE_MISMATCH = "LEASE_ID_MISMATCH"
CONFLICT_MISSING_FIELD = "MISSING_REQUIRED_FIELD"

# Ledger adjudication verdicts.
DISPOSITION_CHANGED = "changed"
DISPOSITION_MAINTAINED = "maintained"
VERDICT_CHANGED = "CHANGED"
VERDICT_MAINTAINED = "MAINTAINED"


class EditionConflictError(ValueError):
    """Raised when a replacement/ingest candidate violates strict version invariants.

    The operation is rejected before any write; ``conflicts`` carries the full
    structured explanation (overlap intervals or deprecated-version evidence).
    """

    code = "EDITION_INGEST_CONFLICT"

    def __init__(self, conflicts: list["ConflictDetail"] | list[dict[str, Any]], message: str | None = None) -> None:
        self.conflicts: list[ConflictDetail] = [
            c if isinstance(c, ConflictDetail) else ConflictDetail(**c) for c in conflicts
        ]
        if message is None:
            codes = ", ".join(sorted({c.code for c in self.conflicts})) or "edition_conflict"
            message = f"Edition ingestion/replacement rejected with {len(self.conflicts)} conflict(s): {codes}"
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "code": self.code,
            "conflict_count": len(self.conflicts),
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


# Exception naming aliases.
VersionConflictError = EditionConflictError
SwapConflictError = EditionConflictError
ReplacementConflictError = EditionConflictError
EditionIngestConflictError = EditionConflictError


@dataclass(frozen=True)
class ConflictDetail:
    """Single structured conflict explaining why an edition cannot be stored."""

    code: str
    message: str
    lease_id: str = ""
    candidate_edition_id: str = ""
    existing_edition_id: str = ""
    overlap_start: str = ""
    overlap_end: str = ""
    severity: str = "REJECT"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AtomicReplaceRequest:
    """Input for the atomic two-step consolidation (retire old + insert new in one tx)."""

    new_edition: dict[str, Any]
    old_edition_id: str | None = None
    expected_old_version: int | None = None
    reason: str = "atomic_version_replace"
    effective_at: str | None = None
    clip_old_window: bool = True
    adjudicate: bool = False
    handover_overrides: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AtomicReplaceRequest":
        new_edition = payload.get("new_edition") or payload.get("edition") or {}
        if not isinstance(new_edition, dict):
            raise ValueError("AtomicReplaceRequest requires a 'new_edition'/'edition' object")
        return cls(
            new_edition=new_edition,
            old_edition_id=payload.get("old_edition_id") or payload.get("old_edition"),
            expected_old_version=(
                int(payload["expected_old_version"])
                if payload.get("expected_old_version") is not None
                else None
            ),
            reason=str(payload.get("reason", "atomic_version_replace")),
            effective_at=payload.get("effective_at"),
            clip_old_window=bool(payload.get("clip_old_window", True)),
            adjudicate=bool(payload.get("adjudicate", False)),
            handover_overrides=dict(payload.get("handover_overrides") or {}),
        )


@dataclass(frozen=True)
class TermComparison:
    """Side-by-side old/new value for one handover term (rent, penalty, effective date, ...)."""

    key: str
    label: str
    old_value: Any
    new_value: Any
    old_display: str
    new_display: str
    old_quote: str = ""
    new_quote: str = ""
    restated: bool = True
    carried_over: bool = False
    changed: bool = False
    old_source: str = "edition_record"
    new_source: str = "text_extraction"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HandoverReceipt:
    """Certified handover document listing old/new rent, penalty and effective dates."""

    swap_id: str
    receipt_hash: str
    created_at: str
    lease_id: str
    tenant_id: str
    old_edition_id: str
    new_edition_id: str
    old_version: int
    new_version: int
    switch_at: str
    reason: str
    rent: TermComparison
    penalty: TermComparison
    effective_date: TermComparison
    notice_period: TermComparison | None = None
    deposit_months: TermComparison | None = None
    fields: tuple[TermComparison, ...] = ()
    changed_keys: tuple[str, ...] = ()
    carried_keys: tuple[str, ...] = ()
    restated_keys: tuple[str, ...] = ()
    summary: str = ""
    tombstone_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        # Flat side-by-side aliases for callers that read old/new dimensions directly.
        payload.update(
            {
                "rent_old": self.rent.old_value,
                "rent_new": self.rent.new_value,
                "rent_old_display": self.rent.old_display,
                "rent_new_display": self.rent.new_display,
                "rent_carried_over": self.rent.carried_over,
                "penalty_old": self.penalty.old_value,
                "penalty_new": self.penalty.new_value,
                "penalty_old_display": self.penalty.old_display,
                "penalty_new_display": self.penalty.new_display,
                "effective_date_old": self.effective_date.old_value,
                "effective_date_new": self.effective_date.new_value,
                "effective_date_old_display": self.effective_date.old_display,
                "effective_date_new_display": self.effective_date.new_display,
            }
        )
        return payload


@dataclass(frozen=True)
class AdjudicationItem:
    """Ledger entry recording whether one historical receipt was changed or maintained."""

    trace_id: str
    session_id: str
    tenant_id: str
    as_of: str
    disposition: str
    verdict: str
    reason: str
    original_top_edition_id: str
    original_top_clause_no: str
    original_answer_excerpt: str
    invalidated_citation_ids: tuple[str, ...]
    switch_at: str
    invalidated_reference_ids: tuple[str, ...] = ()
    superseding_trace_id: str = ""
    revised_top_edition_id: str = ""
    revised_top_clause_no: str = ""
    revised_answer_excerpt: str = ""
    conclusion_carried: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerAdjudicationReport:
    """Append-only ledger write-up of changed vs maintained historical conclusions."""

    adjudication_id: str
    report_hash: str
    created_at: str
    swap_id: str
    lease_id: str
    tenant_id: str
    policy_note: str
    scanned_count: int
    affected_count: int
    changed_count: int
    maintained_count: int
    items: tuple[AdjudicationItem, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "adjudication_id": self.adjudication_id,
            "report_hash": self.report_hash,
            "created_at": self.created_at,
            "swap_id": self.swap_id,
            "lease_id": self.lease_id,
            "tenant_id": self.tenant_id,
            "policy_note": self.policy_note,
            "scanned_count": self.scanned_count,
            "affected_count": self.affected_count,
            "changed_count": self.changed_count,
            "maintained_count": self.maintained_count,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class AtomicReplaceResult:
    """Outcome of an atomic version replacement and its handover receipt."""

    handover: HandoverReceipt
    old_edition: dict[str, Any]
    new_edition: dict[str, Any]
    tombstone: dict[str, Any]
    post_scan_conflicts: tuple[dict[str, Any], ...] = ()
    caches_invalidated: bool = True
    adjudication: LedgerAdjudicationReport | None = None

    @property
    def receipt(self) -> HandoverReceipt:
        """Alias for ``handover`` (the certified handover receipt)."""
        return self.handover

    @property
    def swap_receipt(self) -> HandoverReceipt:
        return self.handover

    @property
    def swap_id(self) -> str:
        return self.handover.swap_id

    @property
    def rent(self) -> TermComparison:
        return self.handover.rent

    @property
    def penalty(self) -> TermComparison:
        return self.handover.penalty

    @property
    def effective_date(self) -> TermComparison:
        return self.handover.effective_date

    @property
    def handover_receipt(self) -> HandoverReceipt:
        return self.handover

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "replaced",
            "swap_id": self.handover.swap_id,
            "handover": self.handover.to_dict(),
            "receipt": self.handover.to_dict(),
            "old_edition": self.old_edition,
            "new_edition": self.new_edition,
            "tombstone": self.tombstone,
            "post_scan_conflicts": list(self.post_scan_conflicts),
            "caches_invalidated": self.caches_invalidated,
            "adjudication": self.adjudication.to_dict() if self.adjudication is not None else None,
        }
