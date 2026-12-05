"""Build the side-by-side version handover receipt with implicit carry-over."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

from lease_rag_broker.core import compute_sha256_digest, utc_now_iso
from lease_rag_broker.version_swap.contracts import HandoverReceipt, TermComparison
from lease_rag_broker.version_swap.terms_extract import (
    DepositTerm,
    DaysTerm,
    PenaltyTerm,
    RentTerm,
    extract_deposit_months,
    extract_notice_period_days,
    extract_penalty,
    extract_text_effective_date,
    extract_monthly_rent,
    values_equivalent,
)

RENT_KEY = "monthly_rent"
PENALTY_KEY = "penalty"
EFFECTIVE_DATE_KEY = "effective_date"
NOTICE_KEY = "notice_period_days"
DEPOSIT_KEY = "deposit_months"


def _comparison(
    key: str,
    label: str,
    old_value: Any,
    new_value: Any,
    old_display: str,
    new_display: str,
    *,
    old_quote: str = "",
    new_quote: str = "",
    restated: bool,
    old_source: str = "edition_record",
    new_source: str = "text_extraction",
) -> TermComparison:
    changed = not values_equivalent(old_value, new_value)
    carried = not restated
    if carried:
        # An un-restated new term inherits the old value verbatim.
        new_value = old_value
        new_display = f"{old_display}（新版未重述，沿用旧值）"
        new_quote = old_quote
        new_source = "inherited_from_old"
        changed = False
    return TermComparison(
        key=key,
        label=label,
        old_value=old_value,
        new_value=new_value,
        old_display=old_display,
        new_display=new_display,
        old_quote=old_quote,
        new_quote=new_quote,
        restated=restated,
        carried_over=carried,
        changed=changed,
        old_source=old_source,
        new_source=new_source,
    )


def _effective_comparison(old_ed: dict[str, Any], new_ed: dict[str, Any]) -> TermComparison:
    old_val = {
        "start": str(old_ed.get("effective_start", "")),
        "end": str(old_ed.get("effective_end", "")),
    }
    new_val = {
        "start": str(new_ed.get("effective_start", "")),
        "end": str(new_ed.get("effective_end", "")),
    }
    old_display = f"生效窗 {old_val['start']} → {old_val['end']}"
    new_display = f"生效窗 {new_val['start']} → {new_val['end']}"
    return _comparison(
        EFFECTIVE_DATE_KEY,
        "生效日",
        old_val,
        new_val,
        old_display,
        new_display,
        old_quote=str(old_ed.get("effective_start", "")),
        new_quote=str(new_ed.get("effective_start", "")),
        restated=True,
        old_source="edition_field",
        new_source="edition_field",
    )


def _structured_override(overrides: dict[str, Any], key: str) -> Any:
    if not overrides:
        return None
    if key in overrides:
        return overrides[key]
    terms = overrides.get("terms")
    if isinstance(terms, dict) and key in terms:
        return terms[key]
    return None


def build_handover_receipt(
    *,
    old_edition: dict[str, Any],
    new_edition: dict[str, Any],
    switch_at: str,
    reason: str,
    tombstone_id: int | None = None,
    swap_id: str | None = None,
    created_at: str | None = None,
    handover_overrides: dict[str, Any] | None = None,
) -> HandoverReceipt:
    """Extract terms from both editions and produce the certified handover document.

    A term that the new edition does not restate (no extraction hit and no explicit
    override) is carried over from the old edition and flagged ``carried_over``.
    """
    overrides = handover_overrides or {}
    old_text = str(old_edition.get("raw_text", ""))
    new_text = str(new_edition.get("raw_text", ""))
    now = created_at or utc_now_iso()
    swap_id = swap_id or f"SWP-{uuid.uuid4().hex[:12].upper()}"

    old_rent: RentTerm | None = extract_monthly_rent(old_text)
    new_rent: RentTerm | None = extract_monthly_rent(new_text)
    old_penalty: PenaltyTerm | None = extract_penalty(old_text)
    new_penalty: PenaltyTerm | None = extract_penalty(new_text)
    old_notice: DaysTerm | None = extract_notice_period_days(old_text)
    new_notice: DaysTerm | None = extract_notice_period_days(new_text)
    old_deposit: DepositTerm | None = extract_deposit_months(old_text)
    new_deposit: DepositTerm | None = extract_deposit_months(new_text)

    # --- Rent -------------------------------------------------------------
    rent_override = _structured_override(overrides, RENT_KEY)
    if rent_override is not None:
        old_rent_value = old_rent.to_value() if old_rent else (rent_override if rent_override is not None else None)
        new_rent_value = rent_override
        rent_restated = True
        rent_old_display = old_rent.display() if old_rent else str(old_rent_value)
        rent_new_display = _display_value(rent_override)
        rent_old_quote = old_rent.raw if old_rent else ""
        rent_new_quote = str(rent_override.get("raw", "")) if isinstance(rent_override, dict) else ""
    else:
        old_rent_value = old_rent.to_value() if old_rent else None
        rent_restated = new_rent is not None
        new_rent_value = new_rent.to_value() if new_rent else old_rent_value
        rent_old_display = old_rent.display() if old_rent else "（旧版未抽取到租金条款）"
        rent_new_display = new_rent.display() if new_rent else rent_old_display
        rent_old_quote = old_rent.raw if old_rent else ""
        rent_new_quote = new_rent.raw if new_rent else ""
    rent_cmp = _comparison(
        RENT_KEY, "月租金", old_rent_value, new_rent_value,
        rent_old_display, rent_new_display,
        old_quote=rent_old_quote, new_quote=rent_new_quote,
        restated=rent_restated,
        new_source="explicit_override" if rent_override is not None else "text_extraction",
    )

    # --- Penalty ----------------------------------------------------------
    penalty_override = _structured_override(overrides, PENALTY_KEY)
    if penalty_override is not None:
        old_penalty_value = old_penalty.to_value() if old_penalty else None
        penalty_restated = True
        penalty_old_display = old_penalty.display() if old_penalty else "（旧版未抽取到违约金条款）"
        penalty_new_display = _display_value(penalty_override)
        penalty_old_quote = old_penalty.raw if old_penalty else ""
        penalty_new_quote = str(penalty_override.get("raw", "")) if isinstance(penalty_override, dict) else ""
    else:
        old_penalty_value = old_penalty.to_value() if old_penalty else None
        penalty_restated = new_penalty is not None
        new_penalty_value = new_penalty.to_value() if new_penalty else old_penalty_value
        penalty_old_display = old_penalty.display() if old_penalty else "（旧版未抽取到违约金条款）"
        penalty_new_display = new_penalty.display() if new_penalty else penalty_old_display
        penalty_old_quote = old_penalty.raw if old_penalty else ""
        penalty_new_quote = new_penalty.raw if new_penalty else ""
    penalty_cmp = _comparison(
        PENALTY_KEY, "提前解约违约金", old_penalty_value, new_penalty_value,
        penalty_old_display, penalty_new_display,
        old_quote=penalty_old_quote, new_quote=penalty_new_quote,
        restated=penalty_restated,
        new_source="explicit_override" if penalty_override is not None else "text_extraction",
    )

    # --- Effective date (authoritative edition fields, always restated) ---
    effective_cmp = _effective_comparison(old_edition, new_edition)

    comparisons: list[TermComparison] = [rent_cmp, penalty_cmp, effective_cmp]

    # --- Notice period (supplementary) ------------------------------------
    notice_cmp: TermComparison | None = None
    notice_override = _structured_override(overrides, NOTICE_KEY)
    if old_notice or new_notice or notice_override is not None:
        if notice_override is not None:
            old_notice_value = old_notice.to_value() if old_notice else None
            notice_cmp = _comparison(
                NOTICE_KEY, "通知期", old_notice_value, notice_override,
                old_notice.display() if old_notice else str(old_notice_value),
                _display_value(notice_override),
                old_quote=old_notice.raw if old_notice else "",
                new_quote=str(notice_override.get("raw", "")) if isinstance(notice_override, dict) else "",
                restated=True, new_source="explicit_override",
            )
        else:
            notice_restated = new_notice is not None
            notice_cmp = _comparison(
                NOTICE_KEY, "提前解约通知期",
                old_notice.to_value() if old_notice else None,
                new_notice.to_value() if new_notice else (old_notice.to_value() if old_notice else None),
                old_notice.display() if old_notice else "（旧版未抽取到通知期）",
                new_notice.display() if new_notice else (old_notice.display() if old_notice else ""),
                old_quote=old_notice.raw if old_notice else "",
                new_quote=new_notice.raw if new_notice else "",
                restated=notice_restated,
            )
        comparisons.append(notice_cmp)

    # --- Deposit multiple (supplementary) ---------------------------------
    deposit_cmp: TermComparison | None = None
    deposit_override = _structured_override(overrides, DEPOSIT_KEY)
    if old_deposit or new_deposit or deposit_override is not None:
        if deposit_override is not None:
            old_deposit_value = old_deposit.to_value() if old_deposit else None
            deposit_cmp = _comparison(
                DEPOSIT_KEY, "租赁保证金", old_deposit_value, deposit_override,
                old_deposit.display() if old_deposit else str(old_deposit_value),
                _display_value(deposit_override),
                old_quote=old_deposit.raw if old_deposit else "",
                new_quote=str(deposit_override.get("raw", "")) if isinstance(deposit_override, dict) else "",
                restated=True, new_source="explicit_override",
            )
        else:
            deposit_restated = new_deposit is not None
            deposit_cmp = _comparison(
                DEPOSIT_KEY, "租赁保证金",
                old_deposit.to_value() if old_deposit else None,
                new_deposit.to_value() if new_deposit else (old_deposit.to_value() if old_deposit else None),
                old_deposit.display() if old_deposit else "（旧版未抽取到保证金条款）",
                new_deposit.display() if new_deposit else (old_deposit.display() if old_deposit else ""),
                old_quote=old_deposit.raw if old_deposit else "",
                new_quote=new_deposit.raw if new_deposit else "",
                restated=deposit_restated,
            )
        comparisons.append(deposit_cmp)

    changed_keys = tuple(c.key for c in comparisons if c.changed)
    carried_keys = tuple(c.key for c in comparisons if c.carried_over)
    restated_keys = tuple(c.key for c in comparisons if c.restated)

    summary = _render_summary(
        swap_id=swap_id,
        lease_id=str(old_edition.get("lease_id", new_edition.get("lease_id", ""))),
        old_id=str(old_edition["edition_id"]),
        new_id=str(new_edition["edition_id"]),
        old_version=int(old_edition.get("version", 1)),
        new_version=int(new_edition.get("version", 1)),
        switch_at=switch_at,
        comparisons=comparisons,
        reason=reason,
    )

    draft = {
        "swap_id": swap_id,
        "created_at": now,
        "lease_id": str(old_edition.get("lease_id", new_edition.get("lease_id", ""))),
        "tenant_id": str(old_edition.get("tenant_id", new_edition.get("tenant_id", ""))),
        "old_edition_id": str(old_edition["edition_id"]),
        "new_edition_id": str(new_edition["edition_id"]),
        "old_version": int(old_edition.get("version", 1)),
        "new_version": int(new_edition.get("version", 1)),
        "switch_at": switch_at,
        "reason": reason,
        "rent": rent_cmp.to_dict(),
        "penalty": penalty_cmp.to_dict(),
        "effective_date": effective_cmp.to_dict(),
        "notice_period": notice_cmp.to_dict() if notice_cmp else None,
        "deposit_months": deposit_cmp.to_dict() if deposit_cmp else None,
        "fields": [c.to_dict() for c in comparisons],
        "changed_keys": list(changed_keys),
        "carried_keys": list(carried_keys),
        "restated_keys": list(restated_keys),
        "summary": summary,
        "tombstone_id": tombstone_id,
    }
    # Construct with a placeholder hash, then sign the EXACT persisted dictionary shape
    # (including the flat *_old/*_new aliases added by HandoverReceipt.to_dict).
    receipt = HandoverReceipt(
        swap_id=swap_id,
        receipt_hash="",
        created_at=now,
        lease_id=draft["lease_id"],
        tenant_id=draft["tenant_id"],
        old_edition_id=draft["old_edition_id"],
        new_edition_id=draft["new_edition_id"],
        old_version=draft["old_version"],
        new_version=draft["new_version"],
        switch_at=switch_at,
        reason=reason,
        rent=rent_cmp,
        penalty=penalty_cmp,
        effective_date=effective_cmp,
        notice_period=notice_cmp,
        deposit_months=deposit_cmp,
        fields=tuple(comparisons),
        changed_keys=changed_keys,
        carried_keys=carried_keys,
        restated_keys=restated_keys,
        summary=summary,
        tombstone_id=tombstone_id,
    )
    signed_body = {k: v for k, v in receipt.to_dict().items() if k != "receipt_hash"}
    receipt_hash = compute_sha256_digest(signed_body)[:32]
    return replace(receipt, receipt_hash=receipt_hash)


def _display_value(value: Any) -> str:
    if isinstance(value, dict):
        if value.get("kind") == "monthly_rent":
            return f"{value.get('currency', '')} {float(value.get('amount', 0)):,.2f}/月"
        if value.get("kind") == "rate_of_remaining_rent":
            rate = value.get("rate")
            return f"剩余租期月租金的 {float(rate) * 100:g}%" if rate is not None else str(value)
        if value.get("kind") == "notice_period_days":
            return f"通知期 {value.get('days'):g} 日"
        if value.get("kind") == "deposit_months":
            return f"保证金 {value.get('months'):g} 个月"
        return str(value)
    return str(value)


def _render_summary(
    *,
    swap_id: str,
    lease_id: str,
    old_id: str,
    new_id: str,
    old_version: int,
    new_version: int,
    switch_at: str,
    comparisons: list[TermComparison],
    reason: str,
) -> str:
    lines = [
        f"换版交接回执 {swap_id}：租约 {lease_id} 自 {switch_at} 起由旧版 {old_id}（v{old_version}）"
        f"原子切换至新版 {new_id}（v{new_version}）；变更原因：{reason}。",
    ]
    for cmp in comparisons:
        if cmp.key == EFFECTIVE_DATE_KEY:
            lines.append(f"· 生效日：{cmp.old_display} → {cmp.new_display}。")
        elif cmp.carried_over:
            lines.append(f"· {cmp.label}：{cmp.old_display}；新版未重述，沿用旧值。")
        elif cmp.changed:
            lines.append(f"· {cmp.label}：旧值【{cmp.old_display}】 → 新值【{cmp.new_display}】（已重述并改判）。")
        else:
            lines.append(f"· {cmp.label}：新旧一致【{cmp.new_display}】。")
    return "\n".join(lines)
