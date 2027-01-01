"""Verify a local canary report before any workflow artifact or issue publication."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

from scripts.run_live_canary import DEFAULT_SCHEMA, _read_json, _write_report, fallback_dependency_matrix, load_report_validator
from src.services.compatibility import build_canary_report, render_issue_diagnostics, validate_official_report


def prepare_publication(
    path: Path,
    *,
    expected_commit: str,
    expected_trigger: str,
    canary_outcome: str,
    now: datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    """Verify exact official evidence; replace invalid/stale bytes with a safe failure."""
    now = now or datetime.now(timezone.utc)
    validator = load_report_validator(DEFAULT_SCHEMA)
    try:
        report = _read_json(path, private_report=True)
        validator.validate(report)
        validate_official_report(report, expected_commit=expected_commit, expected_trigger=expected_trigger,
                                 expected_outcome=canary_outcome, now=now)
        # An official workflow step must have actually finished, even if failed.
        if canary_outcome not in ("success", "failure"):
            raise ValueError("Canary did not finish")
    except Exception as error:
        report = build_canary_report(
            matrix=fallback_dependency_matrix(), repository_commit=expected_commit, trigger=expected_trigger,
            status="failed", failure_stage="publication", failure_error=error,
            failure_code="REPORT_UNAVAILABLE" if not path.exists() else "REPORT_OUTCOME_MISMATCH",
            generated_at=now,
        )
        validator.validate(report)
        validate_official_report(report)
        _write_report(path, report)
        return report, False
    # Re-publish verified canonical bytes from the snapshot, which also ensures
    # an ordinary private report instead of following an unverified symlink.
    _write_report(path, report)
    return report, True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--expected-trigger", required=True)
    parser.add_argument("--canary-outcome", required=True)
    args = parser.parse_args(argv)
    try:
        report, valid = prepare_publication(args.report, expected_commit=args.expected_commit,
                                            expected_trigger=args.expected_trigger, canary_outcome=args.canary_outcome)
        # Only these two public diagnostics flow to the issue step. Single-line
        # JSON encoding prevents values from injecting additional GitHub outputs.
        state = json.dumps({"status": report["status"], "body": render_issue_diagnostics(report)}, ensure_ascii=True)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as handle:
            handle.write(f"valid={'true' if valid else 'false'}\n")
            handle.write(f"state={state}\n")
    except Exception:
        print("Canary publication verification failed; no report may be uploaded", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
