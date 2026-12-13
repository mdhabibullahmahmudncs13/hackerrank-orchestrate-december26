"""Compare every column of the planner's output against the worked plans.

``score_samples.py`` compares the allocations and the unallocated budget.
This compares the whole row, column by column, so that a change to one
column cannot quietly break another.

Every column is compared on its content, not on the order of the rows it
contains, because the output contract does not fix an order.

Run: python3 code/compare_columns.py [case_id ...]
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

JSON_COLUMNS = (
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
)


def load_sample_rows(path=SAMPLE_OUTPUT):
    with open(path, newline="", encoding="utf-8") as fh:
        return {row["case_id"]: row for row in csv.DictReader(fh)}


def as_set(value):
    """A JSON array compared as a set of its items.

    Two rows that hold the same records in a different order are the same
    answer: the contract does not fix an order.
    """
    items = json.loads(value)
    return {json.dumps(item, sort_keys=True) for item in items}


def compare_column(column, expected, actual):
    """The differences between two values of one column."""
    if column == "rationale":
        expected = expected.strip()
        actual = actual.strip()
        return [] if expected == actual else ["rationale text differs"]
    return sorted(as_set(expected) - as_set(actual)) + \
        sorted(as_set(actual) - as_set(expected))


def main(argv):
    wanted = argv[1:]
    ds = Dataset()
    try:
        rows = load_sample_rows()
        case_ids = sorted(rows, key=lambda c: int(c.split("_")[1]))
        if wanted:
            case_ids = [c for c in case_ids if c in wanted]

        tally = {column: 0 for column in JSON_COLUMNS}
        tally["rationale"] = 0
        details = {}

        for case_id in case_ids:
            trace = ds.reset_trace(case_id)
            plan = plan_case(ds, case_id, trace)
            expected = rows[case_id]
            for column in JSON_COLUMNS + ("rationale",):
                problems = compare_column(column, expected[column],
                                          plan[column])
                if not problems:
                    tally[column] += 1
                else:
                    details.setdefault(column, []).append((case_id, problems))

        total = len(case_ids)
        print("Column match against %d worked plans:" % total)
        for column in JSON_COLUMNS + ("rationale",):
            print("  %-32s %2d/%d" % (column, tally[column], total))
        print()

        for column, entries in details.items():
            print("%s:" % column)
            for case_id, problems in entries:
                print("  %s" % case_id)
                for problem in problems[:6]:
                    print("      %s" % (problem[:300],))
                if len(problems) > 6:
                    print("      ... and %d more" % (len(problems) - 6))
            print()
        return 0
    finally:
        ds.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
