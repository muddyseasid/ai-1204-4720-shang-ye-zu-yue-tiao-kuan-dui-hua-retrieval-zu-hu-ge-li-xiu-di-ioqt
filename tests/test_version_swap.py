"""Tests for M8 version_swap: atomic replacement, conflict rejection, handover receipts,
two-step master-lease fallback, and ledger changed/maintained adjudication (TRAP-55..58)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from lease_rag_broker.amendment_expiry import AmendmentExpiryService, ExpiryMutationRequest
from lease_rag_broker.cli import main as cli_main
from lease_rag_broker.core import LeaseStore, OptimisticLockError, compute_sha256_digest, load_policy_config
from lease_rag_broker.counsel_ledger import CounselLedgerService, CounselQueryRequest
from lease_rag_broker.server import dispatch_request
from lease_rag_broker.version_swap import (
    AtomicReplaceRequest,
    EditionConflictError,
    VersionSwapService,
)

SAMPLES_DIR = Path(__file__).resolve().parents[1] / "sample_data"
SWAP_PACK = json.loads((SAMPLES_DIR / "version_swap_pack.json").read_text(encoding="utf-8"))
REV_PACK = json.loads((SAMPLES_DIR / "amendment_revisions_pack.json").read_text(encoding="utf-8"))

TERM_QUESTION = "提前解约书面通知期和违约金比例是多少？"
RENT_QUESTION = "2026年基准月租金是多少？"
AREA_QUESTION = "A-1801及A-1802单元的计租建筑面积是多少？"
AS_OF_POST = "2026-05-01T00:00:00Z"
AS_OF_PRE = "2026-02-01T00:00:00Z"


def calibrated_broker(store: LeaseStore) -> CounselLedgerService:
    broker = CounselLedgerService(store, load_policy_config())
    eval_data = json.loads((SAMPLES_DIR / "legal_queries_eval.json").read_text(encoding="utf-8"))
    broker.calibrate_evidence_temperature(eval_data["calibration_validation_pairs"])
    return broker


class TestAtomicVersionReplacement(unittest.TestCase):
    def setUp(self) -> None:
        self.store = LeaseStore(":memory:")
        self.store.load_baseline_dataset(SAMPLES_DIR / "commercial_leases_baseline.json")
        self.svc = VersionSwapService(self.store)
        self.addCleanup(self.store.close)
        self.request = AtomicReplaceRequest(
            new_edition=SWAP_PACK["replace_request"]["new_edition"],
            old_edition_id="ED-A-AMD-2026",
            expected_old_version=1,
            reason="unit_test_atomic_replace",
            effective_at="2026-04-01T00:00:00Z",
        )

    def test_trap55_atomic_swap_retires_old_inserts_new_in_one_commit(self) -> None:
        result = self.svc.replace_atomically(self.request)
        h = result.handover

        # Identity / lineage
        self.assertEqual(h.old_edition_id, "ED-A-AMD-2026")
        self.assertEqual(h.new_edition_id, "ED-A-AMD-2026-R2")
        self.assertEqual(h.old_version, 1)
        self.assertEqual(h.new_version, 1)
        self.assertEqual(h.switch_at, "2026-04-01T00:00:00Z")

        # Old row is superseded (never deleted), version bumped, window tiled at switch.
        old = self.store.get_edition("ED-A-AMD-2026")
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(int(old["version"]), 2)
        self.assertEqual(old["effective_end"], "2026-04-01T00:00:00Z")
        self.assertIsNotNone(old)

        new = self.store.get_edition("ED-A-AMD-2026-R2")
        self.assertEqual(new["status"], "active")
        self.assertEqual(int(new["version"]), 1)
        self.assertEqual(new["supersedes_id"], "ED-A-AMD-2026")

        tombstones = self.store.list_tombstones("LEASE-A-2024-01")
        self.assertEqual(len(tombstones), 1)
        self.assertEqual(tombstones[0]["edition_id"], "ED-A-AMD-2026")
        self.assertEqual(tombstones[0]["superseded_by"], "ED-A-AMD-2026-R2")
        self.assertEqual(tombstones[0]["new_version"], 2)
        self.assertEqual(result.tombstone["tombstone_id"], tombstones[0]["tombstone_id"])

        # Handover receipt persisted and its hash is self-consistent.
        stored_h = self.store.get_handover_receipt(h.swap_id)
        self.assertIsNotNone(stored_h)
        body = {k: v for k, v in stored_h.items() if k != "receipt_hash"}
        self.assertEqual(stored_h["receipt_hash"], compute_sha256_digest(body)[:32])

        # Same lease has exactly one operative amendment version at the switch instant:
        # ED-A-AMD-2025's window has elapsed (stored status stays active but the
        # half-open evaluator excludes it), the old edition is superseded, R2 is live.
        phase = AmendmentExpiryService(self.store).resolve_version_phase(
            "TENANT-AURORA", "2026-04-01T00:00:00Z"
        )
        self.assertEqual(phase["phase"], "amendment_active")
        self.assertEqual(phase["active_amendment_ids"], ("ED-A-AMD-2026-R2",))
        self.assertFalse(phase["version_gap"])

    def test_trap57_handover_lists_old_new_rent_penalty_effective_dates_and_carries(self) -> None:
        h = self.svc.replace_atomically(self.request).handover

        # Rent is NOT restated in R2 -> inherited verbatim from ED-A-AMD-2026 (134,925).
        self.assertTrue(h.rent.carried_over)
        self.assertFalse(h.rent.restated)
        self.assertFalse(h.rent.changed)
        self.assertEqual(h.rent.old_value["amount"], 134925.0)
        self.assertEqual(h.rent.new_value["amount"], 134925.0)
        self.assertIn("沿用旧值", h.rent.new_display)
        self.assertIn("monthly_rent", h.carried_keys)

        # Penalty restated 15% -> 20% and flagged changed side by side.
        self.assertTrue(h.penalty.restated)
        self.assertTrue(h.penalty.changed)
        self.assertEqual(h.penalty.old_value["rate"], 0.15)
        self.assertEqual(h.penalty.new_value["rate"], 0.20)
        self.assertIn("１５％", h.penalty.old_quote)
        self.assertIn("２０％", h.penalty.new_quote)
        self.assertIn("penalty", h.changed_keys)

        # Notice 90 -> 120 days; deposit 2 -> 1.5 months.
        self.assertTrue(h.notice_period.changed)
        self.assertEqual(h.notice_period.old_value["days"], 90.0)
        self.assertEqual(h.notice_period.new_value["days"], 120.0)
        self.assertTrue(h.deposit_months.changed)
        self.assertEqual(h.deposit_months.old_value["months"], 2.0)
        self.assertEqual(h.deposit_months.new_value["months"], 1.5)

        # Effective dates listed side by side (old original window vs new window).
        self.assertEqual(h.effective_date.old_value["start"], "2026-01-01T00:00:00Z")
        self.assertEqual(h.effective_date.new_value["start"], "2026-04-01T00:00:00Z")
        self.assertTrue(h.effective_date.changed)

        # Human-readable handover summary contains the three mandated dimensions.
        self.assertIn("交接回执", h.summary)
        self.assertIn("租金", h.summary)
        self.assertIn("违约金", h.summary)
        self.assertIn("生效日", h.summary)
        self.assertIn("134,925", h.summary)
        self.assertIn("20%", h.summary)

    def test_sparse_new_edition_carries_every_unrestated_term(self) -> None:
        sparse = {
            "edition_id": "ED-A-AMD-2026-R3-SPARSE",
            "lease_id": "LEASE-A-2024-01",
            "edition_type": "amendment",
            "effective_start": "2026-07-01T00:00:00Z",
            "effective_end": "2027-01-01T00:00:00Z",
            "status": "active",
            "version": 1,
            "supersedes_id": "ED-A-AMD-2026",
            "raw_text": "补充条款 3.3 / Clause 7.3(d) 仅重述违约金\n自２０２６年７月１日起，提前解约违约金调整为剩余租期月租金的２５％。",
        }
        req = AtomicReplaceRequest(
            new_edition=sparse, old_edition_id="ED-A-AMD-2026",
            expected_old_version=1, effective_at="2026-07-01T00:00:00Z",
        )
        h = self.svc.replace_atomically(req).handover
        self.assertEqual(h.penalty.new_value["rate"], 0.25)
        self.assertTrue(h.penalty.changed)
        for key in ("monthly_rent", "notice_period_days", "deposit_months"):
            cmp = next(c for c in h.fields if c.key == key)
            self.assertTrue(cmp.carried_over, f"{key} should be carried over")
            self.assertFalse(cmp.changed)
        self.assertEqual(h.rent.new_value["amount"], 134925.0)
        self.assertEqual(h.notice_period.new_value["days"], 90.0)
        self.assertEqual(h.deposit_months.new_value["months"], 2.0)

    def test_trap55_validation_failure_keeps_old_edition_effective(self) -> None:
        blocker = {
            "edition_id": "ED-A-AMD-2026-BLOCKER",
            "lease_id": "LEASE-A-2024-01",
            "edition_type": "amendment",
            "effective_start": "2026-02-01T00:00:00Z",
            "effective_end": "2026-06-01T00:00:00Z",
            "status": "active",
            "version": 1,
            "supersedes_id": None,
            "raw_text": "补充条款 9.0 第三方在效重叠版本\n自２０２６年２月１日起空调加时费每小时￥３００．００元。",
        }
        self.store.upsert_amendment_edition(blocker)

        bad_candidate = {
            "edition_id": "ED-A-AMD-2026-R2-BAD",
            "lease_id": "LEASE-A-2024-01",
            "edition_type": "amendment",
            "effective_start": "2026-03-01T00:00:00Z",
            "effective_end": "2027-01-01T00:00:00Z",
            "status": "active",
            "version": 1,
            "supersedes_id": "ED-A-AMD-2026",
            "raw_text": "重叠候选新版，校验必须失败。",
        }
        req = AtomicReplaceRequest(
            new_edition=bad_candidate, old_edition_id="ED-A-AMD-2026",
            expected_old_version=1,
        )
        with self.assertRaises(EditionConflictError) as ctx:
            self.svc.replace_atomically(req)
        codes = {c.code for c in ctx.exception.conflicts}
        self.assertIn("OVERLAP_WINDOW", codes)
        overlap = next(c for c in ctx.exception.conflicts if c.code == "OVERLAP_WINDOW")
        self.assertEqual(overlap.existing_edition_id, "ED-A-AMD-2026-BLOCKER")
        self.assertTrue(overlap.overlap_start and overlap.overlap_end)
        self.assertIn("重叠", overlap.message)

        # Nothing was written: old stays active at v1 with its original window.
        old = self.store.get_edition("ED-A-AMD-2026")
        self.assertEqual(old["status"], "active")
        self.assertEqual(int(old["version"]), 1)
        self.assertEqual(old["effective_end"], "2027-01-01T00:00:00Z")
        self.assertEqual(self.store.list_tombstones("LEASE-A-2024-01"), [])
        self.assertEqual(self.store.list_handover_receipts("LEASE-A-2024-01"), [])
        self.assertIsNone(self.store.get_edition("ED-A-AMD-2026-R2-BAD"))

    def test_optimistic_lock_mismatch_rejects_atomic_swap(self) -> None:
        req = AtomicReplaceRequest(
            new_edition=SWAP_PACK["replace_request"]["new_edition"],
            old_edition_id="ED-A-AMD-2026",
            expected_old_version=99,
        )
        with self.assertRaises(OptimisticLockError) as ctx:
            self.svc.replace_atomically(req)
        self.assertEqual(ctx.exception.actual_version, 1)
        old = self.store.get_edition("ED-A-AMD-2026")
        self.assertEqual(old["status"], "active")
        self.assertEqual(int(old["version"]), 1)


class TestStrictIngestConflictRejection(unittest.TestCase):
    def setUp(self) -> None:
        self.store = LeaseStore(":memory:")
        self.store.load_baseline_dataset(SAMPLES_DIR / "commercial_leases_baseline.json")
        self.svc = VersionSwapService(self.store)
        self.addCleanup(self.store.close)

    def test_trap56_overlapping_and_deprecated_ingest_rejected_with_conflict_details(self) -> None:
        # Overlapping candidate (window intersects ED-A-AMD-2026-R2? no R2 yet;
        # it overlaps the baseline 2025/2026 amendments per pack design).
        overlap_candidate = SWAP_PACK["overlap_reject_candidate"]
        # On clean baseline the draft window 2026-05..2026-09 overlaps ED-A-AMD-2026 [2026-01,2027).
        with self.assertRaises(EditionConflictError) as ctx:
            self.svc.ingest_strict(overlap_candidate)
        codes = {c.code for c in ctx.exception.conflicts}
        self.assertIn("OVERLAP_WINDOW", codes)
        self.assertTrue(any(c.existing_edition_id == "ED-A-AMD-2026" for c in ctx.exception.conflicts))
        self.assertIsNone(self.store.get_edition(overlap_candidate["edition_id"]))

        # Already-deprecated edition id (after a real swap) is rejected.
        self.svc.replace_atomically(
            AtomicReplaceRequest(
                new_edition=SWAP_PACK["replace_request"]["new_edition"],
                old_edition_id="ED-A-AMD-2026", expected_old_version=1,
                effective_at="2026-04-01T00:00:00Z",
            )
        )
        with self.assertRaises(EditionConflictError) as ctx2:
            self.svc.ingest_strict(SWAP_PACK["deprecated_reject_candidate"])
        self.assertIn("EDITION_ALREADY_DEPRECATED", {c.code for c in ctx2.exception.conflicts})
        # Old row must still be present (never deleted) after rejected re-ingest.
        self.assertIsNotNone(self.store.get_edition("ED-A-AMD-2026"))

        # Candidate carrying deprecated status is rejected even with a fresh id.
        with self.assertRaises(EditionConflictError) as ctx3:
            self.svc.ingest_strict(SWAP_PACK["candidate_deprecated_payload"])
        self.assertIn("CANDIDATE_DEPRECATED", {c.code for c in ctx3.exception.conflicts})

    def test_clean_future_window_ingest_passes_strict_validation(self) -> None:
        clean = {
            "edition_id": "ED-A-AMD-2027",
            "lease_id": "LEASE-A-2024-01",
            "edition_type": "amendment",
            "effective_start": "2027-01-01T00:00:00Z",
            "effective_end": "2028-01-01T00:00:00Z",
            "status": "active",
            "version": 1,
            "supersedes_id": "ED-A-AMD-2026-R2",
            "raw_text": "2027年度续租条款（与既有窗口整点相邻不重叠）。",
        }
        stored = self.svc.ingest_strict(clean)
        self.assertEqual(stored["edition_id"], "ED-A-AMD-2027")

    def test_legacy_two_step_ingest_still_flags_overlap_without_blocking(self) -> None:
        """The loose two-step path keeps TRAP-25 semantics: overlap is flagged, not rejected."""
        candidate = REV_PACK["overlapping_amendment_candidate"]
        stored = self.store.upsert_amendment_edition(candidate)
        self.assertEqual(stored["edition_id"], "ED-A-AMD-2025-CONFLICT")
        conflicts = self.svc.rescan_overlap_flags("LEASE-A-2024-01")
        self.assertGreaterEqual(len(conflicts), 2)
        self.assertEqual(int(self.store.get_edition(candidate["edition_id"])["conflict_flag"]), 1)
        # Strict path against the same data must reject the same candidate.
        with self.assertRaises(EditionConflictError):
            VersionSwapService(self.store).ingest_strict(candidate)


class TestTwoStepMasterFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.store = LeaseStore(":memory:")
        self.store.load_baseline_dataset(SAMPLES_DIR / "commercial_leases_baseline.json")
        self.broker = calibrated_broker(self.store)
        self.addCleanup(self.store.close)

    def test_gap_between_expire_and_ingest_falls_back_to_master_lease(self) -> None:
        self.broker.expire_amendment(
            ExpiryMutationRequest(
                edition_id="ED-A-AMD-2026",
                expected_version=1,
                reason="two_step_gap",
                superseded_by="ED-A-AMD-2026-R2",
                expired_at="2026-04-01T00:00:00Z",
            )
        )
        # Step 2 (new edition ingestion) deliberately NOT performed -> version gap.
        phase = self.broker.expiry.resolve_version_phase("TENANT-AURORA", AS_OF_POST)
        self.assertEqual(phase["phase"], "master_fallback")
        self.assertTrue(phase["version_gap"])
        self.assertEqual(phase["master_fallback_edition_ids"], ("ED-A-BASE-V1",))

        receipt = self.broker.ask(
            CounselQueryRequest(
                session_id="SES-GAP-TEST", turn_id=1, tenant_id="TENANT-AURORA",
                building_id="TOWER-A", as_of=AS_OF_POST, question=TERM_QUESTION,
            )
        )
        self.assertFalse(receipt.refused, receipt.refusal_code)
        self.assertEqual(receipt.citations[0]["edition_id"], "ED-A-BASE-V1")
        self.assertEqual(receipt.master_fallback_edition_ids, ("ED-A-BASE-V1",))
        hop4 = receipt.hops[3]
        self.assertEqual(hop4.stage, "amendment_expiry")
        self.assertEqual(hop4.status, "master_fallback")
        self.assertTrue(hop4.metrics["version_gap"])
        self.assertIn("１８０日", receipt.answer_text)

        # Once the new edition is ingested (second step), the gap marker clears and
        # queries cite the replacement instead of the master.
        self.store.upsert_amendment_edition(REV_PACK["replacement_edition"])
        phase2 = self.broker.expiry.resolve_version_phase("TENANT-AURORA", AS_OF_POST)
        self.assertEqual(phase2["phase"], "amendment_active")
        self.assertFalse(phase2["version_gap"])
        receipt2 = self.broker.ask(
            CounselQueryRequest(
                session_id="SES-GAP-TEST2", turn_id=1, tenant_id="TENANT-AURORA",
                building_id="TOWER-A", as_of=AS_OF_POST, question=TERM_QUESTION,
            )
        )
        self.assertEqual(receipt2.citations[0]["edition_id"], "ED-A-AMD-2026-R2")
        self.assertEqual(receipt2.master_fallback_edition_ids, ())


class TestLedgerAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.store = LeaseStore(":memory:")
        self.store.load_baseline_dataset(SAMPLES_DIR / "commercial_leases_baseline.json")
        self.broker = calibrated_broker(self.store)
        self.addCleanup(self.store.close)

    def test_historical_receipts_are_adjudicated_changed_and_maintained(self) -> None:
        # Historical conclusion A: post-switch timestamp citing the old 2026 edition.
        hist_term = self.broker.ask(
            CounselQueryRequest(
                session_id=SWAP_PACK["historical_queries"][0]["session_id"],
                turn_id=1, tenant_id="TENANT-AURORA", building_id="TOWER-A",
                as_of=AS_OF_POST, question=TERM_QUESTION,
            )
        )
        self.assertEqual(hist_term.citations[0]["edition_id"], "ED-A-AMD-2026")
        hist_hash = hist_term.receipt_hash

        # Historical conclusion B: master-lease citation unaffected by the swap.
        hist_master = self.broker.ask(
            CounselQueryRequest(
                session_id=SWAP_PACK["historical_queries"][1]["session_id"],
                turn_id=1, tenant_id="TENANT-AURORA", building_id="TOWER-A",
                as_of=AS_OF_POST, question=AREA_QUESTION,
            )
        )
        self.assertEqual(hist_master.citations[0]["edition_id"], "ED-A-BASE-V1")

        result = self.broker.replace_edition(SWAP_PACK["replace_request"], adjudicate=True)
        report = result.adjudication
        self.assertIsNotNone(report)
        self.assertEqual(report.scanned_count, 2)
        self.assertEqual(report.affected_count, 1)
        self.assertEqual(report.changed_count, 1)
        self.assertEqual(report.maintained_count, 1)

        by_trace = {item.trace_id: item for item in report.items}
        changed_item = by_trace[hist_term.trace_id]
        self.assertEqual(changed_item.disposition, "changed")
        self.assertEqual(changed_item.verdict, "CHANGED")
        self.assertEqual(changed_item.original_top_edition_id, "ED-A-AMD-2026")
        self.assertTrue(changed_item.superseding_trace_id)
        self.assertEqual(changed_item.revised_top_edition_id, "ED-A-AMD-2026-R2")
        self.assertIn("改判", changed_item.reason)

        maintained_item = by_trace[hist_master.trace_id]
        self.assertEqual(maintained_item.disposition, "maintained")
        self.assertEqual(maintained_item.verdict, "MAINTAINED")
        self.assertEqual(maintained_item.original_top_edition_id, "ED-A-BASE-V1")
        self.assertEqual(maintained_item.superseding_trace_id, "")

        # The original receipts are never rewritten and remain hash-verifiable.
        self.assertTrue(self.broker.verify_receipt_integrity(hist_term.trace_id))
        stored = self.broker.get_receipt(hist_term.trace_id)
        self.assertEqual(stored["receipt_hash"], hist_hash)
        self.assertEqual(stored["citations"][0]["edition_id"], "ED-A-AMD-2026")
        self.assertTrue(self.broker.verify_receipt_integrity(hist_master.trace_id))

        # The superseding re-evaluation is itself a certified, persisted receipt.
        sup = self.broker.get_receipt(changed_item.superseding_trace_id)
        self.assertIsNotNone(sup)
        self.assertEqual(sup["citations"][0]["edition_id"], "ED-A-AMD-2026-R2")
        self.assertTrue(self.broker.verify_receipt_integrity(changed_item.superseding_trace_id))

        # Report is persisted in the ledger and readable through the broker.
        reports = self.broker.list_adjudication_reports(lease_id="LEASE-A-2024-01")
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["adjudication_id"], report.adjudication_id)
        self.assertEqual(self.broker.get_adjudication_report(report.adjudication_id)["changed_count"], 1)

    def test_adjudication_without_historical_receipts_writes_zero_report(self) -> None:
        result = self.broker.replace_edition(SWAP_PACK["replace_request"])
        self.assertIsNotNone(result.adjudication)
        self.assertEqual(result.adjudication.scanned_count, 0)
        self.assertEqual(result.adjudication.changed_count, 0)
        self.assertEqual(result.adjudication.maintained_count, 0)
        self.assertEqual(len(self.broker.list_adjudication_reports()), 1)


class TestVersionSwapHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="version_swap_test_")
        self.db_path = Path(self.tmp.name) / "swap.sqlite3"
        self.store = LeaseStore(self.db_path)
        self.store.load_baseline_dataset(SAMPLES_DIR / "commercial_leases_baseline.json")
        self.broker = CounselLedgerService(self.store, load_policy_config())
        self.addCleanup(self.store.close)
        self.addCleanup(self.tmp.cleanup)

    def test_http_replace_handover_and_adjudication_routes(self) -> None:
        st, body = dispatch_request(
            self.broker, "POST", "/api/amendments/replace", body=SWAP_PACK["replace_request"]
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["status"], "replaced")
        self.assertEqual(body["handover"]["new_edition_id"], "ED-A-AMD-2026-R2")
        self.assertTrue(body["handover"]["rent"]["carried_over"])
        self.assertEqual(body["handover"]["penalty"]["old_value"]["rate"], 0.15)
        self.assertEqual(body["handover"]["penalty"]["new_value"]["rate"], 0.20)
        self.assertIsNotNone(body["adjudication"])
        swap_id = body["swap_id"]

        st_get, body_get = dispatch_request(self.broker, "GET", f"/api/handover/{swap_id}")
        self.assertEqual(st_get, 200)
        self.assertEqual(body_get["handover"]["swap_id"], swap_id)

        st_list, body_list = dispatch_request(
            self.broker, "GET", "/api/handover", query_params={"lease_id": ["LEASE-A-2024-01"]}
        )
        self.assertEqual(st_list, 200)
        self.assertEqual(len(body_list["handovers"]), 1)

        st_rep, body_rep = dispatch_request(self.broker, "GET", "/api/adjudications")
        self.assertEqual(st_rep, 200)
        self.assertEqual(len(body_rep["reports"]), 1)

        st_routes, body_routes = dispatch_request(self.broker, "GET", "/routes")
        self.assertEqual(st_routes, 200)
        paths = {r["path"] for r in body_routes["routes"]}
        self.assertIn("/api/amendments/replace", paths)
        self.assertIn("/api/leases/ingest-strict", paths)
        self.assertIn("/api/handover/<swap_id>", paths)
        self.assertIn("/api/adjudications/<adjudication_id>", paths)

    def test_http_strict_ingest_conflict_returns_409_with_details(self) -> None:
        st, body = dispatch_request(
            self.broker, "POST", "/api/leases/ingest-strict",
            body={"edition": SWAP_PACK["overlap_reject_candidate"]},
        )
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "EDITION_INGEST_CONFLICT")
        self.assertTrue(any(c["code"] == "OVERLAP_WINDOW" for c in body["conflicts"]))

        # Atomic replace with a conflicting third-party candidate also yields 409 and
        # leaves the designated old edition active.
        blocker_store = self.store
        blocker_store.upsert_amendment_edition({
            "edition_id": "ED-A-AMD-2026-BLOCKER-HTTP",
            "lease_id": "LEASE-A-2024-01", "edition_type": "amendment",
            "effective_start": "2026-02-01T00:00:00Z", "effective_end": "2026-06-01T00:00:00Z",
            "status": "active", "version": 1, "raw_text": "第三方重叠版本。",
        })
        bad_request = {
            "old_edition_id": "ED-A-AMD-2026", "expected_old_version": 1,
            "new_edition": {
                "edition_id": "ED-A-AMD-2026-R2-BAD-HTTP",
                "lease_id": "LEASE-A-2024-01", "edition_type": "amendment",
                "effective_start": "2026-03-01T00:00:00Z", "effective_end": "2027-01-01T00:00:00Z",
                "status": "active", "version": 1, "supersedes_id": "ED-A-AMD-2026",
                "raw_text": "冲突候选。",
            },
        }
        st2, body2 = dispatch_request(self.broker, "POST", "/api/amendments/replace", body=bad_request)
        self.assertEqual(st2, 409)
        self.assertEqual(body2["code"], "EDITION_INGEST_CONFLICT")
        old = self.store.get_edition("ED-A-AMD-2026")
        self.assertEqual(old["status"], "active")
        self.assertEqual(int(old["version"]), 1)

    def test_cli_replace_edition_pack_outputs_handover(self) -> None:
        db_file = str(Path(self.tmp.name) / "cli_swap.sqlite3")
        pack_path = SAMPLES_DIR / "version_swap_pack.json"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["--db", db_file, "replace-edition", "--pack", str(pack_path)])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "replaced")
        self.assertEqual(payload["handover"]["old_edition_id"], "ED-A-AMD-2026")
        self.assertEqual(payload["handover"]["new_edition_id"], "ED-A-AMD-2026-R2")
        self.assertTrue(payload["handover"]["rent"]["carried_over"])
        self.assertIn("改判", json.dumps(payload["adjudication"], ensure_ascii=False))

    def test_cli_replace_conflict_exits_3_with_conflict_json(self) -> None:
        conflict_edition = SWAP_PACK["deprecated_reject_candidate"]  # id == old id -> self-id conflict
        edition_file = Path(self.tmp.name) / "conflict_edition.json"
        edition_file.write_text(json.dumps(conflict_edition, ensure_ascii=False), encoding="utf-8")
        db_file = str(Path(self.tmp.name) / "cli_conflict.sqlite3")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main([
                "--db", db_file, "replace-edition",
                "--edition-json", str(edition_file),
                "--old-edition-id", "ED-A-AMD-2026",
                "--expected-version", "1",
            ])
        self.assertEqual(rc, 3)
        error_payload = json.loads(err.getvalue())
        self.assertEqual(error_payload["code"], "EDITION_INGEST_CONFLICT")
        self.assertTrue(error_payload["conflicts"])

    def test_handover_and_adjudication_survive_sqlite_reopen(self) -> None:
        db_file = str(Path(self.tmp.name) / "reopen.sqlite3")
        store1 = LeaseStore(db_file)
        store1.load_baseline_dataset(SAMPLES_DIR / "commercial_leases_baseline.json")
        broker1 = CounselLedgerService(store1, load_policy_config())
        result = broker1.replace_edition(SWAP_PACK["replace_request"])
        swap_id = result.handover.swap_id
        store1.close()

        store2 = LeaseStore(db_file)
        try:
            broker2 = CounselLedgerService(store2, load_policy_config())
            handovers = broker2.list_handover_receipts(lease_id="LEASE-A-2024-01")
            self.assertEqual(len(handovers), 1)
            self.assertEqual(handovers[0]["swap_id"], swap_id)
            reports = broker2.list_adjudication_reports(lease_id="LEASE-A-2024-01")
            self.assertEqual(len(reports), 1)
            old = store2.get_edition("ED-A-AMD-2026")
            self.assertEqual(old["status"], "superseded")
            self.assertEqual(int(old["version"]), 2)
            self.assertIsNotNone(store2.get_edition("ED-A-AMD-2026-R2"))
        finally:
            store2.close()


if __name__ == "__main__":
    unittest.main()
