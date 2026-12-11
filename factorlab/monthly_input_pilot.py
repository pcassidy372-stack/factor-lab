"""Explicit, bounded monthly input experiment; no provider or publication writes.

An evidence package must pass the existing assessor before a connection factory
is called. The sole data path is capture_month followed by the canonical producer's
pure validators/calculator. A passed input experiment does not authorize production.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path
import hashlib
import re

from .benchmark_vintages import identifier
from .monthly_snapshot import CaptureBudget, capture_month, prior_month
from .monthly_producer import (prepare_publication, plan_universe, calculate_factors)
from .publication_contract import PublicationError, day, instant, prepare_rows
from .sue_plan import Invalid, canonical, load, require
from .sue_use_contract import package_from_files, assess, reference, utc


CONSUMER_CONTRACT = "immutable_publications_v1"
STAGES = ("request", "evidence_load", "qualification", "snapshot", "calculation")
_SOURCE_FILES = (
    "factorlab/monthly_input_pilot.py", "scripts/monthly_input_pilot.py",
    "factorlab/monthly_snapshot.py", "factorlab/monthly_producer.py",
    "factorlab/pit.py",
    "factorlab/publication_contract.py", "factorlab/sue_use_contract.py",
    "factorlab/sue_plan.py", "factorlab/sue_store.py", "factorlab/sue_acquire.py",
    "factorlab/sue_worker.py", "factorlab/sue_proposal.py", "scripts/sue_acquisition.py",
    "factorlab/benchmark_vintages.py", "factorlab/benchmark_loader.py",
)


@dataclass(frozen=True)
class PilotConfig:
    period: str
    expected_asof: str
    evidence_root: str | Path
    manifest_sha256: str
    evidence_cutoff: str
    source_revision: str
    selection_event: str
    vintage_id: str
    expected_consumer_contract: str
    declared_input_kind: str
    cutoff_mode: str
    capture_budget: CaptureBudget


def _validate(config):
    require(isinstance(config, PilotConfig), "invalid_pilot_config")
    begin, end = prior_month(config.period)
    require(begin <= day(config.expected_asof) < end, "pilot_asof_period_mismatch")
    require(isinstance(config.evidence_root, (str, Path)) and bool(str(config.evidence_root)),
            "pilot_evidence_root_required")
    reference(config.manifest_sha256)
    utc(config.evidence_cutoff)
    require(isinstance(config.source_revision, str) and
            re.fullmatch(r"[0-9a-f]{40}", config.source_revision), "pilot_source_revision_required")
    try:
        identifier(config.selection_event)
        identifier(config.vintage_id)
    except (ValueError, TypeError, AttributeError):
        raise Invalid("pilot_benchmark_identity_invalid") from None
    require(config.expected_consumer_contract == CONSUMER_CONTRACT, "pilot_consumer_contract_incompatible")
    require(config.declared_input_kind in ("retained", "synthetic_fixture"), "pilot_input_kind_required")
    require(config.cutoff_mode == "observed", "pilot_explicit_observed_cutoff_required")
    require(isinstance(config.capture_budget, CaptureBudget), "invalid_capture_budget")
    return begin, end


def _source_identity(revision):
    """Selected observed files, not a complete loaded-runtime or revision proof."""
    root = Path(__file__).resolve().parents[1]
    files = {}
    for name in _SOURCE_FILES:
        with (root / name).open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        require(len(raw) <= 2 * 1024 * 1024, "pilot_source_manifest_bound")
        files[name] = hashlib.sha256(raw).hexdigest()
    return {"declared_revision": revision, "declared_revision_verified": False,
            "complete_loaded_runtime_attested": False,
            "selected_source_file_sha256": files,
            "selected_source_manifest_sha256": hashlib.sha256(canonical(files)).hexdigest()}


def _safe_reason(exc, stage):
    if isinstance(exc, FileNotFoundError):
        return "evidence_file_not_found" if stage == "evidence_load" else "pilot_input_file_not_found"
    if isinstance(exc, PermissionError):
        return "evidence_file_unreadable" if stage == "evidence_load" else "pilot_input_unreadable"
    if isinstance(exc, (Invalid, PublicationError)):
        code = str(exc)
        if re.fullmatch(r"[a-z][a-z0-9_]{0,127}", code):
            return code
    state = getattr(exc, "pgcode", None)
    if state == "42P01":
        return "source_schema_unavailable"
    if state in ("42703", "42804", "42883"):
        return "source_schema_incompatible"
    if state == "42501":
        return "source_access_unavailable"
    if state in ("57014", "55P03") or isinstance(exc, TimeoutError):
        return "source_read_timed_out"
    if isinstance(exc, MemoryError):
        return "pilot_resource_limit"
    return "pilot_" + stage + "_failed"


def _failure(report, stage, exc):
    code = _safe_reason(exc, stage)
    report["stages"][stage] = {"state": "failed", "reason_codes": [code]}
    report["reason_codes"] = [code]
    report["outcome"] = {
        "request": "invalid_request", "evidence_load": "not_run_missing_or_invalid_evidence",
        "qualification": "qualification_failed", "snapshot": "snapshot_failed",
        "calculation": "calculation_failed",
    }[stage]
    return report


def run_pilot(config, *, connect):
    """Execute one complete monthly input experiment and return a shareable report.

    ``connect`` is an explicit fresh-connection factory and must defer credential
    lookup until called. No environment variable is consulted by this module.
    Data-origin labels are caller declarations; the report never certifies them.
    """
    report = {
        "report_version": 1, "scope": "monthly_input_pilot", "outcome": "not_run",
        "reason_codes": [],
        "stages": {name: {"state": "not_run", "reason_codes": []} for name in STAGES},
        "provenance_independently_verified": False,
        "source_completeness_certified": False, "historical_pre_event_qualified": False,
        "trading_authority": False, "publication_created": False,
    }
    try:
        begin, end = _validate(config)
        require(callable(connect), "pilot_connection_factory_required")
        report.update(period=config.period, required_month_start=begin.isoformat(),
                      required_month_end=end.isoformat(), expected_asof=config.expected_asof,
                      evidence_cutoff=utc(config.evidence_cutoff),
                      snapshot_cutoff_mode=config.cutoff_mode,
                      expected_consumer_contract=config.expected_consumer_contract,
                      declared_input_kind=config.declared_input_kind,
                      source_identity=_source_identity(config.source_revision),
                      capture_budget=asdict(config.capture_budget))
        report["stages"]["request"]["state"] = "passed"
    except Exception as exc:
        return _failure(report, "request", exc)
    try:
        package = package_from_files(config.evidence_root, config.manifest_sha256)
        report["stages"]["evidence_load"]["state"] = "passed"
    except Exception as exc:
        return _failure(report, "evidence_load", exc)
    try:
        qualification = assess(package, config.evidence_cutoff)
        require(qualification["period"] == config.period, "pilot_evidence_period_mismatch")
        require(qualification["asof"] == config.expected_asof, "pilot_evidence_asof_mismatch")
        manifest = load(package["manifest"].encode())
        plan = load(package["files"][manifest["plan"]].encode())["body"]
        retained_eligible = plan["coverage"]["eligible"]
        minimum = (3 * retained_eligible + 4) // 5
        report["qualification"] = {
            "contract_version": qualification["version"], "use": qualification["use"],
            "not_before": qualification["not_before"],
            "scope_count": len(qualification["scope_ids"]),
            "assessed_subjects": len(qualification["outcomes"]),
            "window_rows": len(qualification["rows"]), "history_rows": len(qualification["history"]),
            "retained_plan_eligible_count": retained_eligible,
            "retained_plan_minimum_sue_usable": minimum,
            "qualification_subject_limit": 1000,
            "retained_plan_exceeds_subject_capacity": minimum > 1000,
            "retained_counts_are_current_source_counts": False,
        }
        report["stages"]["qualification"]["state"] = "passed"
    except Exception as exc:
        return _failure(report, "qualification", exc)
    try:
        capture_report = {}
        snapshot = capture_month(
            connect, config.period, selection_event=config.selection_event, vintage_id=config.vintage_id,
            sue_evidence=package, research_cutoff=config.evidence_cutoff,
            capture_budget=config.capture_budget, cutoff_mode=config.cutoff_mode,
            capture_report=capture_report)
        payload = snapshot.unpack()
        require(payload["asof"] == config.expected_asof, "pilot_snapshot_asof_mismatch")
        benchmark = payload.get("benchmark_identity", {})
        require(benchmark.get("selection_event_id") == identifier(config.selection_event) and
                benchmark.get("vintage_id") == identifier(config.vintage_id),
                "pilot_snapshot_benchmark_identity_mismatch")
        require(instant(payload["observed_at"]) == instant(payload["research_cutoff"]),
                "pilot_snapshot_observed_cutoff_mismatch")
        require(capture_report.get("transaction_read_only") == "on" and
                capture_report.get("transaction_isolation") in ("repeatable read", "serializable") and
                instant(capture_report.get("observed_at")) == instant(payload["observed_at"]),
                "pilot_capture_verification_missing")
        report["snapshot"] = {
            "asof": payload["asof"], "observed_at": payload["observed_at"],
            "research_cutoff": payload["research_cutoff"],
            "full_scope_count": len(payload["security_ids"]),
            "window_sue_rows": len(payload["surprises"]), "full_sue_history_rows": len(payload["sue_history"]),
            "frozen_payload_bytes": len(snapshot.payload_json.encode("utf-8")),
            "capture_checks": {key: capture_report[key] for key in
                               ("transaction_read_only", "transaction_isolation", "observed_at")
                               if key in capture_report},
        }
        verification = getattr(connect, "pilot_verification", {})
        report["connection_verification"] = {
            "target_binding": ("verified_connection_parameters"
                               if verification.get("target_binding") == "verified_connection_parameters"
                               else "not_attested_by_factory"),
            "database_identity_attested": False,
        }
        if type(verification.get("ssl_in_use")) is bool:
            report["connection_verification"]["ssl_in_use"] = verification["ssl_in_use"]
        report["stages"]["snapshot"]["state"] = "passed"
    except Exception as exc:
        return _failure(report, "snapshot", exc)
    try:
        # prepare_publication is pure: it validates qualification/identities and
        # constructs a specification. Its publishing callback is never submitted.
        spec, _ = prepare_publication(snapshot, config.source_revision)
        universe = plan_universe(payload)
        investable = sum(row["in_universe"] for row in universe)
        report["calculation"] = {
            "universe_rows": len(universe), "investable_rows": investable,
            "minimum_sue_usable": (3 * investable + 4) // 5,
            "qualification_subject_limit": 1000,
        }
        require(report["calculation"]["minimum_sue_usable"] <= 1000,
                "sue_evidence_subject_capacity_exceeded")
        factors, coverage = calculate_factors(payload, universe)
        prepare_rows(spec, universe, factors)
        report["calculation"].update(factor_rows=len(factors), factor_coverage=coverage)
        report["stages"]["calculation"]["state"] = "passed"
        report["outcome"] = ("synthetic_validation_only" if config.declared_input_kind == "synthetic_fixture"
                             else "input_pilot_completed")
        return report
    except Exception as exc:
        return _failure(report, "calculation", exc)
