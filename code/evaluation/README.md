# The evaluator

`main.py` checks the plans in `output.csv` against the raw records. It does
not take the planner's word for anything: for every case it re-derives the
numbers from the dataset and then holds the plan against the result.

## Running it

```bash
python3 code/planner.py            # writes output.csv at the repository root
python3 code/evaluation/main.py    # writes evaluation.md, usage_report.md, traces/
```

The evaluator reads `output.csv` and the dataset, writes one verdict per
scored `case_id` to `evaluation/evaluation.md`, writes the run's model usage
to `evaluation/usage_report.md`, and saves one trace per case under
`code/traces/`.

Nothing in the evaluator calls a model. It uses the Python standard library
and the read-only accessors in `code/tools.py`.

## The checks

| # | Check | What it looks at |
| --- | --- | --- |
| 1 | Scope and cutoff | Every scope the plan names belongs to the case; every record behind it was published at or before `as_of`; every placement is an eligible scope running a campaign ad. |
| 2 | Metrics recompute | Spend, qualifying outcomes, the secondary rate, its status and the limit verdict are recomputed from the delivery rows, the outcome reports and the secondary reports, and must match what the plan wrote. |
| 3 | Cited ids exist | Every `source_id` names a record the dataset holds, was consulted while the case was being worked out, and carries a detail. |
| 4 | Budget and caps | The allocations total no more than the budget, each sits inside its scope's cap and its ad's limit, no scope is over-drawn across the ads that share it, and the unallocated amount is what is left over. |
| 5 | Funded ads pass the limit | Every funded placement has a settled secondary rate that meets the request's operator and limit. |
| 6 | Requested tests | A question that asks for a test gets a proposal with two arms, what varies, what is fixed and a decision rule; a comparison that has run is reported with both arms; a comparison the case's deliveries took part in is not left out. |
| 7 | Creative claims | A recommendation names an ad, says what would change, and either quotes the ad's own copy or cites a segment the dataset holds, with a timestamp that matches that segment's own window. |
| 8 | Contract | The row has every column, each `_json` cell is an array of objects, and the rationale is not empty. |

A case passes only when every check passes. The reason on a failure names the
check that failed and the numbers that disagree.

## Why the checks can fail

`test_evaluator.py` injects a deliberate fault into the real plans, one
fault per check, and confirms the evaluator catches each one:

```bash
python3 code/evaluation/test_evaluator.py
```

It applies seventeen faults — an allocation over budget, a wrong unallocated
amount, a scope from another case, a spend that does not recompute, a wrong
outcome count, a wrong rate, a wrong limit, an invented citation, a citation
to a record the case never read, an empty rationale, a malformed JSON cell, a
funded ad that misses the limit, a missing proposal, a one-armed proposal, a
proposal with no decision rule, a fake video segment and a wrong timestamp —
and each one has to turn a passing case into a failing one.

## Notes on two judgement calls

**A deadline for the test result is not a deadline for the decision.** Every
request carries a `decision_deadline`, but the output contract asks for
`fits_deadline` only when the request gives a deadline *for the test result*.
A decision can be made without the test having settled, so the checker looks
for a date tied to the test's own result. No request in this dataset gives
one, so `fits_deadline` is correctly absent everywhere.

**A pending rate is not a zero.** A secondary report with a NULL numerator
leaves the limit unestablished, so the placement is not funded. A report
that carries an explicit `0` is a measured zero and is treated as one.
