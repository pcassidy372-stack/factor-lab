"""One explicit read-only monthly input pilot; never acquire, apply or publish."""
from __future__ import annotations

import argparse
import json
import os
import re

from factorlab.monthly_input_pilot import PilotConfig, run_pilot
from factorlab.monthly_snapshot import CaptureBudget
from factorlab.sue_plan import Invalid, require
from factorlab.sue_store import safe_path, private_root, write_json


def _connection_factory(name, sslmode=None):
    """Credential lookup is deferred until the already-qualified capture calls us."""
    def connect():
        require(not any(os.environ.get(key) for key in
                        ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")),
                "pilot_inherited_connection_redirect")
        import psycopg2
        from psycopg2.extensions import parse_dsn
        try:
            cfg = parse_dsn(os.environ[name])
        except (KeyError, ValueError, psycopg2.Error):
            raise Invalid("pilot_connection_configuration_unavailable") from None
        require(set(cfg) <= {"host", "port", "dbname", "user", "password", "sslmode",
                             "sslrootcert", "sslcert", "sslkey"}, "pilot_connection_option_unsupported")
        require(all(cfg.get(key) for key in ("host", "port", "dbname", "user", "password")),
                "pilot_explicit_connection_required")
        if sslmode is not None:
            require(not cfg.get("sslmode") or cfg["sslmode"] == sslmode, "pilot_transport_conflict")
            cfg["sslmode"] = sslmode
        require(bool(cfg.get("sslmode")), "pilot_explicit_transport_required")
        require(cfg["sslmode"] in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"),
                "pilot_explicit_transport_required")
        require("," not in cfg["host"] and "," not in cfg["port"], "pilot_single_connection_target_required")
        cx = psycopg2.connect(
            **cfg, connect_timeout=5, application_name="factorlab_monthly_input_pilot",
            options="-c statement_timeout=15000 -c lock_timeout=2000 -c idle_in_transaction_session_timeout=30000 -c default_transaction_read_only=on -c search_path=pg_catalog,public,pg_temp")
        try:
            info = cx.info
            require(info.host == cfg["host"] and str(info.port) == cfg["port"] and
                    info.dbname == cfg["dbname"] and info.user == cfg["user"], "pilot_target_changed")
            require(info.dsn_parameters.get("sslmode") == cfg["sslmode"], "pilot_transport_changed")
            require(cfg["sslmode"] not in ("require", "verify-ca", "verify-full") or info.ssl_in_use,
                    "pilot_tls_required")
            connect.pilot_verification = {"target_binding": "verified_connection_parameters",
                                          "ssl_in_use": bool(info.ssl_in_use)}
            return cx
        except BaseException:
            cx.close()
            raise
    connect.pilot_verification = {"target_binding": "not_connected"}
    return connect


def main(argv=None, *, connect=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", required=True)
    parser.add_argument("--asof", required=True)
    parser.add_argument("--evidence-root", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--evidence-cutoff", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--selection-event", required=True)
    parser.add_argument("--vintage-id", required=True)
    parser.add_argument("--expected-consumer-contract", required=True)
    parser.add_argument("--declared-input-kind", choices=("retained", "synthetic_fixture"), required=True)
    parser.add_argument("--snapshot-cutoff-mode", choices=("observed",), required=True)
    parser.add_argument("--max-scope", type=int, required=True)
    parser.add_argument("--max-rows", type=int, required=True)
    parser.add_argument("--max-bytes", type=int, required=True)
    parser.add_argument("--max-seconds", type=int, required=True)
    parser.add_argument("--connection-env", required=True)
    parser.add_argument("--sslmode", choices=("disable", "allow", "prefer", "require", "verify-ca", "verify-full"))
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        require(re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", args.connection_env), "pilot_connection_name_invalid")
        output = safe_path(args.output)
        private_root(output.parent)
        require(not output.exists(), "pilot_output_already_exists")
        config = PilotConfig(
            period=args.period, expected_asof=args.asof, evidence_root=args.evidence_root,
            manifest_sha256=args.manifest_sha256, evidence_cutoff=args.evidence_cutoff,
            source_revision=args.source_revision, selection_event=args.selection_event,
            vintage_id=args.vintage_id, expected_consumer_contract=args.expected_consumer_contract,
            declared_input_kind=args.declared_input_kind, cutoff_mode=args.snapshot_cutoff_mode,
            capture_budget=CaptureBudget(max_scope=args.max_scope, max_rows=args.max_rows,
                                         max_bytes=args.max_bytes, max_seconds=args.max_seconds))
        report = run_pilot(config, connect=connect if connect is not None else _connection_factory(args.connection_env, args.sslmode))
        write_json(output, report)
        # The report contains safe code manifests/counts, but stdout remains a
        # minimal stage summary without any input paths, IDs, hashes or values.
        print(json.dumps({"scope": report["scope"], "outcome": report["outcome"],
                          "reason_codes": report["reason_codes"], "stages": report["stages"]}, sort_keys=True))
        return 0 if report["stages"]["calculation"]["state"] == "passed" else 2
    except (Invalid, OSError, ValueError, TypeError, KeyError):
        print(json.dumps({"scope": "monthly_input_pilot", "outcome": "invalid_request",
                          "reason_codes": ["pilot_request_or_output_invalid"]}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
