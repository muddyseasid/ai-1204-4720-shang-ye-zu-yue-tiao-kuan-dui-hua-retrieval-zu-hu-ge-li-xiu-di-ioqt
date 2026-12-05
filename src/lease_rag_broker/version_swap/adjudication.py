"""Differential ledger adjudication after an atomic version swap.

Trade-off encoded here (see docs/DEPTH.md TRAP-58):

* Full replay of every historical receipt would re-execute queries against the
  *current* edition state and silently rewrite historically certified conclusions
  (the old edition is globally superseded even for past ``as_of`` timestamps).
* Re-evaluating only a hand-picked subset of citations risks missing an
  invalidated citation elsewhere in the receipt.

Resolution: original ``counsel_receipts`` rows are never mutated (their SHA-256
chain stays verifiable). We scan the whole ledger, compute the impact set from
**all** citation edition ids plus ``active_edition_ids`` against the retired
edition set, and write an append-only adjudication report. Every impacted receipt
is then re-executed through the full M1..M6 pipeline (targeted scope, complete
re-evaluation) by the orchestrating service; each ledger item records either
``changed`` (改判, with the superseding trace) or ``maintained`` (保持, with reason).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any, Callable

from lease_rag_broker.core import compute_sha256_digest, utc_now_iso
from lease_rag_broker.version_swap.contracts import (
    DISPOSITION_CHANGED,
    DISPOSITION_MAINTAINED,
    VERDICT_CHANGED,
    VERDICT_MAINTAINED,
    AdjudicationItem,
    LedgerAdjudicationReport,
)
from lease_rag_broker.version_swap.terms_extract import (
    extract_deposit_months,
    extract_notice_period_days,
    extract_penalty,
    extract_monthly_rent,
    values_equivalent,
)

ADJUDICATION_POLICY_NOTE = (
    "原始核证单只追加不改写（SHA-256 可验）；全量扫描台账并按全部引文版本判定影响面，"
    "仅对受影响回执经完整检索流水线重估，逐条在台账登记改判(changed)与保持(maintained)。"
)


def receipt_cited_edition_ids(receipt: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for cit in receipt.get("citations") or []:
        ed = cit.get("edition_id")
        if ed:
            ids.add(str(ed))
    return ids


def receipt_all_edition_refs(receipt: dict[str, Any]) -> set[str]:
    ids = receipt_cited_edition_ids(receipt)
    for key in ("active_edition_ids", "excluded_edition_ids"):
        for ed in receipt.get(key) or []:
            if ed:
                ids.add(str(ed))
    return ids


def _excerpt(receipt: dict[str, Any], index: int = 0) -> str:
    citations = receipt.get("citations") or []
    if citations and index < len(citations):
        return str(citations[index].get("exact_quote") or "")[:240]
    return str(receipt.get("answer_text") or "")[:240]


def classify_receipt(
    receipt: dict[str, Any],
    invalidated_edition_ids: set[str],
    switch_at: str,
) -> AdjudicationItem:
    """Classify one historical receipt against the editions retired by a swap."""
    trace_id = str(receipt.get("trace_id", ""))
    cited = receipt_cited_edition_ids(receipt)
    refs = receipt_all_edition_refs(receipt)
    invalidated_cited = tuple(sorted(cited & invalidated_edition_ids))
    invalidated_refs = tuple(sorted(refs & invalidated_edition_ids - set(invalidated_cited)))
    top_cit = (receipt.get("citations") or [{}])[0] if receipt.get("citations") else {}
    as_of = str(receipt.get("as_of", ""))

    if invalidated_cited:
        reason = (
            f"回执 {len(invalidated_cited)} 条核证引文引用了本次被替换失效的版本 "
            f"{','.join(invalidated_cited)}（已扫描全部引文而非仅首条）；切换生效日 {switch_at}，"
            "需对该回执经完整流水线重估并登记改判。"
        )
        disposition = DISPOSITION_CHANGED
        verdict = VERDICT_CHANGED
    elif invalidated_refs:
        reason = (
            f"回执结论引文均来自有效版本，但版本清单提及本次失效版本 {','.join(invalidated_refs)}；"
            "主结论依据未失效，登记保持并附注失效引文风险。"
        )
        disposition = DISPOSITION_MAINTAINED
        verdict = VERDICT_MAINTAINED
    else:
        reason = "回执全部引文与版本清单均未涉及本次换版失效版本，原结论保持。"
        disposition = DISPOSITION_MAINTAINED
        verdict = VERDICT_MAINTAINED

    return AdjudicationItem(
        trace_id=trace_id,
        session_id=str(receipt.get("session_id", "")),
        tenant_id=str(receipt.get("tenant_id", "")),
        as_of=as_of,
        disposition=disposition,
        verdict=verdict,
        reason=reason,
        original_top_edition_id=str(top_cit.get("edition_id", "") or ""),
        original_top_clause_no=str(top_cit.get("clause_no", "") or ""),
        original_answer_excerpt=_excerpt(receipt),
        invalidated_citation_ids=invalidated_cited,
        invalidated_reference_ids=invalidated_refs,
        switch_at=switch_at,
    )


def conclusion_values_from_quote(quote: str) -> dict[str, Any]:
    """Extract comparable economic terms from a citation sentence."""
    values: dict[str, Any] = {}
    rent = extract_monthly_rent(quote)
    if rent is not None:
        values["monthly_rent"] = rent.to_value()
    penalty = extract_penalty(quote)
    if penalty is not None:
        values["penalty"] = penalty.to_value()
    notice = extract_notice_period_days(quote)
    if notice is not None:
        values["notice"] = notice.to_value()
    deposit = extract_deposit_months(quote)
    if deposit is not None:
        values["deposit"] = deposit.to_value()
    return values


def conclusions_carried(old_item: AdjudicationItem, new_receipt: dict[str, Any]) -> bool:
    """True when re-evaluation yields the same extracted economic conclusion."""
    new_citations = new_receipt.get("citations") or []
    new_quote = str(new_citations[0].get("exact_quote", "")) if new_citations else str(new_receipt.get("answer_text", ""))
    old_values = conclusion_values_from_quote(old_item.original_answer_excerpt)
    new_values = conclusion_values_from_quote(new_quote)
    if not old_values or not new_values:
        return False
    common = set(old_values) & set(new_values)
    if not common:
        return False
    return all(values_equivalent(old_values[k], new_values[k]) for k in common)


def enrich_changed_item(
    item: AdjudicationItem,
    revised_receipt: dict[str, Any],
) -> AdjudicationItem:
    """Attach the full-pipeline re-evaluation result to a changed ledger item."""
    citations = revised_receipt.get("citations") or []
    top = citations[0] if citations else {}
    return replace(
        item,
        superseding_trace_id=str(revised_receipt.get("trace_id", "")),
        revised_top_edition_id=str(top.get("edition_id", "") or ""),
        revised_top_clause_no=str(top.get("clause_no", "") or ""),
        revised_answer_excerpt=str(top.get("exact_quote") or revised_receipt.get("answer_text", ""))[:240],
        conclusion_carried=conclusions_carried(item, revised_receipt),
    )


def build_adjudication_report(
    *,
    swap_id: str,
    lease_id: str,
    tenant_id: str,
    items: list[AdjudicationItem] | tuple[AdjudicationItem, ...],
    created_at: str | None = None,
) -> LedgerAdjudicationReport:
    item_tuple = tuple(items)
    changed = sum(1 for i in item_tuple if i.disposition == DISPOSITION_CHANGED)
    maintained = len(item_tuple) - changed
    affected = sum(1 for i in item_tuple if i.invalidated_citation_ids)
    now = created_at or utc_now_iso()
    adjudication_id = f"REA-{uuid.uuid4().hex[:12].upper()}"
    draft = {
        "adjudication_id": adjudication_id,
        "created_at": now,
        "swap_id": swap_id,
        "lease_id": lease_id,
        "tenant_id": tenant_id,
        "policy_note": ADJUDICATION_POLICY_NOTE,
        "scanned_count": len(item_tuple),
        "affected_count": affected,
        "changed_count": changed,
        "maintained_count": maintained,
        "items": [i.to_dict() for i in item_tuple],
    }
    report_hash = compute_sha256_digest(draft)[:32]
    return LedgerAdjudicationReport(
        adjudication_id=adjudication_id,
        report_hash=report_hash,
        created_at=now,
        swap_id=swap_id,
        lease_id=lease_id,
        tenant_id=tenant_id,
        policy_note=ADJUDICATION_POLICY_NOTE,
        scanned_count=len(item_tuple),
        affected_count=affected,
        changed_count=changed,
        maintained_count=maintained,
        items=item_tuple,
    )


def adjudicate_receipts(
    receipts: list[dict[str, Any]],
    invalidated_edition_ids: set[str],
    *,
    swap_id: str,
    lease_id: str,
    tenant_id: str,
    switch_at: str,
    reevaluate: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> LedgerAdjudicationReport:
    """Scan receipts, classify each, and optionally re-run affected queries.

    ``reevaluate`` receives the original stored receipt dict and must return a new
    receipt dict from the full broker pipeline (or ``None`` to skip re-evaluation).
    """
    items: list[AdjudicationItem] = []
    for receipt in receipts:
        item = classify_receipt(receipt, invalidated_edition_ids, switch_at)
        if item.disposition == DISPOSITION_CHANGED and reevaluate is not None:
            revised = reevaluate(receipt)
            if isinstance(revised, dict):
                item = enrich_changed_item(item, revised)
        items.append(item)
    return build_adjudication_report(
        swap_id=swap_id,
        lease_id=lease_id,
        tenant_id=tenant_id,
        items=items,
    )
