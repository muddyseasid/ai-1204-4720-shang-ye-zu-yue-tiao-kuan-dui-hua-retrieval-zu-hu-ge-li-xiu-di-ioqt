"""Version swap service: strict conflict validation and atomic edition replacement."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from lease_rag_broker.core import LeaseStore, OptimisticLockError, compute_sha256_digest
from lease_rag_broker.version_swap.adjudication import adjudicate_receipts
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
    AtomicReplaceRequest,
    AtomicReplaceResult,
    ConflictDetail,
    EditionConflictError,
    LedgerAdjudicationReport,
)
from lease_rag_broker.version_swap.handover import build_handover_receipt


def _parse_iso_utc(ts: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp (local copy to keep M8 dependency-free)."""
    cleaned = str(ts).strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class VersionSwapService:
    """Validates replacement candidates and commits old-retire + new-insert atomically."""

    def __init__(self, store: LeaseStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or {}
        self.config_digest = compute_sha256_digest(self.policy)[:24]

    # ------------------------------------------------------------------ validation
    def validate_candidate(
        self,
        candidate: dict[str, Any],
        *,
        old_edition_id: str | None = None,
    ) -> list[ConflictDetail]:
        """Return every conflict that would reject strict storage of ``candidate``.

        The designated ``old_edition_id`` is excluded from overlap comparison because
        the atomic replacement retires it in the same transaction.
        """
        conflicts: list[ConflictDetail] = []
        candidate_id = str(candidate.get("edition_id") or "")
        lease_id = str(candidate.get("lease_id") or "")

        for field in ("edition_id", "lease_id", "effective_start", "effective_end", "raw_text"):
            if candidate.get(field) in (None, ""):
                conflicts.append(
                    ConflictDetail(
                        code=CONFLICT_MISSING_FIELD,
                        message=f"候选版本缺少必填字段 '{field}'，拒绝入库。",
                        lease_id=lease_id,
                        candidate_edition_id=candidate_id,
                    )
                )
        if conflicts:
            return conflicts

        # Window structural validation (half-open [start, end) requires start < end).
        try:
            start = _parse_iso_utc(str(candidate["effective_start"]))
            end = _parse_iso_utc(str(candidate["effective_end"]))
            if end <= start:
                conflicts.append(
                    ConflictDetail(
                        code=CONFLICT_INVALID_WINDOW,
                        message=(
                            f"候选版本 {candidate_id} 的生效窗无效："
                            f"{candidate['effective_start']} >= {candidate['effective_end']}，"
                            "半开区间要求 effective_start < effective_end。"
                        ),
                        lease_id=lease_id,
                        candidate_edition_id=candidate_id,
                        overlap_start=str(candidate["effective_start"]),
                        overlap_end=str(candidate["effective_end"]),
                    )
                )
        except (ValueError, TypeError) as exc:
            conflicts.append(
                ConflictDetail(
                    code=CONFLICT_INVALID_WINDOW,
                    message=f"候选版本 {candidate_id} 的生效时间无法解析：{exc}",
                    lease_id=lease_id,
                    candidate_edition_id=candidate_id,
                )
            )

        if self.store.get_lease_agreement(lease_id) is None:
            conflicts.append(
                ConflictDetail(
                    code=CONFLICT_UNKNOWN_LEASE,
                    message=f"租约 {lease_id} 尚未登记，无法为版本 {candidate_id} 入库（请先登记租约）。",
                    lease_id=lease_id,
                    candidate_edition_id=candidate_id,
                )
            )

        candidate_status = str(candidate.get("status", "active"))
        if candidate_status in DEPRECATED_EDITION_STATUSES:
            conflicts.append(
                ConflictDetail(
                    code=CONFLICT_CANDIDATE_DEPRECATED,
                    message=(
                        f"候选版本 {candidate_id} 自身状态为 '{candidate_status}'（已废弃），"
                        "已废弃版本不得作为新版本入库；请使用新的 edition_id 提交替代版本。"
                    ),
                    lease_id=lease_id,
                    candidate_edition_id=candidate_id,
                    existing_edition_id=candidate_id,
                )
            )

        existing_same_id = self.store.get_edition(candidate_id)
        if existing_same_id is not None:
            existing_status = str(existing_same_id.get("status", "active"))
            if existing_status in DEPRECATED_EDITION_STATUSES:
                conflicts.append(
                    ConflictDetail(
                        code=CONFLICT_EDITION_ALREADY_DEPRECATED,
                        message=(
                            f"版本 {candidate_id} 在台账中已是 '{existing_status}' 废弃状态"
                            f"（version={existing_same_id.get('version')}），重复入库被拒绝；"
                            "旧版只作墓碑保留、不得复用其版本号。"
                        ),
                        lease_id=lease_id,
                        candidate_edition_id=candidate_id,
                        existing_edition_id=candidate_id,
                    )
                )
            elif candidate_status == "active" and old_edition_id != candidate_id:
                conflicts.append(
                    ConflictDetail(
                        code=CONFLICT_DUPLICATE_ACTIVE_ID,
                        message=f"版本号 {candidate_id} 已存在且处于 active 状态，拒绝重复入库。",
                        lease_id=lease_id,
                        candidate_edition_id=candidate_id,
                        existing_edition_id=candidate_id,
                    )
                )

        # Resolve and cross-check the designated predecessor. The caller (atomic
        # replace) resolves the old id explicitly; standalone strict ingestion passes
        # None so a candidate's own supersedes link must NOT exempt its target from
        # overlap checks (otherwise an overlapping 'successor' could slip through).
        resolved_old_id = old_edition_id
        old_edition: dict[str, Any] | None = None
        if resolved_old_id and candidate_id == str(resolved_old_id):
            conflicts.append(
                ConflictDetail(
                    code=CONFLICT_DUPLICATE_ACTIVE_ID,
                    message=(
                        f"新版 edition_id '{candidate_id}' 与被替换旧版相同；原子换版必须使用"
                        "新的版本号，旧版行只做 superseded 墓碑保留，不得原地覆盖。"
                    ),
                    lease_id=lease_id,
                    candidate_edition_id=candidate_id,
                    existing_edition_id=str(resolved_old_id),
                )
            )
        if resolved_old_id:
            old_edition = self.store.get_edition(str(resolved_old_id))
            if old_edition is None:
                conflicts.append(
                    ConflictDetail(
                        code=CONFLICT_OLD_NOT_FOUND,
                        message=f"被替换的旧版 {resolved_old_id} 不存在，原子换版无法执行。",
                        lease_id=lease_id,
                        candidate_edition_id=candidate_id,
                        existing_edition_id=str(resolved_old_id),
                    )
                )
            elif str(old_edition.get("lease_id")) != lease_id:
                conflicts.append(
                    ConflictDetail(
                        code=CONFLICT_LEASE_MISMATCH,
                        message=(
                            f"旧版 {resolved_old_id} 属于租约 {old_edition.get('lease_id')}，"
                            f"与候选版本租约 {lease_id} 不一致。"
                        ),
                        lease_id=lease_id,
                        candidate_edition_id=candidate_id,
                        existing_edition_id=str(resolved_old_id),
                    )
                )

        # Half-open overlap against other ACTIVE amendments of the same lease.
        # The predecessor being retired in this transaction is excluded by design.
        if not any(c.code == CONFLICT_INVALID_WINDOW for c in conflicts):
            lease_editions = self.store.list_editions_for_lease(lease_id)
            active_amendments = [
                ed
                for ed in lease_editions
                if str(ed.get("edition_type", "amendment")) == "amendment"
                and str(ed.get("status", "active")) == "active"
                and str(ed["edition_id"]) != candidate_id
                and str(ed["edition_id"]) != str(resolved_old_id or "")
            ]
            try:
                c_start = _parse_iso_utc(str(candidate["effective_start"]))
                c_end = _parse_iso_utc(str(candidate["effective_end"]))
                for ed in active_amendments:
                    e_start = _parse_iso_utc(str(ed["effective_start"]))
                    e_end = _parse_iso_utc(str(ed["effective_end"]))
                    if e_end <= e_start:
                        continue
                    overlap_s = max(c_start, e_start)
                    overlap_e = min(c_end, e_end)
                    if overlap_s < overlap_e:  # touching boundary is not an overlap
                        conflicts.append(
                            ConflictDetail(
                                code=CONFLICT_OVERLAP_WINDOW,
                                message=(
                                    f"候选版本 {candidate_id} 的生效窗与同租约在效版本 "
                                    f"{ed['edition_id']} 重叠 "
                                    f"[{_format_iso_utc(overlap_s)}, {_format_iso_utc(overlap_e)})；"
                                    "原子换版只能替换指定旧版，重叠版本入库被拒绝（重叠只打标不拦的"
                                    "宽松两步入库路径除外）。"
                                ),
                                lease_id=lease_id,
                                candidate_edition_id=candidate_id,
                                existing_edition_id=str(ed["edition_id"]),
                                overlap_start=_format_iso_utc(overlap_s),
                                overlap_end=_format_iso_utc(overlap_e),
                            )
                        )
            except (ValueError, TypeError):
                # Window parse conflicts already recorded above.
                pass

        return conflicts

    def check_replacement_conflicts(self, request: AtomicReplaceRequest | dict[str, Any]) -> list[ConflictDetail]:
        """Public validation entry point returning structured conflicts (no raise)."""
        req = self._coerce_request(request)
        old_id = req.old_edition_id or req.new_edition.get("supersedes_id")
        return self.validate_candidate(req.new_edition, old_edition_id=old_id)

    # ------------------------------------------------------------------ strict ingest
    def ingest_strict(self, edition: dict[str, Any]) -> dict[str, Any]:
        """Strict ingestion for a standalone edition: reject overlap/deprecated conflicts."""
        conflicts = self.validate_candidate(edition, old_edition_id=None)
        if conflicts:
            raise EditionConflictError(conflicts)
        stored = self.store.upsert_amendment_edition(edition)
        self.rescan_overlap_flags(str(stored["lease_id"]))
        return stored

    # ------------------------------------------------------------------ atomic replace
    def replace_atomically(
        self,
        request: AtomicReplaceRequest | dict[str, Any],
        *,
        adjudicator: Any | None = None,
    ) -> AtomicReplaceResult:
        """Validate first, then commit old-retire + new-insert in one SQLite transaction.

        On any validation conflict :class:`EditionConflictError` is raised and no
        state changes: the old edition remains active and effective.
        """
        req = self._coerce_request(request)
        new_edition = dict(req.new_edition)
        old_id = req.old_edition_id or new_edition.get("supersedes_id")
        if not old_id:
            raise ValueError(
                "Atomic replacement requires old_edition_id or new_edition.supersedes_id"
            )

        before = self.store.get_edition(str(old_id))
        if before is None:
            raise KeyError(f"Unknown old edition_id '{old_id}'")
        if req.expected_old_version is not None and int(before["version"]) != int(req.expected_old_version):
            raise OptimisticLockError(
                "amendment_edition",
                str(old_id),
                int(req.expected_old_version),
                int(before["version"]),
            )

        conflicts = self.validate_candidate(new_edition, old_edition_id=str(old_id))
        if conflicts:
            # Validation failure: nothing has been written; old edition stays effective.
            raise EditionConflictError(conflicts)

        switch_at = req.effective_at or str(new_edition["effective_start"])
        # Tile the half-open windows exactly: old window closes at the new start so
        # the lease has a single operative amendment version at every boundary.
        retire_end: str | None = None
        if req.clip_old_window:
            try:
                old_start = _parse_iso_utc(str(before["effective_start"]))
                old_end = _parse_iso_utc(str(before["effective_end"]))
                new_start = _parse_iso_utc(str(new_edition["effective_start"]))
                if old_start <= new_start < old_end:
                    retire_end = _format_iso_utc(new_start)
            except (ValueError, TypeError):
                retire_end = None

        mutation = self.store.replace_edition_atomic(
            old_edition_id=str(old_id),
            expected_old_version=int(before["version"]),
            new_edition=new_edition,
            reason=req.reason,
            expired_at=switch_at,
            retire_effective_end=retire_end,
        )

        post_conflicts = self.rescan_overlap_flags(str(before["lease_id"]))

        handover = build_handover_receipt(
            old_edition=before,
            new_edition=mutation["new"],
            switch_at=switch_at,
            reason=req.reason,
            tombstone_id=mutation["tombstone"]["tombstone_id"],
            handover_overrides=req.handover_overrides,
        )
        self.store.record_handover_receipt(handover.to_dict())

        report: LedgerAdjudicationReport | None = None
        if req.adjudicate and adjudicator is not None:
            report = adjudicator(mutation=mutation, handover=handover, switch_at=switch_at)

        return AtomicReplaceResult(
            handover=handover,
            old_edition=mutation["old"],
            new_edition=mutation["new"],
            tombstone=mutation["tombstone"],
            post_scan_conflicts=tuple(c.to_dict() for c in post_conflicts),
            caches_invalidated=True,
            adjudication=report,
        )

    # Convenience aliases matching common naming in caller code.
    def replace_edition(self, request: AtomicReplaceRequest | dict[str, Any]) -> AtomicReplaceResult:
        return self.replace_atomically(request)

    def swap_version(self, request: AtomicReplaceRequest | dict[str, Any]) -> AtomicReplaceResult:
        return self.replace_atomically(request)

    def ingest_edition_strict(self, edition: dict[str, Any]) -> dict[str, Any]:
        return self.ingest_strict(edition)

    # ------------------------------------------------------------------ reads / helpers
    def get_handover_receipt(self, swap_id: str) -> dict[str, Any] | None:
        return self.store.get_handover_receipt(swap_id)

    def list_handover_receipts(self, lease_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_handover_receipts(lease_id=lease_id, limit=limit)

    def list_adjudication_reports(self, lease_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_adjudication_reports(lease_id=lease_id, limit=limit)

    def rescan_overlap_flags(self, lease_id: str) -> list[Any]:
        from lease_rag_broker.amendment_expiry.window_ledger import detect_amendment_overlaps

        editions = self.store.list_editions_for_lease(lease_id)
        conflicts = detect_amendment_overlaps(editions)
        flagged = {c.edition_a for c in conflicts} | {c.edition_b for c in conflicts}
        for ed in editions:
            ed_id = str(ed["edition_id"])
            should_flag = ed_id in flagged
            if bool(ed.get("conflict_flag")) != should_flag:
                self.store.set_edition_conflict_flag(ed_id, should_flag)
        return conflicts

    def adjudicate_ledger(
        self,
        *,
        lease_id: str,
        tenant_id: str,
        swap_id: str,
        invalidated_edition_ids: set[str],
        switch_at: str,
        reevaluate: Any | None = None,
        limit: int = 10000,
    ) -> LedgerAdjudicationReport:
        receipts = self.store.list_counsel_receipts(tenant_id=tenant_id, limit=limit)
        report = adjudicate_receipts(
            receipts,
            invalidated_edition_ids,
            swap_id=swap_id,
            lease_id=lease_id,
            tenant_id=tenant_id,
            switch_at=switch_at,
            reevaluate=reevaluate,
        )
        self.store.record_adjudication_report(report.to_dict())
        return report

    @staticmethod
    def _coerce_request(request: AtomicReplaceRequest | dict[str, Any]) -> AtomicReplaceRequest:
        if isinstance(request, AtomicReplaceRequest):
            return request
        if isinstance(request, dict):
            return AtomicReplaceRequest.from_dict(request)
        raise TypeError(f"Unsupported replacement request type: {type(request)!r}")


# Naming aliases for callers that use the domain vocabulary "edition swap / replacement".
EditionSwapService = VersionSwapService
VersionReplacementService = VersionSwapService
AtomicSwapService = VersionSwapService
SwapService = VersionSwapService

