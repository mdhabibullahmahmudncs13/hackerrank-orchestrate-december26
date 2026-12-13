"""Score the planner against the 37 worked sample plans.

This compares two things against ``dataset/sample_output.csv``:

* the **allocations**: which ad in which scope received how much, and
* the **unallocated budget**: the money left after the rollout.

A worked plan is compared on the content of its allocations, not on the order
they happen to be listed in. The order is reported separately, because the
output contract does not fix it.

Every mismatch is listed. Nothing is hidden and nothing is patched: a
mismatch means the planner needs to change.

Run: python3 code/score_samples.py
"""

from __future__ import annotations

import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from planner import plan_case  # noqa: E402
from tools import Dataset  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_OUTPUT = os.path.join(REPO_ROOT, "dataset", "sample_output.csv")


def load_sample_rows(path=SAMPLE_OUTPUT):
    with open(path, newline="", encoding="utf-8") as fh:
        return {row["case_id"]: row for row in csv.DictReader(fh)}


def allocation_set(allocations_json):
    """The allocations as a comparable set of (ad, scope, amount) tuples."""
    allocations = json.loads(allocations_json)
    return {(a["ad_variant_id"], a["scope"]["scope_id"],
             round(float(a["allocation_usd"]), 6)) for a in allocations}


def allocation_order(allocations_json):
    """The allocations in the order they are listed."""
    allocations = json.loads(allocations_json)
    return [(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations]


def compare_case(case_id, expected_row, plan):
    """Compare one plan against its worked plan. Returns a list of problems."""
    problems = []

    expected = allocation_set(expected_row["allocations_json"])
    actual = allocation_set(plan["allocations_json"])
    if expected != actual:
        only_expected = sorted(expected - actual)
        only_actual = sorted(actual - expected)
        for ad, scope, amount in only_expected:
            problems.append(
                "allocations: worked plan funds %s in %s at %s, planner does not"
                % (ad, scope, amount))
        for ad, scope, amount in only_actual:
            problems.append(
                "allocations: planner funds %s in %s at %s, worked plan does not"
                % (ad, scope, amount))

    expected_unallocated = round(float(expected_row["unallocated_budget_usd"]), 6)
    actual_unallocated = round(float(plan["unallocated_budget_usd"]), 6)
    if expected_unallocated != actual_unallocated:
        problems.append(
            "unallocated_budget_usd: worked plan %s, planner %s"
            % (expected_unallocated, actual_unallocated))

    # The order of the rows is reported separately: it is not part of the
    # output contract, but a difference is worth seeing.
    expected_order = allocation_order(expected_row["allocations_json"])
    actual_order = allocation_order(plan["allocations_json"])
    if expected_order != actual_order:
        problems.append("__order__")

    return problems


def main():
    ds = Dataset()
    try:
        rows = load_sample_rows()
        case_ids = sorted(rows, key=lambda c: int(c.split("_")[1]))

        total = 0
        exact = 0
        same_set = 0
        order_only = []
        mismatches = []

        for case_id in case_ids:
            total += 1
            trace = ds.reset_trace(case_id)
            plan = plan_case(ds, case_id, trace)

            problems = compare_case(case_id, rows[case_id], plan)
            order_problem = None
            real_problems = []
            for problem in problems:
                if problem == "__order__":
                    order_problem = problem
                else:
                    real_problems.append(problem)

            if not real_problems:
                same_set += 1
                if order_problem is None:
                    exact += 1
                else:
                    order_only.append((case_id,
                                       allocation_order(plan["allocations_json"])))
            else:
                mismatches.append((case_id, real_problems))

        print("Sample scoring: %d worked plans" % total)
        print("  exact match (allocations, amounts, order and unallocated): %d" % exact)
        print("  same allocations and amounts, different order:            %d" % len(order_only))
        print("  allocation or budget mismatch:                           %d" % len(mismatches))
        print()

        if order_only:
            print("Order-only differences (the output contract does not fix order):")
            for case_id, actual_order in order_only:
                expected_order = allocation_order(rows[case_id]["allocations_json"])
                print("  %s" % case_id)
                print("      worked plan: %s" % (expected_order,))
                print("      planner    : %s" % (actual_order,))
            print()

        if mismatches:
            print("Mismatches:")
            for entry in mismatches:
                case_id, problems = entry
                print("  %s" % case_id)
                for problem in problems:
                    print("      %s" % problem)
            print()

        if exact == total:
            print("all samples match")
            return 0
        if not mismatches:
            print("all samples match on allocations and unallocated budget")
            return 0
        print("%d of %d samples mismatch" % (len(mismatches), total))
        return 1
    finally:
        ds.close()


if __name__ == "__main__":
    sys.exit(main())
