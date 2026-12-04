"""Batch requisition order service: hold adjudication and line confirmation state machine."""

from __future__ import annotations

import re
import uuid
from typing import Any, Iterable

from ..reagent_store import ReagentSQLiteStore, utc_now_iso
from .contracts import (
    CONFIRMABLE_STATES,
    EVENT_CONFIRM,
    EVENT_WITHDRAW,
    LINE_STATE_CONFIRMED,
    LINE_STATE_HELD,
    LINE_STATE_PENDING,
    LINE_STATE_WITHDRAWN,
    WITHDRAWABLE_STATES,
    HoldAdjudication,
    LineConfirmationConflictError,
    LineEventRecord,
    LineNotFoundError,
    LineResolution,
    LineTransitionOutcome,
    OrderLineView,
    OrderNotFoundError,
    RequisitionOrderView,
)

_CAS_PATTERN = re.compile(r"^\d{2,7}-\d{2}-\d$")
_SKU_PATTERN = re.compile(r"^\d{6}$")


def _is_identifier_token(term: str) -> bool:
    """CAS / SKU literals are independent credentials, never alias evidence."""
    text = term.strip()
    return bool(_CAS_PATTERN.match(text) or _SKU_PATTERN.match(text))


class BatchRequisitionService:
    """Adjudicates batch hold scope and guards line-level confirm/withdraw transitions."""

    def __init__(self, store: ReagentSQLiteStore) -> None:
        self._store = store

    # ------------------------------------------------------------------
    # Order creation with batch-evidence hold adjudication
    # ------------------------------------------------------------------

    def create_order(
        self,
        applicant_id: str,
        applicant_role: str,
        resolutions: Iterable[LineResolution],
        *,
        lexicon_version: int,
        policy_hash: str,
        config_digest: str,
    ) -> RequisitionOrderView:
        """Persist a requisition order after ruling which lines are held together.

        Per requirement, neither line-by-line release (other lines keep using the
        faulty alias) nor a full-batch pause (independently evidenced goods get
        stuck) is acceptable; the ruling below holds exactly the lines whose hit
        relies on the disputed alias evidence without their own CAS/SKU credential,
        and writes the basis onto the order.
        """
        resolution_list = list(resolutions)
        adjudications, hold_basis_by_line = self._adjudicate_holds(resolution_list)

        order_id = f"ORD-{uuid.uuid4().hex[:12].upper()}"
        now = utc_now_iso()
        order_row = {
            "order_id": order_id,
            "applicant_id": applicant_id,
            "applicant_role": applicant_role,
            "status": "OPEN",
            "lexicon_version": int(lexicon_version),
            "policy_hash": policy_hash,
            "config_digest": config_digest,
            "adjudications": [item.to_dict() for item in adjudications],
            "created_at": now,
            "updated_at": now,
        }
        line_rows: list[dict[str, Any]] = []
        for res in resolution_list:
            state = res.initial_state()
            hold_basis = hold_basis_by_line.get(res.line_id, {})
            if hold_basis:
                state = LINE_STATE_HELD
            line_rows.append(
                {
                    "line_id": res.line_id,
                    "line_no": res.line_no,
                    "raw_query": res.raw_query,
                    "state": state,
                    "revision": 1,
                    "resolved_sku": res.resolved_sku,
                    "approximate": res.approximate,
                    "confirmed_sku": "",
                    "confirmed_by": "",
                    "resolution": res.to_dict(),
                    "hold_basis": hold_basis,
                    "updated_at": now,
                }
            )
        self._store.create_requisition_order(order_row, line_rows)
        view = self.get_order(order_id)
        assert view is not None  # created in the same transaction above
        return view

    def _adjudicate_holds(
        self,
        resolutions: list[LineResolution],
    ) -> tuple[list[HoldAdjudication], dict[str, dict[str, Any]]]:
        """Decide from this batch's search evidence which lines are held together."""
        adjudications: list[HoldAdjudication] = []
        hold_basis_by_line: dict[str, dict[str, Any]] = {}

        disputed = [res for res in resolutions if res.disputed]
        for disp in disputed:
            detail = disp.dispute_detail
            tainted = {
                str(term)
                for term in detail.get("tainted_terms", [])
                if not _is_identifier_token(str(term))
            }
            if not tainted:
                continue
            held: list[str] = []
            spared: list[dict[str, Any]] = []
            for other in resolutions:
                if other.line_id == disp.line_id or other.disputed:
                    continue
                if other.initial_state() != LINE_STATE_PENDING:
                    continue
                shared = sorted(
                    term for term in set(other.matched_terms) & tainted if not _is_identifier_token(term)
                )
                if not shared:
                    continue
                if other.exact_identifier_hit:
                    # 有独立凭据(CAS/货号显式命中),不被争议别名拖住。
                    spared.append(
                        {
                            "line_id": other.line_id,
                            "shared_terms": shared,
                            "reason": "independent_exact_identifier",
                        }
                    )
                    continue
                held.append(other.line_id)

            adjudication_id = f"ADJ-{uuid.uuid4().hex[:8].upper()}"
            rationale = self._render_rationale(disp, sorted(tainted), held, spared)
            adjudications.append(
                HoldAdjudication(
                    adjudication_id=adjudication_id,
                    disputed_line_id=disp.line_id,
                    tainted_terms=tuple(sorted(tainted)),
                    held_line_ids=tuple(held),
                    spared_lines=tuple(spared),
                    rationale=rationale,
                )
            )
            for line_id in held:
                line_res = next(res for res in resolutions if res.line_id == line_id)
                shared = sorted(set(line_res.matched_terms) & tainted)
                hold_basis_by_line[line_id] = {
                    "adjudication_id": adjudication_id,
                    "disputed_line_id": disp.line_id,
                    "tainted_terms": sorted(tainted),
                    "shared_terms": shared,
                    "rationale": rationale,
                }
        return adjudications, hold_basis_by_line

    @staticmethod
    def _render_rationale(
        disp: LineResolution,
        tainted: list[str],
        held: list[str],
        spared: list[dict[str, Any]],
    ) -> str:
        detail = disp.dispute_detail
        sku_side = detail.get("sku_pointed") or {}
        alias_side = detail.get("alias_pointed") or {}
        parts = [
            f"争议行 {disp.line_id}: 货号 {sku_side.get('sku_code', '?')} 指向 "
            f"{sku_side.get('canonical_name', '?')}({sku_side.get('cas_number', '?')}), "
            f"别名证据 {tainted} 指向 {alias_side.get('canonical_name', '?')}"
            f"({alias_side.get('cas_number', '?')}), 该别名凭据暂不可信。"
        ]
        if held:
            parts.append(
                f"行 {held} 的命中同样依赖上述别名证据且无单内显式 CAS/货号凭据, "
                "一并暂扣待核对(避免逐行放行让出错别名继续生效)。"
            )
        if spared:
            spared_ids = [item["line_id"] for item in spared]
            parts.append(
                f"行 {spared_ids} 虽共享别名证据, 但凭单内显式 CAS/货号独立命中, "
                "不予暂扣(避免整批暂停拖住有独立凭据的货)。"
            )
        if not held and not spared:
            parts.append("本批其他行未使用该争议别名证据, 无需连带暂扣。")
        return " ".join(parts)

    # ------------------------------------------------------------------
    # Line confirmation state machine (optimistic concurrency)
    # ------------------------------------------------------------------

    def confirm_line(
        self,
        order_id: str,
        line_id: str,
        sku_code: str,
        expected_revision: int,
        actor_id: str,
    ) -> LineTransitionOutcome:
        """Confirm one line as issuable; exactly one concurrent confirm wins.

        A confirmation arriving after a withdrawal carries the pre-withdrawal
        revision, fails the optimistic check, and is logged as a rejected event,
        so the line is never resurrected back to issuable by a late record.
        """
        order = self._require_order(order_id)
        line = self._require_line(order, line_id)
        candidate_skus = tuple(
            str(item.get("sku_code", ""))
            for item in (line.resolution.get("candidates") or [])
        )
        if candidate_skus and sku_code not in candidate_skus:
            raise LineConfirmationConflictError(
                line_id=line_id,
                expected_revision=expected_revision,
                actual_revision=line.revision,
                actual_state=line.state,
                reject_reason="SKU_NOT_IN_CANDIDATES",
            )
        return self._transition(
            order_id=order_id,
            line_id=line_id,
            event_type=EVENT_CONFIRM,
            sku_code=sku_code,
            actor_id=actor_id,
            expected_revision=expected_revision,
            allowed_states=CONFIRMABLE_STATES,
            new_state=LINE_STATE_CONFIRMED,
            confirmed_sku=sku_code,
            confirmed_by=actor_id,
        )

    def withdraw_confirmation(
        self,
        order_id: str,
        line_id: str,
        expected_revision: int,
        actor_id: str,
    ) -> LineTransitionOutcome:
        """Withdraw an applied confirmation, tombstoning the line via revision bump."""
        order = self._require_order(order_id)
        self._require_line(order, line_id)
        return self._transition(
            order_id=order_id,
            line_id=line_id,
            event_type=EVENT_WITHDRAW,
            sku_code="",
            actor_id=actor_id,
            expected_revision=expected_revision,
            allowed_states=WITHDRAWABLE_STATES,
            new_state=LINE_STATE_WITHDRAWN,
            confirmed_sku="",
            confirmed_by="",
        )

    def _transition(
        self,
        *,
        order_id: str,
        line_id: str,
        event_type: str,
        sku_code: str,
        actor_id: str,
        expected_revision: int,
        allowed_states: tuple[str, ...],
        new_state: str,
        confirmed_sku: str,
        confirmed_by: str,
    ) -> LineTransitionOutcome:
        event_id = f"EVT-{uuid.uuid4().hex[:12].upper()}"
        result = self._store.transition_order_line(
            order_id,
            line_id,
            expected_revision=expected_revision,
            allowed_states=allowed_states,
            new_state=new_state,
            confirmed_sku=confirmed_sku,
            confirmed_by=confirmed_by,
            event={
                "event_id": event_id,
                "event_type": event_type,
                "sku_code": sku_code,
                "actor_id": actor_id,
            },
        )
        event = LineEventRecord(
            event_id=event_id,
            order_id=order_id,
            line_id=line_id,
            event_type=event_type,
            sku_code=sku_code,
            actor_id=actor_id,
            expected_revision=int(expected_revision),
            applied=bool(result["applied"]),
            reject_reason=str(result["reject_reason"]),
            created_at=str(result["event_created_at"]),
        )
        line_view = self._line_view(result["line"])
        if not result["applied"]:
            raise LineConfirmationConflictError(
                line_id=line_id,
                expected_revision=expected_revision,
                actual_revision=int(result["actual_revision"]),
                actual_state=str(result["actual_state"]),
                reject_reason=str(result["reject_reason"]),
                event_id=event_id,
            )
        return LineTransitionOutcome(event=event, line=line_view)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_order(self, order_id: str) -> RequisitionOrderView | None:
        raw = self._store.fetch_requisition_order(order_id)
        if raw is None:
            return None
        lines = tuple(self._line_view(row) for row in raw["lines"])
        state_counts: dict[str, int] = {}
        for line in lines:
            state_counts[line.state] = state_counts.get(line.state, 0) + 1
        return RequisitionOrderView(
            order_id=str(raw["order_id"]),
            applicant_id=str(raw["applicant_id"]),
            applicant_role=str(raw["applicant_role"]),
            status=str(raw["status"]),
            lexicon_version=int(raw["lexicon_version"]),
            policy_hash=str(raw["policy_hash"]),
            config_digest=str(raw["config_digest"]),
            lines=lines,
            adjudications=tuple(
                HoldAdjudication(
                    adjudication_id=str(item["adjudication_id"]),
                    disputed_line_id=str(item["disputed_line_id"]),
                    tainted_terms=tuple(item["tainted_terms"]),
                    held_line_ids=tuple(item["held_line_ids"]),
                    spared_lines=tuple(item.get("spared_lines", [])),
                    rationale=str(item.get("rationale", "")),
                )
                for item in raw["adjudications"]
            ),
            events=tuple(
                LineEventRecord(
                    event_id=str(item["event_id"]),
                    order_id=str(item["order_id"]),
                    line_id=str(item["line_id"]),
                    event_type=str(item["event_type"]),
                    sku_code=str(item["sku_code"]),
                    actor_id=str(item["actor_id"]),
                    expected_revision=int(item["expected_revision"]),
                    applied=bool(item["applied"]),
                    reject_reason=str(item["reject_reason"]),
                    created_at=str(item["created_at"]),
                )
                for item in raw["events"]
            ),
            state_counts=state_counts,
            created_at=str(raw["created_at"]),
            updated_at=str(raw["updated_at"]),
        )

    @staticmethod
    def _line_view(row: dict[str, Any]) -> OrderLineView:
        return OrderLineView(
            line_id=str(row["line_id"]),
            line_no=int(row["line_no"]),
            raw_query=str(row["raw_query"]),
            state=str(row["state"]),
            revision=int(row["revision"]),
            resolved_sku=str(row["resolved_sku"]),
            approximate=bool(row["approximate"]),
            confirmed_sku=str(row["confirmed_sku"]),
            confirmed_by=str(row["confirmed_by"]),
            resolution=dict(row["resolution"]),
            hold_basis=dict(row["hold_basis"]),
            updated_at=str(row["updated_at"]),
        )

    def _require_order(self, order_id: str) -> RequisitionOrderView:
        order = self.get_order(order_id)
        if order is None:
            raise OrderNotFoundError(order_id)
        return order

    @staticmethod
    def _require_line(order: RequisitionOrderView, line_id: str) -> OrderLineView:
        line = order.get_line(line_id)
        if line is None:
            raise LineNotFoundError(f"{order.order_id}/{line_id}")
        return line
