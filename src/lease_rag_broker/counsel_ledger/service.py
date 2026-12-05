"""End-to-end commercial lease counsel broker orchestrator and persistent ledger service."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from lease_rag_broker.amendment_expiry import (
    AmendmentExpiryService,
    ExpiryMutationRequest,
    ExpiryMutationResult,
)
from lease_rag_broker.core import LeaseStore, load_policy_config
from lease_rag_broker.counsel_ledger.contracts import (
    CounselQueryRequest,
    CounselReceipt,
    LedgerSummary,
)
from lease_rag_broker.counsel_ledger.trace_auditor import (
    assemble_counsel_receipt,
    summarize_receipts,
    verify_receipt_hash,
)
from lease_rag_broker.cross_reranker import CrossRerankerService, RerankRequest
from lease_rag_broker.dialogue_anchor import DialogueAnchorService
from lease_rag_broker.evidence_binder import (
    CalibrationReport,
    EvidenceBindRequest,
    EvidenceBinderService,
)
from lease_rag_broker.section_slicer import ClauseChunk, SectionSlicerService
from lease_rag_broker.tenant_isolator import (
    AclUpdateRequest,
    AclUpdateResult,
    TenantIsolatorService,
)
from lease_rag_broker.version_swap import (
    AtomicReplaceRequest,
    AtomicReplaceResult,
    EditionConflictError,
    HandoverReceipt,
    LedgerAdjudicationReport,
    VersionSwapService,
)


class CounselLedgerService:
    """Orchestrates M1..M6 over shared SQLite WAL state and records certified audit receipts."""

    def __init__(
        self,
        store: LeaseStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.slicer = SectionSlicerService(self.policy)
        self.anchor = DialogueAnchorService(self.policy)
        self.isolator = TenantIsolatorService(self.store, self.policy)
        self.expiry = AmendmentExpiryService(self.store, self.policy)
        self.swap = VersionSwapService(self.store, self.policy)
        self.reranker = CrossRerankerService(self.store, self.policy)
        self.binder = EvidenceBinderService(self.policy)

    def calibrate_evidence_temperature(self, pairs: list[dict[str, Any]]) -> CalibrationReport:
        return self.binder.calibrate_from_validation(pairs)

    def ask(self, request: CounselQueryRequest) -> CounselReceipt:
        all_editions = self.store.list_all_editions()
        all_chunks: list[ClauseChunk] = []
        edition_raw_texts: dict[str, str] = {}
        for ed in all_editions:
            edition_raw_texts[str(ed["edition_id"])] = str(ed["raw_text"])
            sliced = self.slicer.slice_edition_record(ed)
            all_chunks.extend(sliced.chunks)

        anchor_res = self.anchor.anchor_question(
            session_id=request.session_id,
            question=request.question,
            history=list(request.history),
        )

        isolation_res = self.isolator.filter_chunks(
            tenant_id=request.tenant_id,
            building_id=request.building_id,
            chunks=all_chunks,
            query_text=anchor_res.rewritten_query,
        )

        window_res = self.expiry.resolve_active_chunks(
            tenant_id=request.tenant_id,
            as_of=request.as_of,
            isolated_chunks=isolation_res.allowed_chunks,
        )

        cache_bundle = self.expiry.build_cache_bundle(
            tenant_id=request.tenant_id,
            building_id=request.building_id,
            as_of=request.as_of,
            rewritten_query=anchor_res.rewritten_query,
            acl_digest=isolation_res.acl_digest,
            amendment_digest=window_res.amendment_digest,
        )

        rerank_res = self.reranker.rerank(
            RerankRequest(
                tenant_id=request.tenant_id,
                building_id=request.building_id,
                query_text=anchor_res.rewritten_query,
                inferred_topics=anchor_res.inferred_topics,
                candidate_chunks=window_res.active_chunks,
                cache_bundle=cache_bundle,
                top_k=request.top_k,
                bm25_scale=request.bm25_scale,
                semantic_scale=request.semantic_scale,
            )
        )

        evidence_res = self.binder.bind_and_verify(
            EvidenceBindRequest(
                query_text=request.question,
                rewritten_query=anchor_res.rewritten_query,
                ranked_hits=rerank_res.hits,
                edition_raw_texts=edition_raw_texts,
                ood_flagged=anchor_res.ood_flagged,
                ood_reasons=anchor_res.ood_reasons,
                isolation_empty_code=isolation_res.empty_state_code,
                window_empty_code="" if isolation_res.is_empty else window_res.empty_state_code,
                cross_tenant_probe_detected=isolation_res.cross_tenant_probe_detected,
                probe_reasons=isolation_res.probe_reasons,
            )
        )

        receipt = assemble_counsel_receipt(
            request=request,
            total_sliced_chunks=len(all_chunks),
            anchor=anchor_res,
            isolation=isolation_res,
            window=window_res,
            rerank=rerank_res,
            evidence=evidence_res,
        )
        self.store.record_counsel_receipt(receipt.to_dict())
        return receipt

    def expire_amendment(self, request: ExpiryMutationRequest) -> ExpiryMutationResult:
        return self.expiry.expire_amendment(request)

    def update_tenant_acl(self, request: AclUpdateRequest) -> AclUpdateResult:
        return self.isolator.update_tenant_acl(request)

    # ------------------------------------------------------------------ M8 version swap
    def replace_edition(
        self,
        request: AtomicReplaceRequest | dict[str, Any],
        *,
        adjudicate: bool | None = None,
    ) -> AtomicReplaceResult:
        """Atomically replace an edition and (by default) write the ledger adjudication.

        The swap itself validates the candidate before any write: a conflict raises
        :class:`EditionConflictError` and the old edition stays effective. When
        adjudication is enabled (request flag or the ``adjudicate`` override),
        historical receipts touching the retired edition are differentially
        re-evaluated and a changed/maintained report is persisted.
        """
        req = self._coerce_swap_request(request)
        if adjudicate is not None and adjudicate != req.adjudicate:
            req = replace(req, adjudicate=adjudicate)

        def _run_adjudication(*, mutation: dict[str, Any], handover: HandoverReceipt, switch_at: str) -> LedgerAdjudicationReport:
            return self.adjudicate_swap(
                swap_id=handover.swap_id,
                lease_id=handover.lease_id,
                tenant_id=handover.tenant_id,
                invalidated_edition_ids={handover.old_edition_id},
                switch_at=switch_at,
            )

        return self.swap.replace_atomically(req, adjudicator=_run_adjudication)

    # Method-name aliases for the same atomic replacement workflow.
    def swap_edition(
        self,
        request: AtomicReplaceRequest | dict[str, Any],
        *,
        adjudicate: bool | None = None,
    ) -> AtomicReplaceResult:
        return self.replace_edition(request, adjudicate=adjudicate)

    def atomic_replace(
        self,
        request: AtomicReplaceRequest | dict[str, Any],
        *,
        adjudicate: bool | None = None,
    ) -> AtomicReplaceResult:
        return self.replace_edition(request, adjudicate=adjudicate)

    def ingest_edition_strict(self, edition: dict[str, Any]) -> dict[str, Any]:
        """Strict ingest that rejects overlapping or already-deprecated editions."""
        return self.swap.ingest_strict(edition)

    def adjudicate_swap(
        self,
        *,
        swap_id: str,
        lease_id: str,
        tenant_id: str,
        invalidated_edition_ids: set[str],
        switch_at: str,
    ) -> LedgerAdjudicationReport:
        """Scan the ledger and write the changed/maintained adjudication report.

        Affected receipts (citing a retired edition) are fully re-executed through
        the broker pipeline with their original question/timestamp; the original
        receipts remain untouched and hash-verifiable.
        """

        def _reevaluate(original: dict[str, Any]) -> dict[str, Any] | None:
            try:
                revised = self.ask(
                    CounselQueryRequest(
                        session_id=str(original.get("session_id", "RE-ADJUDICATION")),
                        turn_id=int(original.get("turn_id", 1) or 1),
                        tenant_id=str(original["tenant_id"]),
                        building_id=str(original["building_id"]),
                        as_of=str(original["as_of"]),
                        question=str(original.get("original_question") or original.get("rewritten_query") or ""),
                        history=(),
                        top_k=5,
                    )
                )
                return revised.to_dict()
            except Exception:  # noqa: BLE001 - adjudication must not discard the report
                return None

        return self.swap.adjudicate_ledger(
            lease_id=lease_id,
            tenant_id=tenant_id,
            swap_id=swap_id,
            invalidated_edition_ids=set(invalidated_edition_ids),
            switch_at=switch_at,
            reevaluate=_reevaluate,
        )

    def reassess_ledger_after_swap(self, **kwargs: Any) -> LedgerAdjudicationReport:
        """Alias for :meth:`adjudicate_swap` (ledger changed/maintained write-up)."""
        return self.adjudicate_swap(**kwargs)

    def reassess_ledger(self, **kwargs: Any) -> LedgerAdjudicationReport:
        return self.adjudicate_swap(**kwargs)

    def adjudicate_historical_receipts(self, **kwargs: Any) -> LedgerAdjudicationReport:
        return self.adjudicate_swap(**kwargs)

    def get_handover_receipt(self, swap_id: str) -> dict[str, Any] | None:
        return self.store.get_handover_receipt(swap_id)

    def list_handover_receipts(self, lease_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_handover_receipts(lease_id=lease_id, limit=limit)

    def get_adjudication_report(self, adjudication_id: str) -> dict[str, Any] | None:
        return self.store.get_adjudication_report(adjudication_id)

    def list_adjudication_reports(self, lease_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_adjudication_reports(lease_id=lease_id, limit=limit)

    @staticmethod
    def _coerce_swap_request(request: AtomicReplaceRequest | dict[str, Any]) -> AtomicReplaceRequest:
        if isinstance(request, AtomicReplaceRequest):
            return request
        return AtomicReplaceRequest.from_dict(request)

    def get_receipt(self, trace_id: str) -> dict[str, Any] | None:
        return self.store.get_counsel_receipt(trace_id)

    def list_receipts(self, tenant_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_counsel_receipts(tenant_id=tenant_id, limit=limit)

    def summarize_ledger(self, tenant_id: str | None = None, limit: int = 200) -> LedgerSummary:
        receipts = self.store.list_counsel_receipts(tenant_id=tenant_id, limit=limit)
        return summarize_receipts(receipts)

    def verify_receipt_integrity(self, trace_id: str) -> bool:
        rec = self.store.get_counsel_receipt(trace_id)
        return verify_receipt_hash(rec) if rec is not None else False
