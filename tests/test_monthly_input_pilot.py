"""Software-only input-pilot regressions; every retained document here is synthetic."""
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from factorlab import monthly_input_pilot as pilot
from factorlab.monthly_producer import FrozenMonthlyInputs
from factorlab.monthly_snapshot import CaptureBudget
from factorlab.sue_plan import Invalid
from factorlab.sue_use_contract import production_resolver
from monthly_samples import monthly_sample
from sue_use_samples import attach, publish_files, change
from scripts import monthly_input_pilot as cli
from test_publication_postgres import database


SELECTION = "11111111-1111-1111-1111-111111111111"
VINTAGE = "22222222-2222-2222-2222-222222222222"
EVIDENCE_CUTOFF = "2020-09-02T13:00:00+00:00"
OBSERVED_AT = "2020-09-02T14:00:00+00:00"


@pytest.fixture
def prepared(tmp_path):
    payload = monthly_sample(10)
    package = attach(payload)
    payload["research_cutoff"] = payload["observed_at"] = OBSERVED_AT
    payload["benchmark_identity"] = {
        "mode": "benchmark-vintage-v1", "selection_event_id": SELECTION,
        "vintage_id": VINTAGE, "rows": payload["benchmarks"],
    }
    root = tmp_path / "PRIVATE_EVIDENCE_PATH"
    root.mkdir(mode=0o700)
    manifest = publish_files(root, package)
    config = pilot.PilotConfig(
        period="2020-09", expected_asof="2020-08-31", evidence_root=root,
        manifest_sha256=manifest, evidence_cutoff=EVIDENCE_CUTOFF, source_revision="a" * 40,
        selection_event=SELECTION, vintage_id=VINTAGE,
        expected_consumer_contract=pilot.CONSUMER_CONTRACT,
        declared_input_kind="synthetic_fixture", cutoff_mode="observed",
        capture_budget=CaptureBudget(max_scope=1000, max_rows=100000, max_bytes=32 * 1024 * 1024,
                                     max_seconds=30))
    return config, payload, package


def capture_stub(monkeypatch, payload, calls=None):
    def capture(connect, period, **kwargs):
        if calls is not None:
            calls.append((period, kwargs))
        connect()  # The test explicitly observes when credential/connection work begins.
        assert kwargs["cutoff_mode"] == "observed"
        assert kwargs["research_cutoff"] == EVIDENCE_CUTOFF
        kwargs["capture_report"].update(transaction_read_only="on", transaction_isolation="repeatable read",
                                         observed_at=payload["observed_at"])
        return FrozenMonthlyInputs.freeze(payload)
    monkeypatch.setattr(pilot, "capture_month", capture)


def test_complete_software_pilot_preserves_clock_meanings_and_false_authorities(prepared, monkeypatch):
    config, payload, _ = prepared
    before = deepcopy(payload)
    calls, connections = [], []
    capture_stub(monkeypatch, payload, calls)
    report = pilot.run_pilot(config, connect=lambda: connections.append(True))
    assert report["outcome"] == "synthetic_validation_only"
    assert all(stage["state"] == "passed" for stage in report["stages"].values())
    assert report["evidence_cutoff"] == EVIDENCE_CUTOFF
    assert report["snapshot"]["observed_at"] == report["snapshot"]["research_cutoff"] == OBSERVED_AT
    assert report["snapshot"]["capture_checks"]["transaction_read_only"] == "on"
    assert report["calculation"]["investable_rows"] == 10
    assert report["calculation"]["factor_coverage"]["gp_a"] == {"eligible": 8, "raw_present": 8}
    assert report["calculation"]["factor_coverage"]["sue"] == {"eligible": 10, "raw_present": 10}
    assert len(connections) == len(calls) == 1 and payload == before
    for key in ("provenance_independently_verified", "source_completeness_certified",
                "historical_pre_event_qualified", "trading_authority", "publication_created"):
        assert report[key] is False
    assert report["source_identity"]["declared_revision_verified"] is False
    assert report["source_identity"]["complete_loaded_runtime_attested"] is False
    encoded = json.dumps(report)
    for private in (str(config.evidence_root), config.manifest_sha256, SELECTION, VINTAGE, "SYNTH_1"):
        assert private not in encoded


def test_retained_label_alone_never_attests_provenance(prepared, monkeypatch):
    config, payload, _ = prepared
    capture_stub(monkeypatch, payload)
    report = pilot.run_pilot(replace(config, declared_input_kind="retained"), connect=lambda: None)
    assert report["outcome"] == "input_pilot_completed"
    assert report["provenance_independently_verified"] is False
    assert report["publication_created"] is False


def test_missing_real_input_stage_is_not_a_completed_pilot(prepared):
    config, _, _ = prepared
    report = pilot.run_pilot(replace(config, manifest_sha256="0" * 64),
                             connect=lambda: pytest.fail("missing evidence reached database"))
    assert report["outcome"] == "not_run_missing_or_invalid_evidence"
    assert report["reason_codes"] == ["evidence_file_not_found"]
    assert report["stages"]["evidence_load"]["state"] == "failed"
    assert all(report["stages"][name]["state"] == "not_run" for name in
               ("qualification", "snapshot", "calculation"))
    assert "qualification" not in report  # No invented zero-qualified count.


@pytest.mark.parametrize("kwargs,reason", [
    ({"period": "2020-10", "expected_asof": "2020-09-30"}, "pilot_evidence_period_mismatch"),
    ({"expected_asof": "2020-08-28"}, "pilot_evidence_asof_mismatch"),
    ({"evidence_cutoff": "2020-09-02T12:59:59Z"}, "sue_use_after_cutoff"),
])
def test_old_period_wrong_asof_and_early_cutoff_refuse_before_credentials(prepared, kwargs, reason):
    config, _, _ = prepared
    report = pilot.run_pilot(replace(config, **kwargs), connect=lambda: pytest.fail("unqualified DB connection"))
    assert report["outcome"] == "qualification_failed"
    assert report["reason_codes"] == [reason]
    assert report["stages"]["snapshot"]["state"] == report["stages"]["calculation"]["state"] == "not_run"


def test_mixed_basis_package_refuses_without_source_or_calculation(prepared, tmp_path):
    config, _, package = prepared
    change(package, "events", lambda value: value["records"][0].update(accounting="different_basis"))
    root = tmp_path / "mixed"
    root.mkdir(mode=0o700)
    config = replace(config, evidence_root=root, manifest_sha256=publish_files(root, package))
    report = pilot.run_pilot(config, connect=lambda: pytest.fail("mixed basis reached DB"))
    assert report["reason_codes"] == ["sue_use_incompatible_basis"]
    assert report["stages"]["snapshot"]["state"] == "not_run"


def test_explicit_observed_mode_is_required_before_file_or_credential_access(prepared, monkeypatch):
    config, _, _ = prepared
    monkeypatch.setattr(pilot, "package_from_files", lambda *a: pytest.fail("invalid config read evidence"))
    report = pilot.run_pilot(replace(config, cutoff_mode="requested"), connect=lambda: pytest.fail("connection"))
    assert report["outcome"] == "invalid_request"
    assert report["reason_codes"] == ["pilot_explicit_observed_cutoff_required"]


def test_bounded_capture_failure_does_not_run_calculator(prepared, monkeypatch):
    config, _, _ = prepared
    monkeypatch.setattr(pilot, "capture_month", lambda *a, **kw: (_ for _ in ()).throw(Invalid("capture_row_limit_exceeded")))
    monkeypatch.setattr(pilot, "prepare_publication", lambda *a: pytest.fail("calculation after truncated capture"))
    report = pilot.run_pilot(config, connect=lambda: None)
    assert report["outcome"] == "snapshot_failed"
    assert report["reason_codes"] == ["capture_row_limit_exceeded"]
    assert report["stages"]["calculation"]["state"] == "not_run"


def test_wrong_benchmark_identity_stops_before_calculation(prepared, monkeypatch):
    config, payload, _ = prepared
    payload["benchmark_identity"]["vintage_id"] = SELECTION
    capture_stub(monkeypatch, payload)
    report = pilot.run_pilot(config, connect=lambda: None)
    assert report["reason_codes"] == ["pilot_snapshot_benchmark_identity_mismatch"]
    assert report["stages"]["calculation"]["state"] == "not_run"


def test_current_source_history_mismatch_is_not_repaired(prepared, monkeypatch):
    config, payload, _ = prepared
    payload["sue_history"][0]["eps_actual"] = "999"
    capture_stub(monkeypatch, payload)
    report = pilot.run_pilot(config, connect=lambda: None)
    assert report["outcome"] == "calculation_failed"
    assert report["reason_codes"] == ["sue_use_snapshot_dependencies"]
    assert payload["sue_history"][0]["eps_actual"] == "999"


def test_unexpected_source_failure_message_is_not_shared(prepared, monkeypatch):
    config, _, _ = prepared
    def fail(*args, **kwargs):
        raise RuntimeError("password=SECRET_PRIVATE_DATABASE")
    monkeypatch.setattr(pilot, "capture_month", fail)
    report = pilot.run_pilot(config, connect=lambda: None)
    assert report["reason_codes"] == ["pilot_snapshot_failed"]
    assert "SECRET_PRIVATE_DATABASE" not in json.dumps(report)


def arguments(config, output):
    return ["--period", config.period, "--asof", config.expected_asof,
            "--evidence-root", str(config.evidence_root), "--manifest-sha256", config.manifest_sha256,
            "--evidence-cutoff", config.evidence_cutoff, "--source-revision", config.source_revision,
            "--selection-event", config.selection_event, "--vintage-id", config.vintage_id,
            "--expected-consumer-contract", config.expected_consumer_contract,
            "--declared-input-kind", config.declared_input_kind, "--snapshot-cutoff-mode", config.cutoff_mode,
            "--max-scope", "1000", "--max-rows", "100000", "--max-bytes", str(32 * 1024 * 1024),
            "--max-seconds", "30", "--connection-env", "UNAVAILABLE_PILOT_DSN", "--output", str(output)]


def test_public_cli_missing_evidence_writes_only_new_private_report(prepared, tmp_path, capsys, monkeypatch):
    config, _, _ = prepared
    tmp_path.chmod(0o700)
    output = tmp_path / "report.json"
    config = replace(config, manifest_sha256="0" * 64, declared_input_kind="retained")
    monkeypatch.setattr(cli, "_connection_factory", lambda *a: lambda: pytest.fail("credential lookup"))
    assert cli.main(arguments(config, output)) == 2
    report = json.loads(output.read_text())
    assert report["outcome"] == "not_run_missing_or_invalid_evidence"
    assert output.stat().st_mode & 0o777 == 0o600
    first = output.read_bytes()
    assert cli.main(arguments(config, output)) == 2 and output.read_bytes() == first
    stdout = capsys.readouterr().out
    assert str(config.evidence_root) not in stdout and SELECTION not in stdout
    assert "synthetic_validation_only" not in stdout


def test_connection_transport_can_be_explicit_without_editing_dsn(monkeypatch):
    import psycopg2
    monkeypatch.setenv("PILOT_TEST_DSN", "host=127.0.0.1 port=15432 dbname=fixture user=fixture password=fake")
    connections = []
    def connect(**kwargs):
        connections.append(kwargs)
        return SimpleNamespace(info=SimpleNamespace(host="127.0.0.1", port=15432, dbname="fixture", user="fixture",
                               dsn_parameters={"sslmode": "require"}, ssl_in_use=True), close=lambda: None)
    monkeypatch.setattr(psycopg2, "connect", connect)
    factory = cli._connection_factory("PILOT_TEST_DSN", "require")
    assert not connections
    factory()
    assert connections[0]["sslmode"] == "require" and connections[0]["connect_timeout"] == 5
    assert "statement_timeout=" in connections[0]["options"]
    assert "lock_timeout=" in connections[0]["options"]
    assert "idle_in_transaction_session_timeout=" in connections[0]["options"]
    assert "search_path=pg_catalog,public,pg_temp" in connections[0]["options"]
    assert factory.pilot_verification["target_binding"] == "verified_connection_parameters"
    monkeypatch.setenv("PILOT_TEST_DSN", "host=127.0.0.1 port=15432 dbname=fixture user=fixture password=fake sslmode=verify-full")
    with pytest.raises(Invalid, match="pilot_transport_conflict"):
        cli._connection_factory("PILOT_TEST_DSN", "require")()
    assert len(connections) == 1


def test_scheduled_production_resolution_stays_disabled():
    with pytest.raises(Invalid, match="sue_use_production_resolution_unavailable"):
        production_resolver()


@pytest.mark.parametrize("redirect", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"])
def test_inherited_redirect_refuses_after_qualification_without_leaking_values(prepared, monkeypatch, redirect):
    import psycopg2
    config, payload, _ = prepared
    capture_stub(monkeypatch, payload)
    monkeypatch.setenv(redirect, "SECRET_REDIRECT_VALUE")
    monkeypatch.setattr(psycopg2, "connect", lambda **kw: pytest.fail("redirect reached database connection"))
    factory = cli._connection_factory("UNAVAILABLE_PILOT_DSN", "require")
    report = pilot.run_pilot(config, connect=factory)
    assert report["stages"]["qualification"]["state"] == "passed"
    assert report["outcome"] == "snapshot_failed"
    assert report["reason_codes"] == ["pilot_inherited_connection_redirect"]
    assert report["stages"]["calculation"]["state"] == "not_run"
    assert "SECRET_REDIRECT_VALUE" not in json.dumps(report)
    assert factory.pilot_verification["target_binding"] == "not_connected"


@pytest.mark.postgres
def test_complete_pilot_uses_real_readonly_capture_without_database_writes(database, tmp_path):
    from datetime import datetime, timezone
    from test_monthly_producer_postgres import seed, legacy_state
    from test_publication_postgres import counts
    seed(database)
    root = tmp_path / "synthetic-evidence"
    root.mkdir(mode=0o700)
    manifest = publish_files(root, database.sue_evidence)
    config = pilot.PilotConfig(
        period="2020-09", expected_asof="2020-08-31", evidence_root=root,
        manifest_sha256=manifest, evidence_cutoff=datetime.now(timezone.utc).isoformat(),
        source_revision="a" * 40, selection_event=database.selection_event, vintage_id=database.vintage_id,
        expected_consumer_contract=pilot.CONSUMER_CONTRACT, declared_input_kind="synthetic_fixture",
        cutoff_mode="observed", capture_budget=CaptureBudget(max_scope=1000, max_rows=100000,
                                                              max_bytes=32 * 1024 * 1024, max_seconds=30))
    before, legacy_before = counts(database), legacy_state(database)
    report = pilot.run_pilot(config, connect=database)
    assert report["outcome"] == "synthetic_validation_only", report["reason_codes"]
    assert report["snapshot"]["full_scope_count"] == report["calculation"]["investable_rows"] == 100
    assert report["snapshot"]["research_cutoff"] == report["snapshot"]["observed_at"]
    assert report["snapshot"]["capture_checks"]["transaction_isolation"] == "repeatable read"
    assert report["calculation"]["factor_coverage"]["sue"] == {"eligible": 100, "raw_present": 100}
    assert counts(database) == before and legacy_state(database) == legacy_before
