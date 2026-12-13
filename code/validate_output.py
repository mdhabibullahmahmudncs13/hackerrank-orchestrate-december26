"""Independent contract check on the generated ``output.csv``.

This reads the file as bytes and as parsed records and holds it against the
output contract. It is deliberately separate from the evaluator: the
evaluator asks whether a plan is right, and this asks whether the file is
well formed. Nothing here trusts the planner.

It checks:

* the header matches the contract exactly, in order;
* there is one data record per scored request, and every ``case_id`` appears
  exactly once;
* every ``_json`` cell is valid JSON, an array, compact, and on one line;
* the file is UTF-8 with LF endings and no carriage returns;
* the money adds up: allocations plus unallocated equals the budget.

Run it with::

    python3 code/validate_output.py
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(CODE_DIR)

if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

from tools import Dataset  # noqa: E402

OUTPUT_CSV = os.path.join(REPO_ROOT, "output.csv")
REQUESTS_CSV = os.path.join(REPO_ROOT, "dataset", "marketing_requests.csv")

EXPECTED_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLUMNS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]


def check_header(rows):
    """The header must match the contract exactly, in order."""
    problems = []
    if not rows:
        return ["the file has no header"]
    if list(rows[0].keys()) != EXPECTED_HEADER:
        problems.append("the header is %s, not %s"
                        % (list(rows[0].keys()), EXPECTED_HEADER))
    return problems


def check_case_ids(rows):
    """Every scored case appears exactly once, and nothing else appears."""
    problems = []
    with open(REQUESTS_CSV, newline="", encoding="utf-8") as fh:
        wanted = [r["case_id"] for r in csv.DictReader(fh)]

    seen = {}
    for row in rows:
        case_id = row.get("case_id")
        seen[case_id] = seen.get(case_id, 0) + 1

    for case_id, count in sorted(seen.items()):
        if count > 1:
            problems.append("%s appears %d times" % (case_id, count))
    for case_id in wanted:
        if case_id not in seen:
            problems.append("%s is missing" % case_id)
    for case_id in sorted(seen):
        if case_id not in wanted:
            problems.append("%s is not a scored case" % case_id)
    if len(rows) != len(wanted):
        problems.append("the file holds %d records but there are %d scored "
                        "requests" % (len(rows), len(wanted)))
    return problems


def check_json_cells(rows, raw_text):
    """Every ``_json`` cell is a compact, single-line JSON array of objects."""
    problems = []
    for row in rows:
        case_id = row.get("case_id")
        for column in JSON_COLUMNS:
            text = row.get(column)
            if text is None:
                problems.append("%s: %s is missing" % (case_id, column))
                continue
            if text.strip() == "":
                problems.append("%s: %s is empty where the contract asks "
                                "for []" % (case_id, column))
                continue
            try:
                value = json.loads(text)
            except ValueError as exc:
                problems.append("%s: %s is not valid JSON (%s)"
                                % (case_id, column, exc))
                continue
            if not isinstance(value, list):
                problems.append("%s: %s is not a JSON array" % (case_id, column))
                continue
            for item in value:
                if not isinstance(item, dict):
                    problems.append("%s: %s holds an item that is not an "
                                    "object" % (case_id, column))
                    break
            # Compact: no spaces outside the strings.
            if " " in text.replace("\\ ", ""):
                stripped = text
                in_string = False
                escape = False
                outside = []
                for char in stripped:
                    if escape:
                        escape = False
                        continue
                    if char == "\\":
                        escape = True
                        continue
                    if char == '"':
                        in_string = not in_string
                        continue
                    if not in_string and char == " ":
                        outside.append(char)
                if outside:
                    problems.append("%s: %s is not compact (%d spaces outside "
                                    "strings)" % (case_id, column,
                                                  len(outside)))
            if "\n" in text or "\r" in text:
                problems.append("%s: %s spans more than one line"
                                % (case_id, column))
    return problems


def check_encoding(raw):
    """The file is UTF-8 and uses LF endings only."""
    problems = []
    if b"\r" in raw:
        problems.append("the file holds %d carriage returns; the contract "
                        "asks for LF endings" % raw.count(b"\r"))
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        problems.append("the file is not valid UTF-8 (%s)" % exc)
    if raw and not raw.endswith(b"\n"):
        problems.append("the file does not end with a newline")
    return problems


def check_budget(rows):
    """Allocations plus the unallocated amount equal the budget."""
    problems = []
    with open(REQUESTS_CSV, newline="", encoding="utf-8") as fh:
        budgets = {r["case_id"]: r["budget_usd"]
                   for r in csv.DictReader(fh)}
    for row in rows:
        case_id = row.get("case_id")
        budget = budgets.get(case_id)
        if budget is None:
            continue
        try:
            allocations = json.loads(row.get("allocations_json") or "[]")
        except ValueError:
            continue  # already reported by the JSON check
        total = 0.0
        for allocation in allocations:
            try:
                total += float(allocation.get("allocation_usd"))
            except (TypeError, ValueError):
                problems.append("%s: an allocation has no usable amount"
                                % case_id)
                break
        try:
            unallocated = float(row.get("unallocated_budget_usd"))
        except (TypeError, ValueError):
            problems.append("%s: the unallocated amount is not a number"
                            % case_id)
            continue
        if abs(total + unallocated - float(budget)) > 0.005:
            problems.append("%s: %s allocated plus %s unallocated does not "
                            "equal the budget of %s"
                            % (case_id, total, unallocated, budget))
    return problems


def main():
    if not os.path.exists(OUTPUT_CSV):
        sys.stderr.write("no output.csv at %s\n" % OUTPUT_CSV)
        return 2

    with open(OUTPUT_CSV, "rb") as fh:
        raw = fh.read()

    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))

    problems = []
    problems += check_header(rows)
    problems += check_case_ids(rows)
    problems += check_json_cells(rows, raw)
    problems += check_encoding(raw)
    problems += check_budget(rows)

    print("output.csv: %d records, %d bytes" % (len(rows), len(raw)))
    print("header: %s" % ("exact" if not check_header(rows) else "WRONG"))
    print("case ids: %s" % ("each scored case exactly once"
                             if not check_case_ids(rows) else "WRONG"))
    print("json cells: %s" % ("all valid, compact, single-line"
                              if not check_json_cells(rows, raw) else "WRONG"))
    print("encoding: %s" % ("UTF-8, LF endings"
                             if not check_encoding(raw) else "WRONG"))
    print("budget: %s" % ("allocations plus unallocated equal the budget"
                          if not check_budget(rows) else "WRONG"))

    if problems:
        print("\n%d problem(s):" % len(problems))
        for line in problems[:60]:
            print("  - %s" % line)
        if len(problems) > 60:
            print("  ... and %d more" % (len(problems) - 60))
        return 1

    print("\noutput.csv satisfies the output contract")
    return 0


if __name__ == "__main__":
    sys.exit(main())
