"""Data contracts for batch requisition orders, line confirmation, and hold adjudication."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Line lifecycle states persisted on each requisition order line.
LINE_STATE_PENDING = "PENDING"  # 检索已命中,等待申领人确认可领
LINE_STATE_CONFIRMED = "CONFIRMED"  # 已确认可领
LINE_STATE_WITHDRAWN = "WITHDRAWN"  # 确认已撤回(墓碑态,迟到确认不得复活)
LINE_STATE_DISPUTED = "DISPUTED"  # 货号与别名指向不同试剂,留待核对
LINE_STATE_HELD = "HELD"  # 因共享争议别名证据被一并暂扣
LINE_STATE_UNMATCHED = "UNMATCHED"  # 未命中或被 OOD 拒识

LINE_STATES = (
    LINE_STATE_PENDING,
    LINE_STATE_CONFIRMED,
    LINE_STATE_WITHDRAWN,
    LINE_STATE_DISPUTED,
    LINE_STATE_HELD,
    LINE_STATE_UNMATCHED,
)

# States from which a confirmation may be applied. A late confirmation carries a
# stale expected_revision and is rejected by the optimistic check even when the
# line sits in WITHDRAWN; a deliberate re-confirm must re-read the current revision.
CONFIRMABLE_STATES = (LINE_STATE_PENDING, LINE_STATE_WITHDRAWN)
WITHDRAWABLE_STATES = (LINE_STATE_CONFIRMED,)

EVENT_CONFIRM = "CONFIRM"
EVENT_WITHDRAW = "WITHDRAW"


class OrderNotFoundError(KeyError):
    """Raised when a requisition order id does not exist."""


class LineNotFoundError(KeyError):
    """Raised when a line id does not exist on the given requisition order."""


class LineConfirmationConflictError(RuntimeError):
    """Raised when a confirm/withdraw loses the optimistic concurrency race."""

    def __init__(
        self,
        line_id: str,
        expected_revision: int,
        actual_revision: int,
        actual_state: str,
        reject_reason: str,
        event_id: str = "",
    ) -> None:
        self.line_id = line_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        self.actual_state = actual_state
        self.reject_reason = reject_reason
        self.event_id = event_id
        super().__init__(
            f"Line {line_id} transition rejected ({reject_reason}): "
            f"expected_revision={expected_revision}, actual_revision={actual_revision}, "
            f"state={actual_state}"
        )


@dataclass(frozen=True)
class LineResolution:
    """Search evidence resolved for one order line before any confirmation happens."""

    line_id: str
    line_no: int
    raw_query: str
    resolved_sku: str
    resolved_cas: str
    resolved_name: str
    approximate: bool
    exact_identifier_hit: bool
    matched_terms: tuple[str, ...] = field(default_factory=tuple)
    disputed: bool = False
    dispute_detail: dict[str, Any] = field(default_factory=dict)
    ood_rejected: bool = False
    ood_reason: str = ""
    candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    cache_key: str = ""
    lexicon_version: int = 0

    def initial_state(self) -> str:
        if self.disputed:
            return LINE_STATE_DISPUTED
        if self.ood_rejected or not self.resolved_sku:
            return LINE_STATE_UNMATCHED
        return LINE_STATE_PENDING

    def candidate_skus(self) -> tuple[str, ...]:
        return tuple(str(item.get("sku_code", "")) for item in self.candidates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "line_no": self.line_no,
            "raw_query": self.raw_query,
            "resolved_sku": self.resolved_sku,
            "resolved_cas": self.resolved_cas,
            "resolved_name": self.resolved_name,
            "approximate": self.approximate,
            "exact_identifier_hit": self.exact_identifier_hit,
            "matched_terms": list(self.matched_terms),
            "disputed": self.disputed,
            "dispute_detail": self.dispute_detail,
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "candidates": list(self.candidates),
            "cache_key": self.cache_key,
            "lexicon_version": self.lexicon_version,
        }


@dataclass(frozen=True)
class HoldAdjudication:
    """Batch-evidence ruling deciding which lines are held together with a disputed line."""

    adjudication_id: str
    disputed_line_id: str
    tainted_terms: tuple[str, ...]
    held_line_ids: tuple[str, ...]
    spared_lines: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "adjudication_id": self.adjudication_id,
            "disputed_line_id": self.disputed_line_id,
            "tainted_terms": list(self.tainted_terms),
            "held_line_ids": list(self.held_line_ids),
            "spared_lines": list(self.spared_lines),
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class OrderLineView:
    """Persisted state of one order line as shown on the requisition order."""

    line_id: str
    line_no: int
    raw_query: str
    state: str
    revision: int
    resolved_sku: str
    approximate: bool
    confirmed_sku: str
    confirmed_by: str
    resolution: dict[str, Any] = field(default_factory=dict)
    hold_basis: dict[str, Any] = field(default_factory=dict)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "line_no": self.line_no,
            "raw_query": self.raw_query,
            "state": self.state,
            "revision": self.revision,
            "resolved_sku": self.resolved_sku,
            "approximate": self.approximate,
            "confirmed_sku": self.confirmed_sku,
            "confirmed_by": self.confirmed_by,
            "resolution": self.resolution,
            "hold_basis": self.hold_basis,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class LineEventRecord:
    """Audit event for a confirm/withdraw attempt, including rejected late arrivals."""

    event_id: str
    order_id: str
    line_id: str
    event_type: str
    sku_code: str
    actor_id: str
    expected_revision: int
    applied: bool
    reject_reason: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "order_id": self.order_id,
            "line_id": self.line_id,
            "event_type": self.event_type,
            "sku_code": self.sku_code,
            "actor_id": self.actor_id,
            "expected_revision": self.expected_revision,
            "applied": self.applied,
            "reject_reason": self.reject_reason,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class LineTransitionOutcome:
    """Result of an applied confirm/withdraw transition on one order line."""

    event: LineEventRecord
    line: OrderLineView

    def to_dict(self) -> dict[str, Any]:
        return {"event": self.event.to_dict(), "line": self.line.to_dict()}


@dataclass(frozen=True)
class RequisitionOrderView:
    """Full requisition order with per-line states, adjudication basis, and event log."""

    order_id: str
    applicant_id: str
    applicant_role: str
    status: str
    lexicon_version: int
    policy_hash: str
    config_digest: str
    lines: tuple[OrderLineView, ...] = field(default_factory=tuple)
    adjudications: tuple[HoldAdjudication, ...] = field(default_factory=tuple)
    events: tuple[LineEventRecord, ...] = field(default_factory=tuple)
    state_counts: dict[str, int] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def get_line(self, line_id: str) -> OrderLineView | None:
        for line in self.lines:
            if line.line_id == line_id:
                return line
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "applicant_id": self.applicant_id,
            "applicant_role": self.applicant_role,
            "status": self.status,
            "lexicon_version": self.lexicon_version,
            "policy_hash": self.policy_hash,
            "config_digest": self.config_digest,
            "lines": [line.to_dict() for line in self.lines],
            "adjudications": [item.to_dict() for item in self.adjudications],
            "events": [item.to_dict() for item in self.events],
            "state_counts": dict(self.state_counts),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
