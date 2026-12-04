"""Unit tests for M8 batch_requisition: order resolution, confirm races, and hold adjudication."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from lab_reagent_synonym.batch_requisition import (
    LINE_STATE_CONFIRMED,
    LINE_STATE_DISPUTED,
    LINE_STATE_HELD,
    LINE_STATE_PENDING,
    LINE_STATE_UNMATCHED,
    LINE_STATE_WITHDRAWN,
    LineConfirmationConflictError,
)
from lab_reagent_synonym.pipeline import ReagentSearchPipeline
from lab_reagent_synonym.settings import load_runtime_settings


class TestBatchRequisitionOrder(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self._tmp.name) / "data"
        self.settings = load_runtime_settings(
            data_dir=data_dir, db_path=data_dir / "reagent.sqlite"
        )
        self.pipeline = ReagentSearchPipeline(self.settings)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_disputed_batch(self):
        """L1 货号/别名冲突; L2 共享别名; L3 别名+独立CAS; L4 无关别名; L5 OOD."""
        return self.pipeline.create_batch_order(
            lines=[
                {"line_id": "L1", "query_text": "酒精 000215"},
                {"line_id": "L2", "query_text": "酒精 500mL"},
                {"line_id": "L3", "query_text": "酒精 00064-17-5"},
                {"line_id": "L4", "query_text": "木精 500mL"},
                {"line_id": "L5", "query_text": "食堂 午餐 盒饭"},
            ],
            applicant_id="U-CHEM-01",
            applicant_role="L2_LAB_STAFF",
        )

    def test_approximate_hit_annotated_on_original_order(self) -> None:
        """近似货号命中后,可领结果直接标注在原申领单的对应行上。"""
        order = self._create_disputed_batch()
        line = order.get_line("L4")
        assert line is not None
        self.assertEqual(line.state, LINE_STATE_PENDING)
        self.assertEqual(line.resolved_sku, "000601")
        self.assertTrue(line.approximate)
        self.assertEqual(order.applicant_id, "U-CHEM-01")
        self.assertGreater(order.lexicon_version, 0)
        self.assertTrue(order.policy_hash)

    def test_sku_alias_conflict_line_stays_disputed(self) -> None:
        """货号与别名指向不同试剂时争议行留待核对,且不可被确认。"""
        order = self._create_disputed_batch()
        line = order.get_line("L1")
        assert line is not None
        self.assertEqual(line.state, LINE_STATE_DISPUTED)
        detail = line.resolution["dispute_detail"]
        self.assertEqual(detail["sku_pointed"]["cas_number"], "00067-64-1")
        self.assertEqual(detail["alias_pointed"]["cas_number"], "00064-17-5")
        self.assertNotEqual(
            detail["sku_pointed"]["cas_number"], detail["alias_pointed"]["cas_number"]
        )
        candidate_sku = line.resolution["candidates"][0]["sku_code"]
        with self.assertRaises(LineConfirmationConflictError) as ctx:
            self.pipeline.confirm_order_line(
                order.order_id, "L1", candidate_sku, expected_revision=line.revision
            )
        self.assertEqual(ctx.exception.reject_reason, "STATE_NOT_ALLOWED")

    def test_hold_adjudication_holds_alias_dependent_lines_and_spares_independent(self) -> None:
        """裁定:共享争议别名且无独立凭据的行一并暂扣,显式 CAS 命中的行放行,依据写在单上。"""
        order = self._create_disputed_batch()
        line_l2 = order.get_line("L2")
        line_l3 = order.get_line("L3")
        line_l4 = order.get_line("L4")
        line_l5 = order.get_line("L5")
        assert line_l2 is not None and line_l3 is not None
        assert line_l4 is not None and line_l5 is not None
        self.assertEqual(line_l2.state, LINE_STATE_HELD)
        self.assertEqual(line_l3.state, LINE_STATE_PENDING)
        self.assertEqual(line_l4.state, LINE_STATE_PENDING)
        self.assertEqual(line_l5.state, LINE_STATE_UNMATCHED)

        self.assertEqual(len(order.adjudications), 1)
        adj = order.adjudications[0]
        self.assertEqual(adj.disputed_line_id, "L1")
        self.assertIn("L2", adj.held_line_ids)
        self.assertNotIn("L3", adj.held_line_ids)
        spared_ids = [item["line_id"] for item in adj.spared_lines]
        self.assertEqual(spared_ids, ["L3"])
        self.assertEqual(adj.spared_lines[0]["reason"], "independent_exact_identifier")
        self.assertIn("酒精", adj.tainted_terms)
        # 依据必须写回申领单:裁定书与暂扣行均带中文依据说明。
        self.assertIn("L1", adj.rationale)
        self.assertIn("暂扣", adj.rationale)
        hold_basis = line_l2.hold_basis
        self.assertEqual(hold_basis["disputed_line_id"], "L1")
        self.assertEqual(hold_basis["adjudication_id"], adj.adjudication_id)
        self.assertTrue(hold_basis["shared_terms"])

        # 被暂扣的行同样不可确认。
        with self.assertRaises(LineConfirmationConflictError):
            self.pipeline.confirm_order_line(
                order.order_id, "L2", line_l2.resolved_sku, expected_revision=line_l2.revision
            )

    def test_concurrent_confirm_different_skus_exactly_one_wins(self) -> None:
        """同一行并发确认不同货号时,乐观锁保证只有一个生效。"""
        order = self.pipeline.create_batch_order(
            lines=[{"line_id": "L1", "query_text": "酒精 500mL"}]
        )
        line = order.lines[0]
        self.assertEqual(line.state, LINE_STATE_PENDING)
        candidate_skus = [c["sku_code"] for c in line.resolution["candidates"]]
        self.assertGreaterEqual(len(candidate_skus), 2)
        sku_a, sku_b = candidate_skus[0], candidate_skus[1]
        self.assertNotEqual(sku_a, sku_b)

        outcomes: list[tuple[str, object]] = []

        def confirm(sku: str, actor: str) -> None:
            try:
                result = self.pipeline.confirm_order_line(
                    order.order_id, "L1", sku, expected_revision=1, actor_id=actor
                )
                outcomes.append(("applied", result.line.confirmed_sku))
            except LineConfirmationConflictError as exc:
                outcomes.append(("rejected", exc.reject_reason))

        threads = [
            threading.Thread(target=confirm, args=(sku_a, "U-A")),
            threading.Thread(target=confirm, args=(sku_b, "U-B")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        applied = [item for item in outcomes if item[0] == "applied"]
        rejected = [item for item in outcomes if item[0] == "rejected"]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0][1], "STALE_REVISION")

        reloaded = self.pipeline.get_batch_order(order.order_id)
        assert reloaded is not None
        reloaded_line = reloaded.lines[0]
        self.assertEqual(reloaded_line.state, LINE_STATE_CONFIRMED)
        self.assertEqual(reloaded_line.revision, 2)
        self.assertEqual(reloaded_line.confirmed_sku, applied[0][1])

    def test_withdraw_then_late_confirm_cannot_resurrect_line(self) -> None:
        """撤回确认后,迟到的确认记录被拒绝且该行保持撤回态,事件留痕。"""
        order = self.pipeline.create_batch_order(
            lines=[{"line_id": "L1", "query_text": "酒精 500mL"}]
        )
        line = order.lines[0]
        sku = line.resolved_sku

        confirmed = self.pipeline.confirm_order_line(
            order.order_id, "L1", sku, expected_revision=line.revision, actor_id="U-A"
        )
        self.assertEqual(confirmed.line.state, LINE_STATE_CONFIRMED)

        withdrawn = self.pipeline.withdraw_order_line(
            order.order_id, "L1", expected_revision=confirmed.line.revision, actor_id="U-A"
        )
        self.assertEqual(withdrawn.line.state, LINE_STATE_WITHDRAWN)
        self.assertEqual(withdrawn.line.confirmed_sku, "")

        # 迟到的确认携带撤回前的旧 revision,必须被拒绝且不得把行恢复成可领。
        with self.assertRaises(LineConfirmationConflictError) as ctx:
            self.pipeline.confirm_order_line(
                order.order_id, "L1", sku, expected_revision=confirmed.line.revision, actor_id="U-B"
            )
        self.assertEqual(ctx.exception.reject_reason, "STALE_REVISION")

        reloaded = self.pipeline.get_batch_order(order.order_id)
        assert reloaded is not None
        final_line = reloaded.lines[0]
        self.assertEqual(final_line.state, LINE_STATE_WITHDRAWN)
        self.assertEqual(final_line.confirmed_sku, "")

        rejected_events = [
            event for event in reloaded.events
            if event.event_type == "CONFIRM" and not event.applied
        ]
        self.assertEqual(len(rejected_events), 1)
        self.assertEqual(rejected_events[0].reject_reason, "STALE_REVISION")
        self.assertEqual(rejected_events[0].actor_id, "U-B")

    def test_deliberate_reconfirm_after_withdraw_requires_fresh_revision(self) -> None:
        """撤回后重新读取当前 revision 的显式确认可以生效,旧 revision 不行。"""
        order = self.pipeline.create_batch_order(
            lines=[{"line_id": "L1", "query_text": "酒精 500mL"}]
        )
        line = order.lines[0]
        sku = line.resolved_sku
        confirmed = self.pipeline.confirm_order_line(
            order.order_id, "L1", sku, expected_revision=line.revision, actor_id="U-A"
        )
        withdrawn = self.pipeline.withdraw_order_line(
            order.order_id, "L1", expected_revision=confirmed.line.revision, actor_id="U-A"
        )
        reconfirmed = self.pipeline.confirm_order_line(
            order.order_id, "L1", sku, expected_revision=withdrawn.line.revision, actor_id="U-A"
        )
        self.assertEqual(reconfirmed.line.state, LINE_STATE_CONFIRMED)
        self.assertEqual(reconfirmed.line.confirmed_sku, sku)

    def test_confirm_sku_outside_candidates_rejected(self) -> None:
        """确认的货号必须来自该行检索候选,防止凭空指定。"""
        order = self.pipeline.create_batch_order(
            lines=[{"line_id": "L1", "query_text": "酒精 500mL"}]
        )
        line = order.lines[0]
        with self.assertRaises(LineConfirmationConflictError) as ctx:
            self.pipeline.confirm_order_line(
                order.order_id, "L1", "000902", expected_revision=line.revision
            )
        self.assertEqual(ctx.exception.reject_reason, "SKU_NOT_IN_CANDIDATES")

    def test_order_persists_across_service_reload(self) -> None:
        """申领单状态与裁定依据落库,服务重启后可完整回读。"""
        order = self._create_disputed_batch()
        fresh_pipeline = ReagentSearchPipeline(self.settings)
        reloaded = fresh_pipeline.get_batch_order(order.order_id)
        assert reloaded is not None
        self.assertEqual(reloaded.state_counts, order.state_counts)
        self.assertEqual(len(reloaded.adjudications), 1)
        self.assertEqual(
            reloaded.adjudications[0].rationale, order.adjudications[0].rationale
        )
        self.assertEqual(reloaded.get_line("L2").state, LINE_STATE_HELD)  # type: ignore[union-attr]

    def test_missing_order_and_line_raise_key_errors(self) -> None:
        """不存在的单或行抛出明确的查找错误。"""
        self.assertIsNone(self.pipeline.get_batch_order("ORD-MISSING"))
        order = self.pipeline.create_batch_order(
            lines=[{"line_id": "L1", "query_text": "酒精 500mL"}]
        )
        from lab_reagent_synonym.batch_requisition import (
            LineNotFoundError,
            OrderNotFoundError,
        )

        with self.assertRaises(OrderNotFoundError):
            self.pipeline.confirm_order_line("ORD-MISSING", "L1", "000108", 1)
        with self.assertRaises(LineNotFoundError):
            self.pipeline.confirm_order_line(order.order_id, "L9", "000108", 1)


if __name__ == "__main__":
    unittest.main()
