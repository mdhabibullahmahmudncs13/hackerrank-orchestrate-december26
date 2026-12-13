"""Fault injection: prove the evaluator actually catches bad plans.

A checker that passes every case is worthless if it cannot fail. This script
takes the real plans, breaks each of the seven checks in turn, and confirms
the evaluator notices. Each fault must produce a FAIL.

Run it with::

    python3 code/evaluation/test_evaluator.py
"""

from __future__ import annotations

import copy
import json
import os
import sys

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(CODE_DIR)

if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

from evaluation.main import (  # noqa: E402
    VERDICT_FAIL,
    VERDICT_PASS,
    evaluate_case,
    read_output,
)
from tools import Dataset  # noqa: E402


def _cell(row, column):
    """The parsed contents of one JSON cell."""
    return json.loads(row[column])


def _write(row, column, value):
    """Put a value back into one JSON cell."""
    row[column] = json.dumps(value, separators=(",", ":"))


def fault_budget(row):
    """Ask for more money than the budget holds."""
    allocations = _cell(row, "allocations_json")
    if not allocations:
        return False
    allocations[0]["allocation_usd"] = float(allocations[0]["allocation_usd"]) + 1000
    _write(row, "allocations_json", allocations)
    return True


def fault_unallocated(row):
    """Claim more money is left over than really is."""
    row["unallocated_budget_usd"] = str(float(row["unallocated_budget_usd"] or 0) + 500)
    return True


def fault_scope(row):
    """Name a scope that is not the case's."""
    metrics = _cell(row, "decision_metrics_json")
    if not metrics:
        return False
    metrics[0]["scope"]["scope_id"] = "scope_999999"
    _write(row, "decision_metrics_json", metrics)
    return True


def fault_metric(row):
    """Change a spend figure so it no longer matches the delivery rows."""
    metrics = _cell(row, "decision_metrics_json")
    if not metrics:
        return False
    metrics[0]["spend_usd"] = float(metrics[0].get("spend_usd") or 0) + 42.5
    _write(row, "decision_metrics_json", metrics)
    return True


def fault_outcomes(row):
    """Change a qualifying-outcome count."""
    metrics = _cell(row, "decision_metrics_json")
    if not metrics:
        return False
    metrics[0]["qualifying_outcomes"] = int(
        metrics[0].get("qualifying_outcomes") or 0) + 7
    _write(row, "decision_metrics_json", metrics)
    return True


def fault_rate(row):
    """Change a secondary rate so it no longer matches its counts."""
    metrics = _cell(row, "decision_metrics_json")
    if not metrics:
        return False
    metrics[0]["secondary"]["value"] = 0.01
    _write(row, "decision_metrics_json", metrics)
    return True


def fault_limit(row):
    """Change the limit the plan holds itself to."""
    metrics = _cell(row, "decision_metrics_json")
    if not metrics:
        return False
    metrics[0]["secondary"]["limit"] = 999
    _write(row, "decision_metrics_json", metrics)
    return True


def fault_cited_id(row):
    """Cite a record that does not exist."""
    refs = _cell(row, "evidence_refs_json")
    refs.append({"source_id": "outcome-report_999999", "detail": "invented"})
    _write(row, "evidence_refs_json", refs)
    return True


def fault_unconsulted_id(row):
    """Cite a real record the case never read."""
    refs = _cell(row, "evidence_refs_json")
    for candidate in ("delivery_999999", "ad_999999", "scope_999999"):
        refs.append({"source_id": candidate, "detail": "invented"})
        _write(row, "evidence_refs_json", refs)
        return True
    return False


def fault_empty_rationale(row):
    """Leave the rationale empty."""
    row["rationale"] = ""
    return True


def fault_bad_json(row):
    """Write something that is not JSON into a cell."""
    row["comparisons_json"] = "{not json"
    return True


def fault_funded_failing(row):
    """Fund a placement whose rate misses the limit."""
    metrics = _cell(row, "decision_metrics_json")
    allocations = _cell(row, "allocations_json")
    if not metrics or not allocations:
        return False
    target = allocations[0]
    for metric in metrics:
        if (metric.get("ad_variant_id") == target.get("ad_variant_id")
                and metric["scope"]["scope_id"] == target["scope"]["scope_id"]):
            metric["secondary"]["meets_limit"] = False
            _write(row, "decision_metrics_json", metrics)
            return True
    return False


def fault_drop_proposal(row):
    """Remove the proposed test the question asked for."""
    comparisons = _cell(row, "comparisons_json")
    kept = [c for c in comparisons if c.get("status") != "proposed"]
    if len(kept) == len(comparisons):
        return False
    _write(row, "comparisons_json", kept)
    return True


def fault_proposal_arms(row):
    """Give the proposed test one arm instead of two."""
    comparisons = _cell(row, "comparisons_json")
    changed = False
    for entry in comparisons:
        if entry.get("status") == "proposed" and len(entry.get("arms") or []) > 1:
            entry["arms"] = entry["arms"][:1]
            changed = True
    if changed:
        _write(row, "comparisons_json", comparisons)
    return changed


def fault_proposal_no_rule(row):
    """Strip the decision rule from the proposed test."""
    comparisons = _cell(row, "comparisons_json")
    changed = False
    for entry in comparisons:
        if entry.get("status") == "proposed" and entry.get("decision_rule"):
            entry["decision_rule"] = ""
            changed = True
    if changed:
        _write(row, "comparisons_json", comparisons)
    return changed


def fault_fake_creative(row):
    """Invent a video segment the dataset does not hold."""
    entries = _cell(row, "creative_recommendations_json")
    if not entries:
        return False
    entries[0]["source_id"] = "video-segment_999999"
    _write(row, "creative_recommendations_json", entries)
    return True


def fault_fake_timestamp(row):
    """Give a timestamp that does not match the segment."""
    entries = _cell(row, "creative_recommendations_json")
    if not entries or not entries[0].get("reference"):
        return False
    entries[0]["reference"] = "09:99–09:99"
    _write(row, "creative_recommendations_json", entries)
    return True


FAULTS = [
    ("spend exceeds the budget", fault_budget),
    ("unallocated amount is wrong", fault_unallocated),
    ("scope is not the case's", fault_scope),
    ("spend does not recompute", fault_metric),
    ("outcome count does not recompute", fault_outcomes),
    ("secondary rate does not recompute", fault_rate),
    ("limit is not the request's", fault_limit),
    ("cited id does not exist", fault_cited_id),
    ("cited id was never consulted", fault_unconsulted_id),
    ("rationale is empty", fault_empty_rationale),
    ("cell is not JSON", fault_bad_json),
    ("a funded ad fails the limit", fault_funded_failing),
    ("requested test is missing", fault_drop_proposal),
    ("proposed test has one arm", fault_proposal_arms),
    ("proposed test has no decision rule", fault_proposal_no_rule),
    ("creative cites a fake segment", fault_fake_creative),
    ("creative timestamp is wrong", fault_fake_timestamp),
]


def main():
    rows = read_output()
    ds = Dataset()
    failures = []
    try:
        # A clean plan must pass, or the rest of the test proves nothing.
        clean_case = sorted(rows)[0]
        verdict, reason = evaluate_case(ds, clean_case, rows[clean_case], None)
        if verdict != VERDICT_PASS:
            failures.append("the clean plan for %s did not pass: %s"
                            % (clean_case, reason))

        # Each fault is applied to every case it can be applied to, and the
        # evaluator must call the result a failure.
        for name, fault in FAULTS:
            applied = 0
            caught = 0
            for case_id in sorted(rows):
                broken = copy.deepcopy(rows[case_id])
                if not fault(broken):
                    continue
                applied += 1
                verdict, reason = evaluate_case(ds, case_id, broken, None)
                if verdict == VERDICT_FAIL:
                    caught += 1
                if applied >= 40:
                    break
            if applied == 0:
                failures.append("the fault %r could not be applied to any case"
                                % name)
                continue
            if caught < applied:
                failures.append(
                    "the fault %r was caught in %d of %d cases"
                    % (name, caught, applied))
            print("%-40s applied %3d, caught %3d" % (name, applied, caught))
    finally:
        ds.close()

    if failures:
        print("\nFAILED:")
        for line in failures:
            print("  - %s" % line)
        return 1
    print("\nevery fault was caught")
    return 0


if __name__ == "__main__":
    sys.exit(main())
