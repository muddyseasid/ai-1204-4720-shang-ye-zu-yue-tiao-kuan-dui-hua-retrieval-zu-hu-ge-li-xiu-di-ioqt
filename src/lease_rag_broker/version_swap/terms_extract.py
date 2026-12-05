"""Fullwidth-aware extraction of handover economic terms from lease edition text.

The extractors operate on the ORIGINAL raw string so matched ``raw`` quotes remain
exact substrings (TRAP-45 style). Numeric normalization (NFKC + thousands
separators) is applied only when parsing values.
"""

from __future__ import annotations

import unicodedata
import re
from dataclasses import dataclass
from typing import Any

from lease_rag_broker.section_slicer.clause_parser import extract_currency_mentions

# Fullwidth digit range and compatible punctuation inside numeric tokens.
_NUM_TOKEN = r"[0-9０-９]+(?:[,，][0-9０-９]{3})*(?:[.．][0-9０-９]+)?|[0-9０-９]+(?:[.．][0-9０-９]+)?"
_PERCENT = r"[%％]"
_CURRENCY_SYMBOL = r"[￥¥$＄]|RMB|USD|HKD"


def normalize_number(token: str) -> float:
    """Parse a fullwidth / localized numeric token such as ``１３４，９２５．００``."""
    cleaned = unicodedata.normalize("NFKC", token)
    cleaned = cleaned.replace(",", "").replace("，", "").replace("．", ".")
    return float(cleaned.strip())


def normalize_text(raw: str) -> str:
    return unicodedata.normalize("NFKC", raw).replace("，", ",").replace("．", ".")


def _split_sentences(raw: str) -> list[tuple[str, int, int]]:
    """Return (sentence_text, start, end) spans over raw text."""
    spans: list[tuple[str, int, int]] = []
    for match in re.finditer(r"[^。！？；\n]+[。！？；]?", raw):
        seg = match.group(0)
        if seg.strip():
            spans.append((seg, match.start(), match.end()))
    if not spans and raw.strip():
        spans.append((raw, 0, len(raw)))
    return spans


def _currency_code(symbol: str) -> str:
    norm = unicodedata.normalize("NFKC", symbol)
    if norm in ("￥", "¥"):
        return "CNY"
    if norm == "＄" or norm == "$":
        return "USD"
    return norm.upper()


@dataclass(frozen=True)
class RentTerm:
    amount: float
    currency: str
    raw: str
    context: str

    def to_value(self) -> dict[str, Any]:
        return {"kind": "monthly_rent", "amount": self.amount, "currency": self.currency, "raw": self.raw}

    def display(self) -> str:
        return f"{self.currency} {self.amount:,.2f}/月（原文：{self.raw}）"


@dataclass(frozen=True)
class PenaltyTerm:
    kind: str  # "rate_of_remaining_rent" | "fixed_amount"
    rate: float | None
    amount: float | None
    currency: str | None
    basis: str
    raw: str

    def to_value(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "rate": self.rate,
            "amount": self.amount,
            "currency": self.currency,
            "basis": self.basis,
            "raw": self.raw,
        }

    def display(self) -> str:
        if self.kind == "rate_of_remaining_rent" and self.rate is not None:
            return f"剩余租期月租金的 {self.rate * 100:g}%（原文：{self.raw}）"
        if self.amount is not None:
            return f"{self.currency or ''} {self.amount:,.2f} 违约金（原文：{self.raw}）".strip()
        return self.raw


@dataclass(frozen=True)
class DaysTerm:
    days: float
    raw: str

    def to_value(self) -> dict[str, Any]:
        return {"kind": "notice_period_days", "days": self.days, "raw": self.raw}

    def display(self) -> str:
        day_text = f"{self.days:g}"
        return f"提前解约通知期 {day_text} 日（原文：{self.raw}）"


@dataclass(frozen=True)
class DepositTerm:
    months: float
    raw: str

    def to_value(self) -> dict[str, Any]:
        return {"kind": "deposit_months", "months": self.months, "raw": self.raw}

    def display(self) -> str:
        return f"租赁保证金相当于 {self.months:g} 个月租金（原文：{self.raw}）"


def extract_monthly_rent(raw_text: str) -> RentTerm | None:
    """Pick the operative monthly rent amount from rent-focused context.

    Currency mentions near 月租金/基准租金 score highest; property-fee and
    deposit amounts are penalized so clauses with several amounts resolve correctly.
    """
    mentions = extract_currency_mentions(raw_text)
    best: RentTerm | None = None
    best_score = -10_000
    rent_keywords = ("基准月租金", "月基准租金", "月租金", "基准租金", "保底月租金", "固定保底月租金", "每月租金")
    exclude_keywords = ("物业管理费", "维保费", "空调加时费", "加时费", "水电", "能耗费", "排风机")
    for m in mentions:
        before = raw_text[max(0, m.char_start - 80): m.char_start]
        after = raw_text[m.char_end: m.char_end + 40]
        score = 0
        for kw in rent_keywords:
            idx = before.rfind(kw)
            if idx >= 0:
                # Closer keyword wins; strong base for the canonical rent phrase.
                score = max(score, 20 - min(19, len(before) - (idx + len(kw))))
        if any(kw in before[-30:] or kw in after[:20] for kw in exclude_keywords):
            score -= 25
        if "保证金" in after or "押金" in after or "保证金" in before[-20:]:
            score -= 15
        if "抽成" in before or "销售额" in before:
            score -= 5  # percentage/turnover rent context, not the fixed monthly figure
        if score > best_score:
            best_score = score
            best = RentTerm(
                amount=m.normalized_amount,
                currency=_currency_code(m.symbol),
                raw=m.raw_token,
                context=raw_text[max(0, m.char_start - 24): m.char_end + 24],
            )
    if best is None or best_score <= 0:
        return None
    return best


_RATE_RE = re.compile(r"剩余租期月租金的?\s*(?P<num>" + _NUM_TOKEN + r")\s*" + _PERCENT)
_RATE_GENERIC_RE = re.compile(r"违约金(?:比例)?(?:调整为|调整至|为|相当于|按)?[^。；\n]{0,40}?(?P<num>" + _NUM_TOKEN + r")\s*" + _PERCENT)
_CHANGE_DAYS_RE = re.compile(
    r"(?:通知期[^。；\n]{0,30}?)?(?:缩短为|缩短至|调整为|调整至|恢复为|恢复至|延长为|延长至|变更为|改为|为)\s*"
    r"(?P<num>" + _NUM_TOKEN + r")\s*日"
)
_ANY_DAYS_RE = re.compile(r"(?P<num>" + _NUM_TOKEN + r")\s*日")
_DEPOSIT_DEDUCT_RE = re.compile(r"(?:扣除|扣减|没收|相当于|相当于?|计收|缴纳|为)\s*(?P<num>" + _NUM_TOKEN + r")\s*个月(?:租赁)?保证金")
_DEPOSIT_AFTER_RE = re.compile(r"保证金(?:相当于|为|等于|按)?\s*(?P<num>" + _NUM_TOKEN + r")\s*个月")


def extract_penalty(raw_text: str) -> PenaltyTerm | None:
    """Extract liquidated-damages terms: percentage of remaining rent or a fixed amount."""
    penalty_sentences = [
        (seg, start)
        for seg, start, _end in _split_sentences(raw_text)
        if "违约金" in seg
    ]
    # 1) Structured rate-of-remaining-term-rent pattern (the dominant lease convention).
    for seg, _start in penalty_sentences:
        match = _RATE_RE.search(seg)
        if match:
            rate = normalize_number(match.group("num")) / 100.0
            return PenaltyTerm(
                kind="rate_of_remaining_rent",
                rate=rate,
                amount=None,
                currency=None,
                basis="remaining_term_monthly_rent",
                raw=match.group(0).strip(),
            )
    # 2) Generic percentage attached to 违约金 within the same sentence.
    for seg, _start in penalty_sentences:
        match = _RATE_GENERIC_RE.search(seg)
        if match:
            rate = normalize_number(match.group("num")) / 100.0
            return PenaltyTerm(
                kind="rate_of_remaining_rent",
                rate=rate,
                amount=None,
                currency=None,
                basis="generic_penalty_rate",
                raw=match.group(0).strip(),
            )
    # 3) Fixed currency amount in a penalty sentence.
    for seg, _start in penalty_sentences:
        mentions = extract_currency_mentions(seg)
        if mentions:
            m = mentions[0]
            return PenaltyTerm(
                kind="fixed_amount",
                rate=None,
                amount=m.normalized_amount,
                currency=_currency_code(m.symbol),
                basis="fixed_penalty_amount",
                raw=m.raw_token,
            )
    return None


def extract_notice_period_days(raw_text: str) -> DaysTerm | None:
    """Extract the operative break-notice period in days from 通知期 sentences."""
    notice_sentences = [seg for seg, _s, _e in _split_sentences(raw_text) if "通知期" in seg]
    for seg in notice_sentences:
        changes = list(_CHANGE_DAYS_RE.finditer(seg))
        if changes:
            # The last change target is the new operative value (e.g. 由180日缩短为90日 -> 90).
            match = changes[-1]
            return DaysTerm(days=normalize_number(match.group("num")), raw=match.group(0).strip())
    for seg in notice_sentences:
        days = list(_ANY_DAYS_RE.finditer(seg))
        if days:
            match = days[-1]
            return DaysTerm(days=normalize_number(match.group("num")), raw=match.group(0).strip())
    return None


def extract_deposit_months(raw_text: str) -> DepositTerm | None:
    """Extract the security-deposit multiple in months of rent."""
    deposit_sentences = [
        seg for seg, _s, _e in _split_sentences(raw_text)
        if ("保证金" in seg or "押金" in seg) and "个月" in seg
    ]
    for seg in deposit_sentences:
        match = _DEPOSIT_DEDUCT_RE.search(seg) or _DEPOSIT_AFTER_RE.search(seg)
        if match:
            return DepositTerm(months=normalize_number(match.group("num")), raw=match.group(0).strip())
    return None


def extract_text_effective_date(raw_text: str) -> str | None:
    """Extract the first Chinese-style effective date ``自２０２６年４月１日起`` as ISO date."""
    match = re.search(
        r"自\s*(?P<y>[0-9０-９]{4})\s*年\s*(?P<m>[0-9０-９]{1,2})\s*月\s*(?P<d>[0-9０-９]{1,2})\s*日",
        raw_text,
    )
    if not match:
        return None
    year = int(unicodedata.normalize("NFKC", match.group("y")))
    month = int(unicodedata.normalize("NFKC", match.group("m")))
    day = int(unicodedata.normalize("NFKC", match.group("d")))
    return f"{year:04d}-{month:02d}-{day:02d}T00:00:00Z"


def values_equivalent(old_value: Any, new_value: Any) -> bool:
    """Structural equality for extracted term values (numeric tolerance for floats)."""
    if old_value == new_value:
        return True
    if isinstance(old_value, dict) and isinstance(new_value, dict):
        if set(old_value.keys()) != set(new_value.keys()):
            # Compare the semantic payload ignoring presentation-only keys.
            old_core = {k: v for k, v in old_value.items() if k != "raw"}
            new_core = {k: v for k, v in new_value.items() if k != "raw"}
            return old_core == new_core
        for key in old_value:
            ov, nv = old_value.get(key), new_value.get(key)
            if isinstance(ov, float) and isinstance(nv, (int, float)):
                if abs(ov - float(nv)) > 1e-6:
                    return False
            elif ov != nv:
                return False
        return True
    if isinstance(old_value, float) and isinstance(new_value, (int, float)):
        return abs(old_value - float(new_value)) < 1e-6
    return False
