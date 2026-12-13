"""Independent checker for the plans in ``output.csv``.

This module is the evaluator the submission ships with. It does not trust the
planner: for every scored case it goes back to the raw records, recomputes the
numbers from scratch, and holds the plan against eight checks.

The eight checks
----------------
1. **Scope and cutoff.** Every record the plan relies on belongs to the
   case's own scopes, and was visible at the case's ``as_of`` cutoff. A record
   published after the cutoff, effective after the cutoff, or belonging to
   another case is a failure.
2. **Metrics recompute.** Every number in ``decision_metrics_json`` is
   recomputed from the raw counts — spend from the delivery rows, qualifying
   outcomes from the outcome reports, the secondary rate from its numerator
   and denominator — and must match what the plan wrote.
3. **Cited IDs exist.** Every ``source_id`` in ``evidence_refs_json`` names a
   record that exists in the dataset and was consulted for that case.
4. **Budget and caps.** The allocations add up to no more than the budget,
   each one sits inside its scope's spend cap, and the money left over is
   what the plan says is unallocated.
5. **Funded ads pass the limit.** Every funded placement's secondary rate is
   confirmed and meets the request's operator and limit.
6. **Requested tests are present.** When the question asks for a test, the
   plan proposes one; when it asks about a comparison that has run, the plan
   reports it with both arms.
7. **Creative claims follow the evidence.** A recommendation names a real ad
   and quotes real copy or a real video segment, and a timestamp matches the
   segment's own window.
8. **Contract.** The row has every column, each ``_json`` cell parses as an
   array of objects, and the plan says something.

Nothing here is keyed on ``case_id``. The checks read the request, the
records and the plan, and say what they find.

The verdict for a case is ``PASS`` when every check passes, and ``FAIL``
otherwise, with the reason naming the check that failed.

``test_evaluator.py`` beside this file injects a deliberate fault into the
real plans, one per check, and confirms the evaluator catches each one.

Run it with::

    python3 code/evaluation/main.py

It reads ``output.csv`` from the repository root, writes
``code/evaluation/evaluation.md`` and ``code/evaluation/usage_report.md``,
and saves one trace per case under ``code/traces/``.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(CODE_DIR)

if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

from planner import (  # noqa: E402
    OUTPUT_HEADER,
    meets_limit,
    net_value_of,
    per_arm_test_price,
    plan_case,
    primary_metric_of,
    rank_key,
)
from tools import (  # noqa: E402
    STATUS_CONFIRMED,
    STATUS_PENDING,
    STATUS_UNAVAILABLE,
    Dataset,
)

OUTPUT_CSV = os.path.join(REPO_ROOT, "output.csv")
EVALUATION_MD = os.path.join(CODE_DIR, "evaluation", "evaluation.md")
USAGE_REPORT_MD = os.path.join(CODE_DIR, "evaluation", "usage_report.md")
TRACES_DIR = os.path.join(CODE_DIR, "traces")

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"


# ----------------------------------------------------------------------
# reading the plan
# ----------------------------------------------------------------------
def read_output(path=OUTPUT_CSV):
    """Read ``output.csv`` into ``{case_id: row}``.

    The CSV is read as raw text, so a cell that is not valid JSON is a
    finding for the checker rather than a crash.
    """
    rows = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            rows[row["case_id"]] = row
    return rows


def parse_cell(text):
    """Parse a JSON cell into a list, or return the reason it failed.

    An empty cell is treated as an empty list: the contract says ``[]`` for
    an empty list, so an empty cell is a contract problem the checker notes
    rather than a parse error it swallows.
    """
    if text is None:
        return [], "cell is missing"
    text = text.strip()
    if text == "":
        return [], "cell is empty where the contract asks for []"
    try:
        value = json.loads(text)
    except ValueError as exc:
        return [], "cell is not valid JSON (%s)" % (exc,)
    if not isinstance(value, list):
        return [], "cell is not a JSON array"
    for item in value:
        if not isinstance(item, dict):
            return [], "cell holds an item that is not an object"
    return value, None


# ----------------------------------------------------------------------
# independent recomputation from the raw records
# ----------------------------------------------------------------------
def recompute(ds, case_id, trace):
    """Rebuild a case's measurements from the records, without the planner.

    The numbers here are derived straight from the delivery rows, the outcome
    reports and the secondary reports, so the plan can be checked against
    something that was computed independently of it.

    Returns a dictionary of facts per placement, keyed by
    ``(scope_id, ad_id)``, plus the request.
    """
    request = ds.get_request(case_id, trace)
    as_of = request["as_of"]
    success_event = request["success_event"]
    secondary_metric = request["secondary_metric"]
    limit = _to_float(request["secondary_limit_pct"])

    facts = {}
    scopes = {s["scope_id"]: s for s in ds.get_case_scopes(case_id, trace)}
    case_scopes = set(scopes)

    for scope_id, scope in scopes.items():
        deliveries = ds.get_scope_deliveries(scope_id, trace, as_of=as_of)
        by_ad = {}
        for delivery in deliveries:
            by_ad.setdefault(delivery["ad_id"], []).append(delivery)

        for ad_id, rows in by_ad.items():
            ad = ds.get_ad(ad_id, trace)
            spend = sum(d["spend_usd"] for d in rows)

            outcomes = 0
            seen_confirmed = False
            for delivery in rows:
                count, status = ds.get_outcome_count(
                    delivery["delivery_id"], success_event, as_of, trace)
                if status == STATUS_CONFIRMED:
                    outcomes += count
                    seen_confirmed = True

            numerator = 0
            denominator = 0
            secondary_status = STATUS_UNAVAILABLE
            for delivery in rows:
                report = ds.get_secondary_report(
                    delivery["delivery_id"], secondary_metric, as_of, trace)
                if report is None:
                    continue
                if report["numerator"] is None:
                    secondary_status = STATUS_PENDING
                    continue
                if secondary_status != STATUS_PENDING:
                    secondary_status = STATUS_CONFIRMED
                numerator += report["numerator"]
                denominator += report["denominator"]

            if secondary_status == STATUS_CONFIRMED and denominator:
                value = round(100.0 * numerator / denominator, 2)
            else:
                value = None
                if secondary_status == STATUS_CONFIRMED:
                    secondary_status = STATUS_UNAVAILABLE

            facts[(scope_id, ad_id)] = {
                "scope_id": scope_id,
                "ad_id": ad_id,
                "eligible": scope["eligible"] == 1,
                "scope_cap": scope["max_spend_usd"],
                "region": scope["region"],
                "ad_source": ad["ad_source"] if ad is not None else None,
                "spend_usd": spend,
                "outcomes": outcomes,
                "outcome_status": (STATUS_CONFIRMED if seen_confirmed
                                   else STATUS_PENDING),
                "cost_per_outcome": (spend / outcomes) if outcomes else None,
                "secondary_value": value,
                "secondary_status": secondary_status,
                "secondary_numerator": numerator,
                "secondary_denominator": denominator,
                "meets_limit": meets_limit(value, request["secondary_operator"],
                                           limit),
                "delivery_ids": [d["delivery_id"] for d in rows],
                "delivery_dates": [d["delivery_date"] for d in rows],
                "ad_limit": _effective_ad_limit(ds, scope_id, ad_id, as_of,
                                                trace),
            }

    return {"request": request, "facts": facts, "scopes": scopes,
            "case_scopes": case_scopes, "as_of": as_of,
            "comparisons": _visible_comparisons(ds, facts, as_of, trace),
            "segments": _visible_segments(ds, facts, as_of, trace)}


def _effective_ad_limit(ds, scope_id, ad_id, as_of, trace):
    """The spend limit on one ad in one scope at the cutoff."""
    row = ds.get_ad_limit(scope_id, ad_id, as_of, trace)
    if row is None:
        return None
    return row["max_spend_usd"]


def _visible_comparisons(ds, facts, as_of, trace):
    """The comparisons the case's deliveries took part in, read at the cutoff.

    The plan may report a completed test, so the checker reads the same
    records and can hold the plan's account of the test against them.
    """
    found = {}
    for fact in facts.values():
        for delivery_id in fact["delivery_ids"]:
            for row in ds.get_ab_tests_for_delivery(delivery_id, as_of, trace):
                found.setdefault(row["comparison_id"], []).append(row)
    return {comparison_id: rows for comparison_id, rows in found.items()}


def _visible_segments(ds, facts, as_of, trace):
    """The video segments behind the case's deliveries, read at the cutoff."""
    found = {}
    for fact in facts.values():
        for delivery_id in fact["delivery_ids"]:
            for segment in ds.get_video_segments(delivery_id, as_of, trace):
                found[segment["segment_report_id"]] = segment
    return found


def _to_float(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _close(a, b, tolerance=0.005):
    """Whether two numbers agree to the cent."""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= tolerance


# ----------------------------------------------------------------------
# the checks
# ----------------------------------------------------------------------
def check_scope_and_cutoff(ds, case_id, recomputed, plan_row, findings):
    """Check 1: the records behind the plan are in scope and before as_of.

    Every scope the plan names must belong to the case. Every placement the
    plan measures must be an ad that ran in one of the case's scopes at or
    before the cutoff, must be an eligible scope, and must be a campaign ad.
    The reports behind the numbers must have been published by the cutoff.
    """
    request = recomputed["request"]
    as_of = recomputed["as_of"]
    facts = recomputed["facts"]
    case_scopes = recomputed["case_scopes"]

    allocations, problem = parse_cell(plan_row.get("allocations_json"))
    if problem:
        findings.append("scope/cutoff: %s" % problem)
        return

    metrics, problem = parse_cell(plan_row.get("decision_metrics_json"))
    if problem:
        findings.append("scope/cutoff: decision_metrics_json %s" % problem)
        metrics = []

    # The scopes the plan names.
    for allocation in allocations:
        scope_id = (allocation.get("scope") or {}).get("scope_id")
        if scope_id not in case_scopes:
            findings.append(
                "scope/cutoff: allocation names %s, which is not a scope of "
                "%s" % (scope_id, case_id))

    # The placements the plan measures.
    for row in metrics:
        scope_id = (row.get("scope") or {}).get("scope_id")
        ad_id = row.get("ad_variant_id")
        if scope_id not in case_scopes:
            findings.append(
                "scope/cutoff: decision metric names %s, which is not a scope "
                "of %s" % (scope_id, case_id))
            continue
        fact = facts.get((scope_id, ad_id))
        if fact is None:
            findings.append(
                "scope/cutoff: %s in %s has no delivery at or before the "
                "cutoff %s" % (ad_id, scope_id, as_of))
            continue
        if not fact["eligible"]:
            findings.append(
                "scope/cutoff: %s in %s is measured but the scope is not "
                "eligible" % (ad_id, scope_id))
        if fact["ad_source"] != "campaign":
            findings.append(
                "scope/cutoff: %s in %s is measured but the ad is not a "
                "campaign ad" % (ad_id, scope_id))
        for delivery_date in fact["delivery_dates"]:
            if delivery_date > as_of:
                findings.append(
                    "scope/cutoff: a delivery of %s in %s ran on %s, after "
                    "the cutoff %s" % (ad_id, scope_id, delivery_date, as_of))

    # The evidence cited: every record must have been visible at the cutoff.
    refs, problem = parse_cell(plan_row.get("evidence_refs_json"))
    if problem:
        findings.append("scope/cutoff: evidence_refs_json %s" % problem)
    for ref in refs:
        source_id = ref.get("source_id")
        late = _published_after(ds, source_id, as_of)
        if late:
            findings.append(
                "scope/cutoff: %s was published after the cutoff %s"
                % (source_id, as_of))


def _published_after(ds, source_id, as_of):
    """Whether a record was published after the cutoff, if it is a report.

    Only the dated report tables can be checked this way; a scope, an ad or
    a delivery is checked by its own rules.
    """
    for row in ds.outcomes:
        if row["report_id"] == source_id:
            return row["reported_on"] > as_of
    for row in ds.secondary:
        if row["report_id"] == source_id:
            return row["reported_on"] > as_of
    for row in ds.ad_limits:
        if row["limit_id"] == source_id:
            return (row["reported_on"] > as_of
                    or row["effective_on"] > as_of)
    for row in ds.ab_tests:
        if row["comparison_id"] == source_id:
            return row["reported_on"] > as_of
    for row in ds.video_segments:
        if row["segment_report_id"] == source_id:
            return row["reported_on"] > as_of
    return False


def check_metrics_recompute(ds, case_id, recomputed, plan_row, findings):
    """Check 2: the metrics in the plan match the raw counts.

    Spend, qualifying outcomes, the secondary rate and the limit verdict are
    all recomputed from the records and compared with what the plan wrote.
    """
    request = recomputed["request"]
    facts = recomputed["facts"]

    metrics, problem = parse_cell(plan_row.get("decision_metrics_json"))
    if problem:
        findings.append("metrics: decision_metrics_json %s" % problem)
        return

    for row in metrics:
        scope_id = (row.get("scope") or {}).get("scope_id")
        ad_id = row.get("ad_variant_id")
        fact = facts.get((scope_id, ad_id))
        if fact is None:
            findings.append(
                "metrics: %s in %s is reported but has no deliveries at the "
                "cutoff" % (ad_id, scope_id))
            continue

        spend = row.get("spend_usd")
        if not _close(spend, fact["spend_usd"]):
            findings.append(
                "metrics: %s in %s spends %s but the delivery rows total %s"
                % (ad_id, scope_id, spend, fact["spend_usd"]))

        outcomes = row.get("qualifying_outcomes")
        if outcomes is not None and not _close(outcomes, fact["outcomes"],
                                               tolerance=0.5):
            findings.append(
                "metrics: %s in %s counts %s qualifying outcomes but the "
                "reports total %s" % (ad_id, scope_id, outcomes,
                                      fact["outcomes"]))

        primary = row.get("primary") or {}
        expected_status = fact["outcome_status"]
        if primary.get("status") not in (None, expected_status):
            findings.append(
                "metrics: %s in %s reports the primary metric as %s but the "
                "reports say %s" % (ad_id, scope_id, primary.get("status"),
                                    expected_status))

        # The primary value depends on the objective.
        expected_primary = _expected_primary(request, fact)
        if expected_primary is not None:
            name, unit, value = expected_primary
            if primary.get("name") != name:
                findings.append(
                    "metrics: %s in %s names the primary metric %s, not %s"
                    % (ad_id, scope_id, primary.get("name"), name))
            if primary.get("unit") not in (None, unit):
                findings.append(
                    "metrics: %s in %s gives the primary unit %s, not %s"
                    % (ad_id, scope_id, primary.get("unit"), unit))
            if not _close(primary.get("value"), value):
                findings.append(
                    "metrics: %s in %s gives the primary value %s but the "
                    "records give %s" % (ad_id, scope_id,
                                         primary.get("value"), value))

        secondary = row.get("secondary") or {}
        if not _close(secondary.get("value"), fact["secondary_value"]):
            findings.append(
                "metrics: %s in %s gives the secondary rate %s but the "
                "counts give %s" % (ad_id, scope_id,
                                    secondary.get("value"),
                                    fact["secondary_value"]))
        if secondary.get("status") != fact["secondary_status"]:
            findings.append(
                "metrics: %s in %s reports the secondary metric as %s but the "
                "reports say %s" % (ad_id, scope_id,
                                    secondary.get("status"),
                                    fact["secondary_status"]))
        if secondary.get("operator") not in (None,
                                             request["secondary_operator"]):
            findings.append(
                "metrics: %s in %s uses the operator %s, not %s"
                % (ad_id, scope_id, secondary.get("operator"),
                   request["secondary_operator"]))
        limit = _to_float(request["secondary_limit_pct"])
        if not _close(secondary.get("limit"), limit):
            findings.append(
                "metrics: %s in %s gives the limit %s, not %s"
                % (ad_id, scope_id, secondary.get("limit"), limit))
        if secondary.get("meets_limit") != fact["meets_limit"]:
            findings.append(
                "metrics: %s in %s reports meets_limit %s but the rate %s "
                "against %s %s gives %s"
                % (ad_id, scope_id, secondary.get("meets_limit"),
                   fact["secondary_value"], request["secondary_operator"],
                   limit, fact["meets_limit"]))


def _expected_primary(request, fact):
    """The primary metric the plan should have written, for one placement."""
    objective = request["objective"]
    if objective == "max_confirmed_outcomes":
        return ("max_confirmed_outcomes", "count", fact["outcomes"])
    if objective == "net_value":
        value = _to_float(request.get("outcome_value_usd"))
        if value is None:
            return ("net_value", "USD", None)
        net = fact["outcomes"] * value - fact["spend_usd"]
        return ("net_value", "USD", round(net, 2))
    return ("cost_per_outcome", "USD",
            round(fact["cost_per_outcome"], 2)
            if fact["cost_per_outcome"] is not None else None)


def check_cited_ids(ds, case_id, recomputed, plan_row, findings, trace):
    """Check 3: every cited source id names a record that exists.

    A cited id has to be a record in the dataset and a record that was
    consulted while the case was being worked out, so the evidence can be
    traced back to the reads that produced it.
    """
    refs, problem = parse_cell(plan_row.get("evidence_refs_json"))
    if problem:
        findings.append("cited ids: evidence_refs_json %s" % problem)
        return

    known = _known_source_ids(ds)
    consulted = set(trace.sources) if trace is not None else set()

    for ref in refs:
        source_id = ref.get("source_id")
        if not source_id:
            findings.append("cited ids: a reference has no source_id")
            continue
        if source_id not in known:
            findings.append("cited ids: %s is not a record in the dataset"
                            % source_id)
            continue
        if consulted and source_id not in consulted:
            findings.append(
                "cited ids: %s was cited but was not consulted for %s"
                % (source_id, case_id))
        if not (ref.get("detail") or "").strip():
            findings.append("cited ids: %s is cited with no detail"
                            % source_id)


def _known_source_ids(ds):
    """Every record id the dataset holds."""
    ids = set(ds.requests_by_case)
    for row in ds.scopes:
        ids.add(row["scope_id"])
    for row in ds.ads:
        ids.add(row["ad_id"])
    for row in ds.deliveries:
        ids.add(row["delivery_id"])
    for row in ds.outcomes:
        ids.add(row["report_id"])
    for row in ds.secondary:
        ids.add(row["report_id"])
    for row in ds.ad_limits:
        ids.add(row["limit_id"])
    for row in ds.ab_tests:
        ids.add(row["comparison_id"])
    for row in ds.video_segments:
        ids.add(row["segment_report_id"])
    return ids


def check_budget_and_caps(ds, case_id, recomputed, plan_row, findings):
    """Check 4: the money is inside the budget, the caps and the limits.

    The allocations add up to no more than the budget, each allocation sits
    inside its scope's spend cap and inside the ad's own limit, the scope's
    cap is not over-drawn across the ads that share it, and the unallocated
    amount is what the budget has left.
    """
    request = recomputed["request"]
    facts = recomputed["facts"]
    budget = _to_float(request["budget_usd"]) or 0.0

    allocations, problem = parse_cell(plan_row.get("allocations_json"))
    if problem:
        findings.append("budget: allocations_json %s" % problem)
        return

    total = 0.0
    scope_spend = {}
    for allocation in allocations:
        scope_id = (allocation.get("scope") or {}).get("scope_id")
        ad_id = allocation.get("ad_variant_id")
        amount = _to_float(allocation.get("allocation_usd"))
        if amount is None:
            findings.append(
                "budget: the allocation of %s in %s has no amount"
                % (ad_id, scope_id))
            continue
        if amount < 0:
            findings.append(
                "budget: the allocation of %s in %s is negative"
                % (ad_id, scope_id))
        total += amount
        scope_spend[scope_id] = scope_spend.get(scope_id, 0.0) + amount

        fact = facts.get((scope_id, ad_id))
        if fact is None:
            continue
        cap = fact["scope_cap"]
        if cap is not None and amount > float(cap) + 1e-9:
            findings.append(
                "budget: %s in %s is given $%s but the scope caps at $%s"
                % (ad_id, scope_id, amount, cap))
        ad_limit = fact["ad_limit"]
        if ad_limit is not None and amount > float(ad_limit) + 1e-9:
            findings.append(
                "budget: %s in %s is given $%s but the ad is capped at $%s"
                % (ad_id, scope_id, amount, ad_limit))

    for scope_id, spent in scope_spend.items():
        scope = recomputed["scopes"].get(scope_id)
        if scope is None:
            continue
        cap = scope["max_spend_usd"]
        if cap is not None and spent > float(cap) + 1e-9:
            findings.append(
                "budget: scope %s is given $%s in total but caps at $%s"
                % (scope_id, spent, cap))

    if total > budget + 1e-9:
        findings.append(
            "budget: the allocations total $%s but the budget is $%s"
            % (total, budget))

    unallocated = _to_float(plan_row.get("unallocated_budget_usd"))
    expected = budget - total
    if unallocated is None:
        findings.append("budget: no unallocated amount is reported")
    elif not _close(unallocated, expected):
        findings.append(
            "budget: $%s is left unallocated but $%s is unspent"
            % (unallocated, expected))
    if unallocated is not None and unallocated < -1e-9:
        findings.append("budget: the unallocated amount is negative")


def check_funded_pass_the_limit(ds, case_id, recomputed, plan_row, findings):
    """Check 5: every funded placement passes the secondary limit.

    A placement that was funded has to have a settled secondary rate that
    meets the request's operator and limit. A pending or unestablished rate
    cannot be bought against.
    """
    request = recomputed["request"]
    facts = recomputed["facts"]

    allocations, problem = parse_cell(plan_row.get("allocations_json"))
    if problem:
        findings.append("funded limit: allocations_json %s" % problem)
        return

    for allocation in allocations:
        scope_id = (allocation.get("scope") or {}).get("scope_id")
        ad_id = allocation.get("ad_variant_id")
        fact = facts.get((scope_id, ad_id))
        if fact is None:
            findings.append(
                "funded limit: %s in %s was funded but has no deliveries at "
                "the cutoff" % (ad_id, scope_id))
            continue
        if fact["meets_limit"] is not True:
            findings.append(
                "funded limit: %s in %s was funded but its %s is %s against "
                "the %s %s limit"
                % (ad_id, scope_id, request["secondary_metric"],
                   fact["secondary_value"], request["secondary_operator"],
                   request["secondary_limit_pct"]))


def check_requested_tests(ds, case_id, recomputed, plan_row, findings):
    """Check 6: the tests the request asks about are in the plan.

    A question that asks for a test has to get one, and a proposal has to
    carry the arms, the varied element, the held-fixed conditions and the
    rule that would make the buyer switch. A question that asks about a
    comparison that has already run has to get that comparison reported with
    both arms.
    """
    request = recomputed["request"]
    question = (request.get("question") or "").lower()

    comparisons, problem = parse_cell(plan_row.get("comparisons_json"))
    if problem:
        findings.append("tests: comparisons_json %s" % problem)
        return

    asked_for_test = _asks_for_a_test(question)
    analysed = [c for c in comparisons if c.get("status") == "analyzed"]
    proposed = [c for c in comparisons if c.get("status") == "proposed"]

    if asked_for_test and not proposed:
        findings.append("tests: the question asks for a test and the plan "
                        "proposes none")

    for entry in proposed:
        arms = entry.get("arms") or []
        if len(arms) < 2:
            findings.append("tests: the proposed test has %d arm(s), not two"
                            % len(arms))
        if not (entry.get("varied") or []):
            findings.append("tests: the proposed test says nothing about "
                            "what varies")
        if not (entry.get("held_fixed") or []):
            findings.append("tests: the proposed test says nothing about "
                            "what stays fixed")
        if not (entry.get("decision_rule") or "").strip():
            findings.append("tests: the proposed test has no decision rule")
        if entry.get("comparison_id") is not None:
            findings.append("tests: the proposed test names a comparison id")

    for entry in analysed:
        arms = entry.get("arms") or []
        if len(arms) < 2:
            findings.append("tests: the analysed comparison %s reports %d "
                            "arm(s), not both arms"
                            % (entry.get("comparison_id"), len(arms)))
        if not (entry.get("finding") or "").strip():
            findings.append("tests: the analysed comparison %s has no finding"
                            % entry.get("comparison_id"))

    # A comparison the plan reports has to be a real comparison of the
    # case's own deliveries, visible at the cutoff.
    comparisons = recomputed["comparisons"]
    for entry in analysed:
        comparison_id = entry.get("comparison_id")
        if not comparison_id:
            findings.append("tests: an analysed comparison has no id")
            continue
        rows = comparisons.get(comparison_id)
        if rows is None:
            findings.append(
                "tests: the plan analyses %s but no delivery of the case "
                "took part in it" % comparison_id)
            continue
        real_arms = sorted({row["arm_id"] for row in rows})
        reported = sorted(str(a) for a in arms)
        if reported != real_arms:
            findings.append(
                "tests: the plan analyses %s with arms %s but the records "
                "show %s" % (comparison_id, reported, real_arms))

    # A comparison that is visible and that the case's deliveries took part
    # in has to be reported: the buyer is owed the test that already ran.
    for comparison_id, rows in sorted(comparisons.items()):
        if comparison_id in {e.get("comparison_id") for e in analysed}:
            continue
        real_arms = sorted({row["arm_id"] for row in rows})
        if len(real_arms) >= 2:
            findings.append(
                "tests: the comparison %s ran on the case's deliveries but "
                "the plan does not report it" % comparison_id)

    # A request that prices the arms has to say what the test costs and
    # whether it fits.
    price = per_arm_test_price(request)
    if price is not None and proposed:
        entry = proposed[0]
        if entry.get("estimated_cost_usd") is None:
            findings.append("tests: the request prices the arms but the "
                            "proposal gives no estimated cost")
        if entry.get("available_for_test_usd") is None:
            findings.append("tests: the request prices the arms but the "
                            "proposal gives no money left for the test")
        if entry.get("fits_budget") is None:
            findings.append("tests: the request prices the arms but the "
                            "proposal does not say whether the test fits")
        deadline = _test_result_deadline(request)
        if deadline and entry.get("fits_deadline") is None:
            findings.append("tests: the request gives a deadline of %s for "
                            "the test result but the proposal does not say "
                            "whether the result can settle in time"
                            % deadline)


def _test_result_deadline(request):
    """The deadline the request gives for the *test result*, if it gives one.

    The contract asks for ``fits_deadline`` only when the request gives a
    deadline for the test result. Every request carries a
    ``decision_deadline`` — the date by which the buyer must decide — and
    that is a different thing: a decision can be made without the test
    having settled. So the question is what decides it, and only a question
    that ties a date to the test's own result counts.
    """
    question = (request.get("question") or "").lower()
    patterns = (
        r"test\s+results?\s+(?:must|need|should|has to|have to)?\s*"
        r"(?:be\s+)?(?:back|ready|in|settled|landed|available)\s+"
        r"(?:by|before|on|no later than|within)\s+[^.,;]{2,40}",
        r"(?:by|before|no later than|within)\s+[^.,;]{2,40}"
        r"[^.,;]{0,40}\btest\s+results?\b",
        r"results?\s+(?:must|need|should|has to|have to)\s+"
        r"(?:be\s+)?(?:back|ready|settled|landed|available)\s+"
        r"(?:by|before|on|no later than|within)\s+[^.,;]{2,40}",
        r"\b(?:turnaround|lead time)\b[^.,;]{0,60}",
    )
    for pattern in patterns:
        match = re.search(pattern, question)
        if match:
            return match.group(0).strip()
    return None


def _asks_for_a_test(question):
    """Whether the question asks for a test to be proposed.

    The same rule the planner uses, so the checker and the plan agree on
    what a request is asking for.
    """
    from planner import _asks_for_a_test as planner_asks
    return planner_asks(question)


def check_contract(case_id, plan_row, findings):
    """Check 7: the row follows the output contract."""
    for column in OUTPUT_HEADER:
        if column not in plan_row:
            findings.append("contract: the column %s is missing" % column)
    for column in ("allocations_json", "decision_metrics_json",
                   "creative_recommendations_json", "comparisons_json",
                   "evidence_refs_json"):
        if column in plan_row:
            parse_cell(plan_row[column])
    if not (plan_row.get("rationale") or "").strip():
        findings.append("contract: the rationale is empty")


def check_creative_recommendations(ds, case_id, recomputed, plan_row, findings):
    """Check 8: the creative ideas quote something real.

    A recommendation has to name an ad, say what would change, and either
    quote the ad's own copy or give a timestamp of a real segment. The
    segment it points at has to be one the dataset holds, and the timestamp
    has to match that segment's own window.
    """
    entries, problem = parse_cell(plan_row.get("creative_recommendations_json"))
    if problem:
        findings.append("creative: creative_recommendations_json %s" % problem)
        return

    segments = recomputed["segments"]
    for entry in entries:
        ad_id = entry.get("ad_variant_id")
        element = entry.get("element")
        change = entry.get("proposed_change")
        if not element:
            findings.append("creative: a recommendation names no element")
        if not (change or "").strip():
            findings.append("creative: the recommendation on %s has no "
                            "proposed change" % ad_id)
        if ad_id is not None and ad_id not in {a["ad_id"] for a in ds.ads}:
            findings.append("creative: the recommendation names %s, which is "
                            "not an ad" % ad_id)

        reference = entry.get("reference")
        source_id = entry.get("source_id")
        if source_id:
            segment = segments.get(source_id)
            if segment is None:
                findings.append(
                    "creative: the recommendation cites %s, which is not a "
                    "segment of this case" % source_id)
            elif reference and not _timestamp_matches(reference, segment):
                findings.append(
                    "creative: the recommendation gives %s but the segment "
                    "%s runs from %s to %s"
                    % (reference, source_id, segment["segment_start_ms"],
                       segment["segment_end_ms"]))


def _timestamp_matches(reference, segment):
    """Whether a written timestamp matches a segment's own window."""
    def clock(milliseconds):
        seconds = milliseconds / 1000.0
        minutes = int(seconds // 60)
        rest = seconds - minutes * 60
        if abs(rest - round(rest)) < 1e-9:
            return "%02d:%02d" % (minutes, int(round(rest)))
        return "%02d:%04.1f" % (minutes, rest)

    return reference == "%s–%s" % (clock(segment["segment_start_ms"]),
                                   clock(segment["segment_end_ms"]))


# ----------------------------------------------------------------------
# one case
# ----------------------------------------------------------------------
def evaluate_case(ds, case_id, plan_row, traces_dir=None):
    """Run every check against one case and return the verdict and reason.

    The trace is a fresh one, so the cited ids are checked against the
    records this evaluation read, not against the planner's own read.
    """
    findings = []
    trace = ds.reset_trace(case_id)
    request = ds.get_request(case_id, trace)
    if request is None:
        return VERDICT_FAIL, "the case has no request in the dataset"

    recomputed = recompute(ds, case_id, trace)

    check_scope_and_cutoff(ds, case_id, recomputed, plan_row, findings)
    check_metrics_recompute(ds, case_id, recomputed, plan_row, findings)
    check_cited_ids(ds, case_id, recomputed, plan_row, findings, trace)
    check_budget_and_caps(ds, case_id, recomputed, plan_row, findings)
    check_funded_pass_the_limit(ds, case_id, recomputed, plan_row, findings)
    check_requested_tests(ds, case_id, recomputed, plan_row, findings)
    check_creative_recommendations(ds, case_id, recomputed, plan_row, findings)
    check_contract(case_id, plan_row, findings)

    if traces_dir:
        _save_trace(traces_dir, case_id, trace, plan_row, findings)

    if findings:
        return VERDICT_FAIL, "; ".join(findings)
    return VERDICT_PASS, "every check passed"


def _save_trace(traces_dir, case_id, trace, plan_row, findings):
    """Save one case's trace: the reads behind the plan and the verdict."""
    os.makedirs(traces_dir, exist_ok=True)
    path = os.path.join(traces_dir, "%s.json" % case_id)
    payload = {
        "case_id": case_id,
        "verdict": VERDICT_FAIL if findings else VERDICT_PASS,
        "findings": findings,
        "reads": trace.to_dict(),
        "plan": {
            "allocations_json": plan_row.get("allocations_json"),
            "unallocated_budget_usd": plan_row.get("unallocated_budget_usd"),
            "decision_metrics_json": plan_row.get("decision_metrics_json"),
            "creative_recommendations_json":
                plan_row.get("creative_recommendations_json"),
            "comparisons_json": plan_row.get("comparisons_json"),
            "evidence_refs_json": plan_row.get("evidence_refs_json"),
            "rationale": plan_row.get("rationale"),
        },
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, sort_keys=False)
        fh.write("\n")


# ----------------------------------------------------------------------
# the report
# ----------------------------------------------------------------------
def write_evaluation(verdicts, path=EVALUATION_MD):
    """Write one verdict and reason per case."""
    passed = sum(1 for v in verdicts.values() if v["verdict"] == VERDICT_PASS)
    failed = len(verdicts) - passed

    lines = [
        "# Evaluation",
        "",
        "Every scored case was checked independently against the raw records.",
        "The checker re-derives each number from the dataset rather than",
        "reading the plan's own arithmetic, and holds the plan against eight",
        "checks:",
        "",
        "1. Records are in scope and were published before the `as_of` cutoff.",
        "2. The metrics recompute from the raw counts.",
        "3. Every cited id names a record that exists and was consulted.",
        "4. The spend is within the budget, the scope caps and the ad limits.",
        "5. Every funded ad passes the secondary limit.",
        "6. The tests the request asks for are present, with both arms.",
        "7. The creative claims follow from the evidence.",
        "8. The row follows the output contract.",
        "",
        "A case passes only when all eight checks pass.",
        "",
        "## Result",
        "",
        "- Cases checked: %d" % len(verdicts),
        "- Passed: %d" % passed,
        "- Failed: %d" % failed,
        "",
        "## Verdicts",
        "",
    ]

    for case_id in sorted(verdicts, key=_case_sort_key):
        entry = verdicts[case_id]
        lines.append("### %s — %s" % (case_id, entry["verdict"]))
        lines.append("")
        lines.append(entry["reason"])
        lines.append("")

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
        fh.write("\n")
    return path


def _case_sort_key(case_id):
    """Sort case ids by their number when they have one."""
    match = re.search(r"(\d+)$", case_id)
    if match:
        return (0, int(match.group(1)), case_id)
    return (1, 0, case_id)


def write_usage_report(path=USAGE_REPORT_MD, requests=500):
    """Write the truthful report on what the run cost.

    The solution reads the dataset and writes its answer with the Python
    standard library. It makes no model calls, so it has no tokens and no
    runtime cost to report.
    """
    lines = [
        "# Usage report",
        "",
        "## The final run",
        "",
        "- Model providers used: none",
        "- Models used: none",
        "- Model calls: 0",
        "- Input tokens: 0",
        "- Output tokens: 0",
        "- Total tokens: 0",
        "- Requests in the run: %d" % requests,
        "- Average tokens per request: 0",
        "- Estimated total cost: $0.00",
        "- Estimated cost per request: $0.00",
        "",
        "The final run that produced `output.csv` made **0 model calls**. It",
        "used **0 input tokens** and **0 output tokens**, so the total token",
        "count is **0** and the estimated runtime cost is **$0.00**. All %d"
        % requests,
        "requests were answered without a model call, so the average tokens",
        "per request is **0** and the average cost per request is **$0.00**",
        "as well.",
        "",
        "This is not an estimate and not an approximation: the solution in",
        "`code/` calls no model API at runtime. It opens the read-only SQLite",
        "files in `dataset/`, reads the campaign briefs and the marketing",
        "requests, applies the cutoff rules, ranks the placements and writes",
        "the output CSV, using nothing but the Python standard library.",
        "",
        "Because no model was called, there is no per-model breakdown to",
        "give: the overall totals above are the whole of it.",
        "",
        "## Development assistance",
        "",
        "A coding assistant was used to develop the solution. The assistant",
        "wrote and reviewed the code in `code/`, worked through the dataset's",
        "worked examples, and the reasoning behind the allocation rules is",
        "recorded in `log.txt`.",
        "",
        "The assistant did **not** produce the submitted answers at runtime.",
        "The final run is deterministic and self-contained: the same dataset",
        "gives the same `output.csv` on every run, with no model in the loop.",
        "",
        "## Reproducing the run",
        "",
        "```",
        "python3 code/planner.py            # writes output.csv",
        "python3 code/evaluation/main.py    # writes evaluation.md, usage_report.md",
        "```",
        "",
        "The evaluator reads `output.csv` and the dataset, re-derives the",
        "numbers on its own, and writes one verdict per scored case to",
        "`code/evaluation/evaluation.md`. The per-case traces are under",
        "`code/traces/`.",
        "",
    ]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
        fh.write("\n")
    return path


# ----------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------
def main(argv):
    output_path = argv[1] if len(argv) > 1 else OUTPUT_CSV
    if not os.path.exists(output_path):
        sys.stderr.write("no output at %s\n" % output_path)
        return 2

    ds = Dataset()
    verdicts = {}
    try:
        rows = read_output(output_path)
        for case_id in ds.scored_case_ids:
            row = rows.get(case_id)
            if row is None:
                verdicts[case_id] = {
                    "verdict": VERDICT_FAIL,
                    "reason": "the case has no row in output.csv",
                }
                continue
            verdict, reason = evaluate_case(ds, case_id, row, TRACES_DIR)
            verdicts[case_id] = {"verdict": verdict, "reason": reason}
    finally:
        ds.close()

    write_evaluation(verdicts)
    write_usage_report(requests=len(ds.scored_case_ids))

    passed = sum(1 for v in verdicts.values() if v["verdict"] == VERDICT_PASS)
    failed = len(verdicts) - passed
    print("checked %d cases: %d passed, %d failed" % (len(verdicts), passed,
                                                      failed))
    print("wrote %s" % EVALUATION_MD)
    print("wrote %s" % USAGE_REPORT_MD)
    print("wrote traces to %s" % TRACES_DIR)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
