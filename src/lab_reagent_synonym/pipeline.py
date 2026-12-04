"""End-to-end reagent search pipeline coordinating M1 through M7."""

from __future__ import annotations

import json
from typing import Any, Iterable

from .batch_requisition import (
    BatchRequisitionService,
    LineResolution,
    LineTransitionOutcome,
    RequisitionOrderView,
)
from .cas_token_normalizer import CasTokenNormalizerService
from .cas_token_normalizer.contracts import QueryNormalizationResult
from .catalog_matcher import (
    CatalogMatcherService,
    CatalogReagentItem,
    SingleQueryMatchInput,
)
from .catalog_matcher.contracts import MatchCandidate
from .grade_calibrator import CalibrationConfig, GradeCalibratorService
from .grade_calibrator.contracts import CalibrationOutcome
from .hazmat_policy_filter import ApplicantContext, HazmatPolicyFilterService
from .hazmat_policy_filter.contracts import HazmatFilterSummary
from .purity_alias_graph import PurityAliasGraphService
from .purity_alias_graph.contracts import PurityAliasExpansionResult
from .reagent_lexicon import (
    LexiconEdgeRecord,
    LexiconPublishRequest,
    LexiconRevisionSnapshot,
    ReagentLexiconService,
)
from .reagent_store import ReagentSQLiteStore
from .requisition_journal import RequisitionAuditRecord, RequisitionJournalService
from .settings import ReagentRuntimeSettings, load_runtime_settings


class ReagentSearchPipeline:
    """Stateful application facade wiring all seven reagent search subsystems."""

    def __init__(self, settings: ReagentRuntimeSettings | None = None) -> None:
        self.settings = settings or load_runtime_settings()
        self.store = ReagentSQLiteStore(self.settings.db_path)
        self.normalizer = CasTokenNormalizerService()
        self.hazmat_filter = HazmatPolicyFilterService(self.settings.lexicon_policy)
        self.lexicon = ReagentLexiconService(
            store=self.store,
            default_policy_hash=self.hazmat_filter.policy_hash,
        )
        self.alias_graph = PurityAliasGraphService(
            max_hops=int(self.settings.lexicon_policy.get("default_max_alias_hops", 4)),
            hop_decay_base=float(self.settings.calibration_rules.get("hop_decay_base", 0.84)),
        )
        self.calibrator = GradeCalibratorService(
            CalibrationConfig.from_dict(self.settings.calibration_rules)
        )
        self.journal = RequisitionJournalService(
            store=self.store,
            snapshot_dir=self.settings.data_dir / "snapshots",
        )
        self.batch_orders = BatchRequisitionService(store=self.store)
        self._bootstrap_seed_data()
        self.matcher = self._build_matcher()

    def _bootstrap_seed_data(self) -> None:
        catalog_seed = self.settings.sample_data_dir / "reagent_catalog_seed.json"
        if not self.store.list_catalog_items() and catalog_seed.is_file():
            records = json.loads(catalog_seed.read_text(encoding="utf-8"))
            self.store.upsert_catalog_items(records)

        lexicon_seed = self.settings.sample_data_dir / "lexicon_v1_baseline.json"
        if self.lexicon.current_version == 0 and lexicon_seed.is_file():
            self.lexicon.seed_from_json_if_empty(
                lexicon_seed,
                policy_hash=self.hazmat_filter.policy_hash,
            )

    def _build_matcher(self) -> CatalogMatcherService:
        items = [CatalogReagentItem.from_dict(row) for row in self.store.list_catalog_items()]
        hierarchy = self.settings.lexicon_policy.get("purity_hierarchy")
        return CatalogMatcherService(items, purity_hierarchy=hierarchy)

    def publish_lexicon_revision(
        self,
        expected_version: int,
        author: str,
        note: str,
        raw_entries: Iterable[dict[str, Any]],
    ) -> LexiconRevisionSnapshot:
        """Validate acyclicity and publish next lexicon revision with optimistic locking."""
        edges = tuple(
            LexiconEdgeRecord(
                source=str(item["source"]),
                target=str(item["target"]),
                relation=str(item.get("relation", "SYNONYM")),
                weight=float(item.get("weight", 0.95)),
            )
            for item in raw_entries
        )
        probe_snapshot = LexiconRevisionSnapshot(
            version=expected_version + 1,
            author=author,
            note=note,
            policy_hash=self.hazmat_filter.policy_hash,
            entries_digest="probe",
            created_at="",
            edges=edges,
        )
        self.alias_graph.ensure_graph_loaded(
            probe_snapshot,
            config_digest=f"probe-{expected_version + 1}",
        )
        published = self.lexicon.publish_revision(
            LexiconPublishRequest(
                expected_version=expected_version,
                author=author,
                note=note,
                entries=edges,
                policy_hash=self.hazmat_filter.policy_hash,
            )
        )
        self.alias_graph.ensure_graph_loaded(
            published,
            config_digest=self.settings.combined_config_digest(),
        )
        return published

    def _run_search_core(
        self,
        query_text: str,
        applicant_id: str,
        applicant_role: str,
        requested_volume_ml: int | None,
        required_grade: str,
        safety_training_valid: bool,
        top_k: int | None,
        lexicon_version: int | None,
        request_id: str,
    ) -> tuple[
        QueryNormalizationResult,
        PurityAliasExpansionResult,
        ApplicantContext,
        tuple[MatchCandidate, ...],
        HazmatFilterSummary,
        CalibrationOutcome,
    ]:
        """Shared normalize -> expand -> match -> hazmat -> calibrate search core."""
        snapshot = self.lexicon.get_revision(version=lexicon_version)
        if snapshot is None:
            raise RuntimeError("Active reagent lexicon is empty; publish or seed a revision first")

        norm = self.normalizer.normalize_query(query_text)
        expansion = self.alias_graph.expand_terms(
            seed_terms=norm.normalized_terms(),
            snapshot=snapshot,
            config_digest=self.settings.combined_config_digest(),
        )

        effective_vol = (
            int(requested_volume_ml)
            if requested_volume_ml is not None
            else (norm.detected_volume_ml or 500)
        )
        effective_grade = (
            required_grade.strip().upper()
            if required_grade
            else (
                norm.detected_grades[0]
                if norm.detected_grades
                else (expansion.expanded_grades[0] if expansion.expanded_grades else "")
            )
        )

        cas_targets = tuple(
            dict.fromkeys(
                [item.cas_string for item in norm.cas_matches] + list(expansion.expanded_cas)
            )
        )
        sku_targets = tuple(item.sku_code for item in norm.sku_matches)

        match_input = SingleQueryMatchInput(
            query_id=request_id or "single",
            term_weights=expansion.weight_map(),
            cas_targets=cas_targets,
            sku_targets=sku_targets,
            required_grade=effective_grade,
            detected_grades=norm.detected_grades or expansion.expanded_grades,
            top_k=int(top_k or self.settings.calibration_rules.get("top_k_default", 8)),
        )
        raw_candidates = self.matcher.match_single(match_input)

        applicant = ApplicantContext(
            applicant_id=applicant_id,
            applicant_role=applicant_role,
            requested_volume_ml=effective_vol,
            safety_training_valid=safety_training_valid,
        )
        allowed_candidates, hazmat_summary = self.hazmat_filter.filter_candidates(
            raw_candidates, applicant
        )
        calibration = self.calibrator.calibrate_and_rank(
            allowed_candidates,
            hazmat_summary=hazmat_summary,
        )
        return norm, expansion, applicant, raw_candidates, hazmat_summary, calibration

    def search_requisition(
        self,
        query_text: str,
        applicant_id: str = "U-ADMIN-001",
        applicant_role: str = "L2_LAB_STAFF",
        requested_volume_ml: int | None = None,
        required_grade: str = "",
        request_id: str = "",
        safety_training_valid: bool = True,
        top_k: int | None = None,
        lexicon_version: int | None = None,
    ) -> RequisitionAuditRecord:
        """Execute single reagent search end-to-end and persist full audit lineage."""
        norm, expansion, applicant, _raw, hazmat_summary, calibration = self._run_search_core(
            query_text=query_text,
            applicant_id=applicant_id,
            applicant_role=applicant_role,
            requested_volume_ml=requested_volume_ml,
            required_grade=required_grade,
            safety_training_valid=safety_training_valid,
            top_k=top_k,
            lexicon_version=lexicon_version,
            request_id=request_id,
        )
        return self.journal.record_requisition(
            request_id=request_id,
            applicant=applicant,
            normalization=norm,
            expansion=expansion,
            hazmat_summary=hazmat_summary,
            calibration=calibration,
            config_digest=self.settings.combined_config_digest(),
        )

    # ------------------------------------------------------------------
    # M8: batch requisition orders with line confirmation state machine
    # ------------------------------------------------------------------

    def create_batch_order(
        self,
        lines: Iterable[dict[str, Any]],
        applicant_id: str = "U-ADMIN-001",
        applicant_role: str = "L2_LAB_STAFF",
        safety_training_valid: bool = True,
        top_k: int | None = None,
        lexicon_version: int | None = None,
    ) -> RequisitionOrderView:
        """Resolve each requisition line, adjudicate batch holds, and persist the order."""
        resolutions: list[LineResolution] = []
        used_lexicon_version = self.lexicon.current_version
        for idx, item in enumerate(lines, start=1):
            query_text = str(item.get("query_text", ""))
            line_id = str(item.get("line_id") or f"L{idx}")
            norm, expansion, _applicant, raw_candidates, _hazmat, calibration = (
                self._run_search_core(
                    query_text=query_text,
                    applicant_id=applicant_id,
                    applicant_role=applicant_role,
                    requested_volume_ml=item.get("requested_volume_ml"),
                    required_grade=str(item.get("required_grade", "")),
                    safety_training_valid=safety_training_valid,
                    top_k=top_k,
                    lexicon_version=lexicon_version,
                    request_id=line_id,
                )
            )
            used_lexicon_version = expansion.lexicon_version
            resolutions.append(
                self._build_line_resolution(
                    line_id=line_id,
                    line_no=idx,
                    query_text=query_text,
                    norm=norm,
                    expansion=expansion,
                    raw_candidates=raw_candidates,
                    calibration=calibration,
                )
            )
        return self.batch_orders.create_order(
            applicant_id=applicant_id,
            applicant_role=applicant_role,
            resolutions=resolutions,
            lexicon_version=used_lexicon_version,
            policy_hash=self.hazmat_filter.policy_hash,
            config_digest=self.settings.combined_config_digest(),
        )

    @staticmethod
    def _build_line_resolution(
        line_id: str,
        line_no: int,
        query_text: str,
        norm: QueryNormalizationResult,
        expansion: PurityAliasExpansionResult,
        raw_candidates: tuple[MatchCandidate, ...],
        calibration: CalibrationOutcome,
    ) -> LineResolution:
        """Annotate one order line with its issuable result and dispute evidence."""
        raw_by_sku = {cand.item.sku_code: cand for cand in raw_candidates}
        ranked = calibration.ranked_items
        top = ranked[0] if ranked else None

        explicit_skus = [match.sku_code for match in norm.sku_matches]
        explicit_cas = [match.cas_string for match in norm.cas_matches]

        # 货号字面值指向的试剂(目录事实,不经过融合排序)。
        sku_pointed = next(
            (raw_by_sku[sku] for sku in explicit_skus if sku in raw_by_sku),
            None,
        )
        # 别名证据指向的最优候选(排除货号字面值直接命中的 SKU)。
        alias_pointed = next(
            (
                cand
                for cand in raw_candidates
                if cand.item.sku_code not in set(explicit_skus)
                and cand.scores.matched_terms
            ),
            None,
        )
        disputed = bool(
            sku_pointed is not None
            and alias_pointed is not None
            and alias_pointed.item.cas_number != sku_pointed.item.cas_number
        )

        resolved_sku = top.sku_code if top else ""
        resolved_cas = top.cas_number if top else ""
        resolved_name = top.canonical_name if top else ""
        resolved_raw = raw_by_sku.get(resolved_sku)
        matched_terms = tuple(resolved_raw.scores.matched_terms) if resolved_raw else ()
        exact_identifier_hit = bool(
            resolved_sku
            and (resolved_sku in explicit_skus or resolved_cas in explicit_cas)
        )

        dispute_detail: dict[str, Any] = {}
        if disputed:
            assert sku_pointed is not None and alias_pointed is not None
            dispute_detail = {
                "sku_pointed": {
                    "sku_code": sku_pointed.item.sku_code,
                    "cas_number": sku_pointed.item.cas_number,
                    "canonical_name": sku_pointed.item.canonical_name,
                },
                "alias_pointed": {
                    "sku_code": alias_pointed.item.sku_code,
                    "cas_number": alias_pointed.item.cas_number,
                    "canonical_name": alias_pointed.item.canonical_name,
                },
                "tainted_terms": list(alias_pointed.scores.matched_terms),
            }

        return LineResolution(
            line_id=line_id,
            line_no=line_no,
            raw_query=query_text,
            resolved_sku=resolved_sku,
            resolved_cas=resolved_cas,
            resolved_name=resolved_name,
            approximate=bool(resolved_sku) and not exact_identifier_hit,
            exact_identifier_hit=exact_identifier_hit,
            matched_terms=matched_terms,
            disputed=disputed,
            dispute_detail=dispute_detail,
            ood_rejected=calibration.ood_rejected,
            ood_reason=calibration.ood_reason,
            candidates=tuple(item.to_dict() for item in ranked),
            cache_key=expansion.cache_key,
            lexicon_version=expansion.lexicon_version,
        )

    def confirm_order_line(
        self,
        order_id: str,
        line_id: str,
        sku_code: str,
        expected_revision: int,
        actor_id: str = "U-ADMIN-001",
    ) -> LineTransitionOutcome:
        return self.batch_orders.confirm_line(
            order_id=order_id,
            line_id=line_id,
            sku_code=sku_code,
            expected_revision=expected_revision,
            actor_id=actor_id,
        )

    def withdraw_order_line(
        self,
        order_id: str,
        line_id: str,
        expected_revision: int,
        actor_id: str = "U-ADMIN-001",
    ) -> LineTransitionOutcome:
        return self.batch_orders.withdraw_confirmation(
            order_id=order_id,
            line_id=line_id,
            expected_revision=expected_revision,
            actor_id=actor_id,
        )

    def get_batch_order(self, order_id: str) -> RequisitionOrderView | None:
        return self.batch_orders.get_order(order_id)

    def search_batch(self, requests: Iterable[dict[str, Any]]) -> list[RequisitionAuditRecord]:
        """Run batch requisition search with guaranteed per-query batch invariance."""
        results: list[RequisitionAuditRecord] = []
        for idx, item in enumerate(requests, start=1):
            rec = self.search_requisition(
                query_text=str(item.get("query_text", "")),
                applicant_id=str(item.get("applicant_id", f"BATCH-{idx}")),
                applicant_role=str(item.get("applicant_role", "L2_LAB_STAFF")),
                requested_volume_ml=item.get("requested_volume_ml"),
                required_grade=str(item.get("required_grade", "")),
                request_id=str(item.get("request_id", f"BATCH-REQ-{idx}")),
                safety_training_valid=bool(item.get("safety_training_valid", True)),
                top_k=item.get("top_k"),
                lexicon_version=item.get("lexicon_version"),
            )
            results.append(rec)
        return results

    def status_overview(self) -> dict[str, Any]:
        return {
            "service": "lab_reagent_synonym",
            "journal_mode": self.store.get_journal_mode(),
            "active_lexicon_version": self.lexicon.current_version,
            "catalog_size": len(self.store.list_catalog_items()),
            "policy_id": self.hazmat_filter.policy_id,
            "policy_hash": self.hazmat_filter.policy_hash,
            "config_digest": self.settings.combined_config_digest(),
            "graph_cache": self.alias_graph.get_cache_stats().to_dict(),
        }
