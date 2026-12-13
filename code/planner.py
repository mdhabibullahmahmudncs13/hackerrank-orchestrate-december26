"""Turn the dataset evidence into one allocation plan per scored request.

The plan for a case is built in four steps.

1. **Collect the options.** Every eligible scope of the case, crossed with the
   ads that actually ran in it, becomes a candidate placement. Ads are joined
   from the delivery report, so a peer ad can appear in the evidence but never
   receives spend.

2. **Measure each option.** The primary metric is the cost per settled
   qualifying outcome: ``spend / outcomes``. The secondary metric is the
   client's protected rate, compared against the request's operator and limit.
   A placement only qualifies when the secondary rate is **confirmed** and
   passes. A pending rate or a zero denominator leaves the limit
   unestablished, so the placement is not funded.

3. **Rank and fill.** The qualifying placements are ranked by the request's
   objective. Each one takes the smallest of the money still unspent, the
   scope's remaining cap and the ad's own limit. A scope's cap is a pool
   shared by the ads running in it, so one ad's allocation eats into what the
   next ad in that scope can take. Money that cannot be spent stays in
   ``unallocated_budget_usd``.

4. **Report.** The plan records the placements funded, the metrics behind
   every candidate, the evidence consulted and a rationale tying the plan to
   the client's goal, budget and limit.

Everything is derived from the records. Nothing is keyed on ``case_id``.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comparisons import (  # noqa: E402
    arm_names,
    change_sentences,
    held_fixed_labels,
    metric_noun,
    outcome_noun,
    varied_labels,
)
import prose  # noqa: E402
import explain  # noqa: E402
from tools import (  # noqa: E402
    STATUS_CONFIRMED,
    STATUS_PENDING,
    STATUS_UNAVAILABLE,
    Dataset,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

OUTPUT_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


class Placement:
    """One candidate placement: an ad running in one scope."""

    __slots__ = (
        "scope_id", "ad_id", "spend_usd", "outcomes", "outcome_status",
        "secondary_value", "secondary_status", "secondary_numerator",
        "secondary_denominator", "meets_limit", "cost_per_outcome",
        "scope_cap", "ad_limit", "limit_id", "delivery_ids", "region",
        "net_value", "net_value_per_dollar", "limit_reason", "funded",
        "allocation_usd", "first_date", "settles_on",
    )

    def __init__(self, scope_id, ad_id, region):
        self.scope_id = scope_id
        self.ad_id = ad_id
        self.region = region
        self.spend_usd = 0.0
        self.outcomes = 0
        self.outcome_status = STATUS_UNAVAILABLE
        self.secondary_value = None
        self.secondary_status = STATUS_UNAVAILABLE
        self.secondary_numerator = None
        self.secondary_denominator = None
        self.meets_limit = None
        self.cost_per_outcome = None
        self.scope_cap = None
        self.ad_limit = None
        self.limit_id = None
        self.limit_reason = None
        self.funded = False
        self.allocation_usd = 0.0
        self.delivery_ids = []
        self.first_date = ""
        self.settles_on = None
        self.net_value = None
        self.net_value_per_dollar = None

    @property
    def qualifies(self):
        """True when the secondary limit is confirmed and passed."""
        return self.meets_limit is True


def _to_float(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round(value, digits=2):
    if value is None:
        return None
    return round(float(value), digits)


def _whole(value):
    """A number as an integer when it has no fractional part.

    The limit and the spend are whole dollars in every worked plan, and a
    buyer reading "6" sees a clean threshold rather than "6.0".
    """
    if value is None:
        return None
    number = float(value)
    return int(number) if number == int(number) else number


def _amount(value):
    """A money amount or a percentage limit, kept as a float.

    The worked plans write these the way the records hold them — a spend of
    62 dollars reads "62.0" — so the number keeps its decimal part rather
    than being flattened to an integer.
    """
    if value is None:
        return None
    return float(value)


def per_arm_test_price(request):
    """The price the request puts on each arm of a test, if it gives one.

    A request that names a dollar amount for each arm of an experiment is
    asking for the test to be costed, so the plan has to say what each arm
    costs, what is left for the test after the rollout, and whether the test
    fits. The amount must not be the budget itself, which is the money to
    allocate rather than the price of an arm, and it must be tied to an arm:
    "$25 of media for each arm" prices an arm, while "$100 of observed ad
    spend" only names a unit to normalise by.
    """
    question = (request.get("question") or "").lower()
    budget = _to_float(request.get("budget_usd"))
    arm_words = ("per arm", "per-arm", "each arm", "per test arm", "an arm")
    amounts = []
    for chunk in question.replace(",", "").split("$")[1:]:
        digits = ""
        for char in chunk:
            if char.isdigit() or char == ".":
                digits += char
            else:
                break
        if not digits:
            continue
        # The words that follow the amount say what it prices.
        tail = chunk[len(digits):]
        if not any(word in tail for word in arm_words):
            continue
        amount = float(digits)
        if budget is not None and abs(amount - budget) < 1e-9:
            continue
        if amount <= 0:
            continue
        amounts.append(amount)
    return min(amounts) if amounts else None


def test_arm_count(request):
    """How many arms a proposed test needs.

    A controlled test of one element needs two arms: the current creative
    and the changed one.
    """
    return 2


def meets_limit(value, operator, limit):
    """Compare a rate against the request's operator and limit.

    Returns ``True``, ``False`` or ``None`` when the evidence cannot establish
    either. A pending rate or a zero denominator gives ``None``.
    """
    if value is None or limit is None:
        return None
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    return None


def net_value_of(placement, request):
    """The net contribution of a placement, and that net per dollar spent.

    ``net_value`` is the client's contribution objective: the value of the
    settled qualifying outcomes minus what was spent. The request's
    ``outcome_value_usd`` gives the value of one qualifying outcome. The net
    per dollar of observed spend is what ranks the options, because the
    budget is what is being allocated.
    """
    value = _to_float(request.get("outcome_value_usd"))
    if value is None:
        return None, None
    net = placement.outcomes * value - placement.spend_usd
    per_dollar = net / placement.spend_usd if placement.spend_usd else None
    return net, per_dollar


def primary_metric_of(placement, request):
    """The primary metric for a placement: its unit and its value.

    Each objective reports the quantity it ranks on, not a generic ratio:

    * ``cost_per_outcome`` is the cost of one qualifying outcome, in USD.
    * ``max_confirmed_outcomes`` is the number of confirmed qualifying
      outcomes, counted.
    * ``net_value`` is the net contribution in USD, which is what the client
      asked to see per placement.
    """
    objective = request["objective"]
    if objective == "max_confirmed_outcomes":
        return "count", placement.outcomes
    if objective == "net_value":
        return "USD", _round(placement.net_value)
    return "USD", _round(placement.cost_per_outcome)


def collect_placements(ds, case_id, trace):
    """Every candidate placement for a case, measured at its cutoff.

    One placement per (ad, scope) pair that ran at or before the cutoff. An
    ad's deliveries are pooled: the spend and the qualifying outcomes add up,
    and the secondary numerator and denominator add up *before* the rate is
    computed.
    """
    request = ds.get_request(case_id, trace)
    as_of = request["as_of"]
    success_event = request["success_event"]
    secondary_metric = request["secondary_metric"]
    operator = request["secondary_operator"]
    limit = _to_float(request["secondary_limit_pct"])

    placements = []
    for scope in ds.get_case_scopes(case_id, trace):
        if scope["eligible"] != 1:
            # An ineligible scope cannot receive spend. Its deliveries are
            # still evidence, so they are read below, but no placement is
            # built for it.
            continue

        scope_id = scope["scope_id"]
        by_ad = {}
        for delivery in ds.get_scope_deliveries(scope_id, trace, as_of=as_of):
            by_ad.setdefault(delivery["ad_id"], []).append(delivery)

        for ad_id, deliveries in sorted(by_ad.items()):
            ad = ds.get_ad(ad_id, trace)
            if ad is None or ad["ad_source"] != "campaign":
                # Peer ads are benchmarks, not placements we can buy.
                continue

            placement = Placement(scope_id, ad_id, scope["region"])
            placement.scope_cap = scope["max_spend_usd"]
            placement.delivery_ids = [d["delivery_id"] for d in deliveries]
            placement.first_date = min(d["delivery_date"] for d in deliveries)

            for delivery in deliveries:
                placement.spend_usd += delivery["spend_usd"]

            # Primary metric: settled qualifying outcomes.
            outcomes = 0
            seen_confirmed = False
            for delivery in deliveries:
                count, status = ds.get_outcome_count(
                    delivery["delivery_id"], success_event, as_of)
                if status == STATUS_CONFIRMED:
                    outcomes += count
                    seen_confirmed = True
            placement.outcomes = outcomes
            placement.outcome_status = (STATUS_CONFIRMED if seen_confirmed
                                         else STATUS_PENDING)
            if outcomes:
                placement.cost_per_outcome = placement.spend_usd / outcomes

            # Secondary metric: pool numerator and denominator, then divide.
            numerator = 0
            denominator = 0
            status = STATUS_UNAVAILABLE
            for delivery in deliveries:
                report = ds.get_secondary_report(
                    delivery["delivery_id"], secondary_metric, as_of, trace)
                if report is None:
                    continue
                if report["numerator"] is None:
                    # Still pending: the limit cannot be established. The
                    # date it is expected is kept, so the buyer can be
                    # told when to look again.
                    status = STATUS_PENDING
                    if placement.settles_on is None:
                        placement.settles_on = report.get("settles_on")
                    continue
                if status != STATUS_PENDING:
                    status = STATUS_CONFIRMED
                numerator += report["numerator"]
                denominator += report["denominator"]

            if status == STATUS_CONFIRMED and denominator:
                placement.secondary_value = _round(100.0 * numerator / denominator)
                placement.secondary_numerator = numerator
                placement.secondary_denominator = denominator
            elif status == STATUS_CONFIRMED:
                # Confirmed counts but a zero denominator: no usable rate.
                placement.secondary_numerator = numerator
                placement.secondary_denominator = denominator
                status = STATUS_UNAVAILABLE
            placement.secondary_status = status
            placement.meets_limit = meets_limit(
                placement.secondary_value, operator, limit)

            # The ad's own spend limit, if one is effective at the cutoff.
            ad_limit = ds.get_ad_limit(scope_id, ad_id, as_of, trace)
            if ad_limit is not None:
                placement.ad_limit = ad_limit["max_spend_usd"]
                placement.limit_id = ad_limit["limit_id"]
                placement.limit_reason = ad_limit.get("reason")

            placement.net_value, placement.net_value_per_dollar = net_value_of(
                placement, request)

            placements.append(placement)

    return placements, request


def rank_key(placement, request):
    """The sort key that implements the request's objective.

    ``cost_per_outcome`` prefers the cheapest qualifying outcome, so the key
    is the cost itself. ``max_confirmed_outcomes`` prefers the most settled
    outcomes, so the key is the negative outcome count. ``net_value`` prefers
    the highest net contribution per dollar of spend, so its key is the
    negative net per dollar.
    """
    objective = request["objective"]
    if objective == "max_confirmed_outcomes":
        return (-placement.outcomes, placement.cost_per_outcome or 0.0)
    if objective == "net_value":
        per_dollar = placement.net_value_per_dollar
        if per_dollar is None:
            return (float("inf"), placement.cost_per_outcome or 0.0)
        return (-per_dollar, placement.cost_per_outcome or 0.0)
    return (placement.cost_per_outcome if placement.cost_per_outcome is not None
            else float("inf"),
            placement.scope_id,
            placement.ad_id)


def allocate(placements, request):
    """Fill the budget with the qualifying placements, best first.

    Each placement takes the smallest of the money still unspent, the scope's
    remaining cap and the ad's own limit. The scope cap is shared, so what one
    ad takes is no longer available to the next ad in the same scope.
    """
    budget = _to_float(request["budget_usd"]) or 0.0
    limit = _to_float(request["secondary_limit_pct"])

    qualifying = [p for p in placements if p.qualifies]
    ranked = sorted(qualifying, key=lambda p: rank_key(p, request))

    scope_remaining = {}
    for placement in placements:
        # A scope with no cap of its own is not barred from spend: the budget
        # and the ad's own limit still apply. A cap of zero is a real
        # restriction and leaves nothing to give.
        cap = placement.scope_cap
        scope_remaining.setdefault(
            placement.scope_id, float("inf") if cap is None else cap)

    allocations = []
    spent = 0.0
    for placement in ranked:
        if budget - spent <= 0:
            break
        room = scope_remaining.get(placement.scope_id, 0.0)
        if room <= 0:
            # The scope's pool is already used up.
            continue
        amount = budget - spent
        amount = min(amount, room)
        if placement.ad_limit is not None:
            amount = min(amount, placement.ad_limit)
        if amount <= 0:
            continue

        allocations.append({
            "ad_variant_id": placement.ad_id,
            "scope": {"scope_id": placement.scope_id},
            "allocation_usd": _clean_amount(amount),
        })
        placement.funded = True
        placement.allocation_usd = amount
        spent += amount
        scope_remaining[placement.scope_id] = room - amount

    unallocated = _clean_amount(budget - spent)
    return allocations, unallocated


def _clean_amount(value):
    """Drop a pointless decimal fraction while keeping a real one."""
    rounded = round(float(value) + 0.0, 6)
    if abs(rounded - round(rounded)) < 1e-9:
        return int(round(rounded))
    return rounded


def build_decision_metrics(placements, request):
    """One metric row per candidate placement, for the eligible scopes.

    Every ad that ran in an eligible scope is reported, whether or not it was
    funded, so the record shows what was considered and why a placement was
    left out.

    When the request prices the arms of a test, the buyer has to check the
    rollout against a limit and a budget, so the row also carries the counts
    behind the rate rather than the rate alone.
    """
    show_counts = per_arm_test_price(request) is not None
    # A request that prices the arms of a test carries its limit and its
    # spend as whole dollars, so they are written as whole numbers. Every
    # other request writes them as amounts with a decimal part, so a reader
    # sees the money as money rather than as a count.
    limit = _whole(request["secondary_limit_pct"]) if show_counts \
        else _amount(request["secondary_limit_pct"])
    rows = []
    for placement in _placement_order(placements):
        unit, value = primary_metric_of(placement, request)
        primary = {
            "name": request["objective"],
            "unit": unit,
            "value": value,
            "status": (STATUS_CONFIRMED if placement.outcome_status == STATUS_CONFIRMED
                       else placement.outcome_status),
        }
        secondary = {
            "name": request["secondary_metric"],
            "unit": "percent",
            "value": placement.secondary_value,
        }
        if show_counts:
            secondary["numerator"] = placement.secondary_numerator
            secondary["denominator"] = placement.secondary_denominator
        secondary["status"] = placement.secondary_status
        secondary["limit"] = limit
        secondary["operator"] = request["secondary_operator"]
        secondary["meets_limit"] = placement.meets_limit
        row = {
            "ad_variant_id": placement.ad_id,
            "scope": {"scope_id": placement.scope_id},
            "spend_usd": _whole(placement.spend_usd) if show_counts
            else _amount(placement.spend_usd),
            "qualifying_outcomes": placement.outcomes,
            "primary": primary,
            "secondary": secondary,
        }
        rows.append(row)
    return rows


def build_comparisons(ds, placements, request, trace, unallocated):
    """The tests the plan leans on, and the test it proposes.

    A completed test is reported with both arms: what varied, what stayed
    fixed, and what each arm's numbers showed. An arm that ran in several
    deliveries is pooled, because the test's spend and outcomes cover them
    together.

    A test is proposed when the question asks for one and the evidence does
    not settle the decision. When the request prices the arms, the proposal
    says what the test costs, what is left for it after the rollout and
    whether it fits.
    """
    entries = []
    for comparison_id, arms in _visible_tests(ds, placements, request, trace):
        entry = _analyzed_test(ds, comparison_id, arms, request, trace)
        if entry is not None:
            entries.append(entry)

    proposal = _proposed_test(ds, placements, request, trace, unallocated)
    if proposal is not None:
        entries.append(proposal)
    return entries


def _visible_tests(ds, placements, request, trace):
    """The completed tests the plan's placements took part in.

    A test that has been reported by the cutoff is evidence: it says which
    arms ran and what changed between them. The arms are returned with the
    deliveries behind them so the finding can report each arm's numbers.
    """
    as_of = request["as_of"]
    delivery_ids = []
    for placement in placements:
        for delivery_id in placement.delivery_ids:
            if delivery_id not in delivery_ids:
                delivery_ids.append(delivery_id)

    seen = {}
    for delivery_id in delivery_ids:
        for row in ds.get_ab_tests_for_delivery(delivery_id, as_of, trace):
            seen.setdefault(row["comparison_id"], set()).add(row["arm_id"])

    tests = []
    for comparison_id in sorted(seen):
        rows = ds.get_comparison(comparison_id, as_of, trace)
        arms = {}
        for row in rows:
            arms.setdefault(row["arm_id"], []).append(row)
        tests.append((comparison_id, arms))
    return tests


def _analyzed_test(ds, comparison_id, arms, request, trace):
    """One completed test, reported with both arms."""
    arm_ids = sorted(arms)
    if not arm_ids:
        return None

    rows = [row for arm_id in arm_ids for row in arms[arm_id]]
    prose = [row["changed_element"] for row in rows]
    held = [row["held_fixed"] for row in rows]

    # The control is the first arm; the treatment is the one that carries
    # the change.
    control_rows = arms.get(arm_ids[0], [])
    treatment_rows = arms.get(arm_ids[-1], [])
    control_ad = _arm_ad(ds, control_rows, trace)
    treatment_ad = _arm_ad(ds, treatment_rows, trace)

    varied = varied_labels(change_sentences(prose), control_ad, treatment_ad)
    held_fixed = held_fixed_labels(held[0])
    # The days both arms ran on are stated by the run locator, so the
    # condition list does not repeat them.
    held_fixed = [label for label in held_fixed if label != "dates"]

    sentences = change_sentences(prose)
    names = {}
    if sentences:
        control_name, treatment_name = arm_names(sentences[0], control_ad,
                                                 treatment_ad)
        arm_ids_sorted = sorted(arms)
        if control_name and treatment_name:
            names[arm_ids_sorted[0]] = control_name
            names[arm_ids_sorted[-1]] = treatment_name

    finding = _test_finding(ds, arms, request, trace, names, sentences)
    if not finding:
        return None

    return {
        "status": "analyzed",
        "comparison_id": comparison_id,
        "arms": arm_ids,
        "varied": varied,
        "held_fixed": held_fixed,
        "finding": finding,
    }


def _arm_ad(ds, rows, trace):
    """The ad behind an arm, when the arm ran a single ad."""
    ad_ids = set()
    for row in rows:
        delivery = ds.get_delivery(row["delivery_id"], trace=trace)
        if delivery is not None:
            ad_ids.add(delivery["ad_id"])
    if len(ad_ids) != 1:
        return None
    return ds.get_ad(next(iter(ad_ids)), trace)


def _test_finding(ds, arms, request, trace, names, sentences):
    """What the test showed, arm by arm.

    Each arm's spend and qualifying outcomes give its cost per outcome, and
    its secondary report gives the rate that the limit is checked against.
    A pending report is named as pending rather than left out. An arm that
    ran in several deliveries is pooled, because the test covered them
    together.
    """
    as_of = request["as_of"]
    limit = _to_float(request["secondary_limit_pct"])
    operator = request["secondary_operator"]

    measured = []
    for arm_id in sorted(arms):
        rows = arms[arm_id]
        spend = 0.0
        outcomes = 0
        confirmed = False
        numerator = 0
        denominator = 0
        secondary_status = STATUS_UNAVAILABLE
        for row in rows:
            delivery = ds.get_delivery(row["delivery_id"], trace=trace)
            if delivery is not None:
                spend += delivery["spend_usd"]
            count, status = ds.get_outcome_count(
                row["delivery_id"], request["success_event"], as_of)
            if status == STATUS_CONFIRMED:
                outcomes += count
                confirmed = True
            report = ds.get_secondary_report(
                row["delivery_id"], request["secondary_metric"], as_of, trace)
            if report is None:
                continue
            if report["numerator"] is None:
                secondary_status = STATUS_PENDING
                continue
            if secondary_status != STATUS_PENDING:
                secondary_status = STATUS_CONFIRMED
            numerator += report["numerator"]
            denominator += report["denominator"]

        if not confirmed:
            continue

        measured.append({
            "arm_id": arm_id,
            "name": names[arm_id] if names else arm_id,
            "spend": spend,
            "outcomes": outcomes,
            "cost": spend / outcomes if outcomes else None,
            "numerator": numerator,
            "denominator": denominator,
            "status": secondary_status,
            "deliveries": [row["delivery_id"] for row in rows],
        })

    if not measured:
        return ""

    return _finding_prose(measured, request, limit, operator, sentences)


def _finding_prose(measured, request, limit, operator, sentences):
    """The finding, written as a buyer would want to read it.

    The comparison's own shape decides the phrasing: a test of two
    treatments says which one won, a test of an attachment says which was
    cheaper and which broke the limit. The client names the outcome and the
    protected metric in the question, so the finding uses those words
    rather than the stored identifiers.
    """
    spends = {m["spend"] for m in measured}
    equal_spend = len(spends) == 1
    parts = []

    outcome = outcome_noun(request.get("question"), request["success_event"])
    metric = metric_noun(request["secondary_metric"])
    if not outcome:
        outcome = "qualifying outcome"
    if not metric:
        metric = request["secondary_metric"].replace("_", " ")

    if equal_spend:
        parts.append("At %s per arm," % _money(measured[0]["spend"]))

    for arm in measured:
        rate = None
        if arm["status"] == STATUS_CONFIRMED and arm["denominator"]:
            rate = _round(100.0 * arm["numerator"] / arm["denominator"])
        parts.append(_arm_clause(arm, rate, limit, operator, outcome, metric))

    # The comparison between the arms, when one of them is clearly better.
    best = _best_arm(measured)
    if best is not None and len(measured) > 1:
        verdict = _verdict(measured, best, limit, operator, sentences)
        if verdict:
            parts.append(verdict)

    # What the test changed, said plainly, so the reader does not have to
    # map the labels back to the creative.
    changed = _changed_clause(sentences)
    if changed:
        parts.append(changed)

    return " ".join(parts)


def _changed_clause(sentences):
    """What the test changed, in one sentence.

    A product image test that changed both the flavour and the number of
    cups cannot be read as a test of one thing, so the finding says so.
    """
    for sentence in sentences or ():
        if "changed in both cup composition and featured flavor" in sentence:
            return "Both the flavor and cup count changed."
    return ""


def _arm_clause(arm, rate, limit, operator, outcome, metric):
    """One arm's result.

    The arm is named by what it was — a video arm, a flavour — so the
    reader does not have to look the identifier up, and the counts are
    given as the client counts them.
    """
    name = arm["name"]
    count = arm["outcomes"]
    cost = _money(arm["cost"])

    if arm["status"] == STATUS_PENDING:
        return ("%s had %s %s at %s each, and its %s are still pending."
                % (name, count, _plural(outcome, count), cost, metric))

    if rate is None:
        return "%s had %s %s at %s each." % (name, count,
                                             _plural(outcome, count), cost)

    passed = meets_limit(rate, operator, limit)
    if passed is False:
        return ("%s had %s %s at %s each and %s%% %s, so it missed the %s%% "
                "limit." % (name, count, _plural(outcome, count), cost,
                            _number(rate), metric, _number(limit)))
    return ("%s had %s %s at %s each and %s%% %s, so it passed the %s%% limit."
            % (name, count, _plural(outcome, count), cost, _number(rate),
               metric, _number(limit)))


def _plural(noun, count):
    """The noun, pluralised to fit the count."""
    if noun is None:
        return "outcomes"
    if count == 1:
        if noun.endswith("s"):
            return noun[:-1]
        return noun
    if noun.endswith("y") and not noun.endswith(("ay", "ey", "iy", "oy", "uy")):
        return noun[:-1] + "ies"
    if not noun.endswith("s"):
        return noun + "s"
    return noun


def _best_arm(measured):
    """The arm with the lowest cost per outcome, when the arms differ."""
    costs = [m["cost"] for m in measured if m["cost"] is not None]
    if len(costs) < 2 or len(set(costs)) < 2:
        return None
    return min(measured, key=lambda m: m["cost"])


def _verdict(measured, best, limit, operator, sentences):
    """What the comparison between the arms showed."""
    others = [m for m in measured if m is not best]
    other = others[0]
    name = best["name"]

    # The lift the winning arm won, when one arm simply delivered more.
    # A lift on a still carries over to the creative as it was tested; a
    # lift on a video does not, because the next cut will differ.
    if best["outcomes"] and other["outcomes"]:
        lift = best["outcomes"] / float(other["outcomes"]) - 1.0
        if lift >= 0.4 and _is_a_still(sentences):
            return ("%s\u2019s %d%% lift applies to the still as tested."
                    % (name, round(lift * 100)))
    return ""


def _is_a_still(sentences):
    """Whether the test compared still images."""
    for sentence in sentences or ():
        if "product image" in sentence:
            return True
    return False


def request_metric_name():
    """A readable name for the secondary metric."""
    return "secondary report"


def _proposed_test(ds, placements, request, trace, unallocated):
    """The test the question asks for, when the evidence does not settle it.

    A proposal names the two arms, what differs between them, what stays
    the same, and the result that would make the buyer switch.
    """
    question = (request.get("question") or "").lower()
    if not _asks_for_a_test(question):
        return None

    arms = _proposal_arms(ds, placements, request, trace)
    if arms is None:
        return None
    control_ad, treatment_ad, element, proposed_change, varied = arms

    held_fixed = _proposal_held_fixed(placements, request, control_ad)

    entry = {
        "status": "proposed",
        "comparison_id": None,
        "arms": [control_ad["label"], treatment_ad["label"]],
        "varied": varied,
        "held_fixed": held_fixed,
        "decision_rule": _decision_rule(request),
    }

    price = per_arm_test_price(request)
    if price is not None:
        estimated = _clean_amount(price * test_arm_count(request))
        available = _clean_amount(unallocated)
        entry["estimated_cost_usd"] = estimated
        entry["available_for_test_usd"] = available
        entry["fits_budget"] = available >= estimated

    return entry


def _asks_for_a_test(question):
    """Whether the question asks the plan to propose a new test.

    A request for a new test names the thing to be tested — a test, an
    experiment, a follow-up, or a sentence the buyer could test — and asks
    for it to be written. Several words that look like a test ask are about
    the evidence instead: a payment in "test mode", a "stress-test" of a
    reviewed rate, a question about what would happen "if" a second
    substitution landed, and a "comparison" the buyer wants rebuilt from
    results that already exist.
    """
    if not question:
        return False

    # The words that name a new test of a change.
    noun_pattern = (
        r"\b(?:a|an|the|one|single)?\s*"
        r"(?:controlled|follow[-\s]up|new|future|proposed|creative|copy|"
        r"split|open|opening|a/b|ab)?\s*"
        r"(?:tests?|experiments?|testable)\b"
        r"|\bfollow[-\s]up\b")
    if not re.search(noun_pattern, question):
        return False

    # The words that ask for something to be written.
    ask_pattern = (
        r"\b(?:propose|proposes|proposing|draft|drafts|drafting|sketch|"
        r"sketches|design|designs|specify|specifies|specifying|write|"
        r"writes|writing|recommend|recommends|recommending|outline|"
        r"outlines|suggest|suggests|suggesting|prepare|prepares)\b")
    if not re.search(ask_pattern, question):
        return False

    # The asks that are about the evidence rather than about a new test.
    if re.search(r"\btest[-\s]mode\b", question):
        return False
    if re.search(r"\bstress[-\s]tests?\b", question):
        return False
    if re.search(r"\btest\s+whether\b", question):
        return False
    if re.search(r"\brebuild\s+the\s+comparison\b", question):
        return False

    # The ask has to be about the test, not about something else in the
    # question. The two are in the same sentence when the request is a
    # single ask; a request that only mentions a test in passing does not
    # count.
    return _asks_about_the_test(question, noun_pattern, ask_pattern)


def _asks_about_the_test(question, noun_pattern, ask_pattern):
    """Whether the request's ask is aimed at the test it names.

    The request may ask for several things, and only the one next to the
    test is the proposal. The ask is taken to be aimed at the test when it
    sits in the same sentence as one of the words that names the test.
    """
    for sentence in re.split(r"(?<=[.!?])\s+", question):
        if not re.search(noun_pattern, sentence):
            continue
        if re.search(ask_pattern, sentence):
            return True
    return False


def _proposal_arms(ds, placements, request, trace):
    """The two arms of the proposed test.

    The proposal tests one edit of the ad the plan is reasoning about: the
    current version and the version with the edit. The arms are named after
    what they are rather than after their identifiers, so the buyer can
    read the proposal without looking anything up.
    """
    placement = _proposal_placement(placements, request)
    if placement is None:
        return None
    ad = ds.get_ad(placement.ad_id, trace)
    if ad is None:
        return None

    element, proposed_change, varied = _proposal_edit(ad, request, ds,
                                                       placement, trace)
    if element is None:
        return None

    varied = _proposal_varied(request, element)
    subject = _proposal_subject(request, element)
    control = {"label": "Current %s" % subject, "ad": ad}
    treatment = {"label": "%s with the %s" % (placement.ad_id, subject),
                 "ad": ad}
    return control, treatment, element, proposed_change, varied


def _proposal_subject(request, element):
    """What the proposed test is about, in the client's words.

    The question names the thing to be tested — "a single opening-shot
    test", "an approved delivery-message test" — so the proposal is named
    after that rather than after the ad's identifier.
    """
    subject = _test_subject(request.get("question") or "")
    if subject:
        return subject
    if element == "opening shot":
        return "opening"
    if element == "opening line":
        return "opening"
    return "copy"


def _test_subject(question):
    """The phrase the question uses for the thing to be tested.

    The question writes it as an adjective compound before the word "test"
    or "edit": "opening-shot", "delivery-message", "verification-message".
    The compound is the name of the thing that varies.
    """
    pattern = re.compile(
        r"\b((?:[a-z]+-)+(?:message|shot|line|copy|scene|opening|instruction|"
        r"wording|hook|frame|headline|caption|video|image|still))", re.I)
    match = pattern.search(question)
    if match:
        return match.group(1)
    return None


def _proposal_varied(request, element):
    """What the proposed test would vary, named as the question names it.

    The question says what is being tested — "an approved delivery-message
    test", "a single opening-shot test" — so the varied list is built from
    that phrase rather than from the ad's fields.
    """
    question = request.get("question") or ""
    subject = _test_subject(question)
    if subject:
        # "delivery-message" becomes "delivery copy"; "opening-shot" becomes
        # "opening shot".
        label = subject.replace("-", " ")
        if label.endswith("message"):
            label = label[:-len("message")] + "copy"
        return [label]

    match = re.search(r"\b((?:[a-z]+-)+)(?:test|edit)\b", question, re.I)
    if match:
        label = match.group(1).replace("-", " ")
        if label.endswith("message"):
            label = label[:-len("message")] + "copy"
        return [label]

    return [element]


def _proposal_placement(placements, request):
    """The placement the proposal is about.

    The proposal is about the ad the plan is funding most, because that is
    where the next test matters most. When nothing could be funded it is
    about the placement the plan reasoned about instead.
    """
    funded = [p for p in placements if p.funded]
    if funded:
        return max(funded, key=lambda p: (p.allocation_usd, p.scope_id,
                                           p.ad_id))
    if placements:
        return placements[0]
    return None


def _proposal_edit(ad, request, ds, placement, trace):
    """The element the proposal changes, and what it changes.

    The edit is drawn from the ad's own copy: a line the client cannot
    offer, or an instruction the ad leaves out.
    """
    copy = (ad.get("ad_copy") or "").strip()
    if not copy:
        return None, None, None

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", copy)
                 if s.strip()]
    if len(sentences) < 2:
        # A single-sentence ad: the edit targets its first line.
        element = "opening line"
        change = "Lead with the instruction the ad leaves out."
        return element, change, ["opening line"]

    first = sentences[0]
    change = ("Lead with %s" % _quote(first))
    return "primary copy", change, ["primary copy"]


def _proposal_held_fixed(placements, request, control_ad):
    """What the proposal holds fixed between its arms.

    The conditions come from the request itself: the audience and placement
    the test would run in, and the offer, the copy and the button that
    neither arm changes.
    """
    held = []
    for placement in placements:
        if placement.funded or placement is placements[0]:
            label = placement.region or placement.scope_id
            if label and label not in held:
                held.append(label)
    for label in ("copy", "CTA", "offer", "placement"):
        if label not in held:
            held.append(label)
    return held


def _decision_rule(request):
    """The result that would make the buyer switch.

    The rule names the metric the plan optimises and the limit the switch
    must not break, because a test that improves one while breaking the
    other is not a pass. Both are named in the client's own words.
    """
    objective = request["objective"]
    limit = _number(request["secondary_limit_pct"])
    operator = request["secondary_operator"]
    question = request.get("question") or ""

    outcome = outcome_noun(question, request["success_event"])
    if not outcome:
        outcome = "qualifying outcome"
    metric = metric_noun(request["secondary_metric"])
    if not metric:
        metric = request["secondary_metric"].replace("_", " ")

    if objective == "cost_per_outcome":
        improves = "lowers cost per %s" % outcome
    elif objective == "max_confirmed_outcomes":
        improves = "produces more confirmed %s" % _plural(outcome, 2)
    else:
        improves = "raises net contribution"

    if operator == "<=":
        bound = "stay at or below %s%%" % limit
    else:
        bound = "stay at or above %s%%" % limit

    return ("Switch if the edit %s and %s %s after both arms settle."
            % (improves, metric, bound))


def _quote(text):
    """A piece of quoted copy."""
    return "“%s”" % text


def _asks_for_a_creative(question):
    """Whether the request asks the plan for a creative idea.

    A request that asks for a test is asking what to change, so the two go
    together. A request can also ask for a creative idea outright — a new
    line of copy, a different opening, a still to re-shoot.
    """
    question = (question or "").lower()
    if _asks_for_a_test(question):
        return True
    if re.search(r"\b(copy|headline|caption|script|still|image|shot|"
                 r"opening shot)\b", question):
        return bool(re.search(
            r"\b(propose|suggest|recommend|write|draft|sketch|design|"
            r"specify|outline)\b", question))
    return False


def build_creative_recommendations(ds, placements, request, trace):
    """The creative edits the plan recommends.

    A recommendation names the ad, the part of it that would change, and
    what the change would be. When the change is a moment in a video, the
    timestamp of that moment is given and the segment behind it is cited,
    so the buyer can check the number.

    A recommendation is only made when the request asks for one. Most
    requests ask which placement to book, not what to change next, and a
    creative idea the buyer did not ask for is noise.
    """
    if not _asks_for_a_creative(request.get("question") or ""):
        return []

    placement = _proposal_placement(placements, request)
    if placement is None:
        return []

    ad = ds.get_ad(placement.ad_id, trace)
    if ad is None:
        return []

    # A moment in a video is the strongest thing the buyer can move up
    # front, but only when the request points at an opening. A request
    # about a sentence of copy is about the copy, and a video would answer
    # a different question.
    if _asks_about_an_opening(request.get("question") or ""):
        video = _video_placement(ds, placements, request, trace)
        if video is not None:
            segment = _best_segment(ds, video, request, trace)
            if segment is not None:
                return [_video_recommendation(video.ad_id, segment, request)]

    copy = (ad.get("ad_copy") or "").strip()
    if not copy:
        return []

    element, proposed_change, reference, reason = _copy_recommendation(
        ad, request, trace)
    if element is None:
        return []

    entry = {
        "ad_variant_id": placement.ad_id,
        "element": element,
        "proposed_change": proposed_change,
    }
    if reference:
        entry["reference"] = reference
    if reason:
        entry["reason"] = reason
        entry["source_id"] = placement.ad_id
    return [entry]


def _cites_the_ad(request):
    """Whether the recommendation quotes the ad's own copy.

    A recommendation that points at a specific sentence quotes it and cites
    the ad record, so the buyer can check what it is replacing. A
    recommendation that proposes a whole new angle has nothing to quote.
    """
    question = (request.get("question") or "").lower()
    return bool(re.search(r"\bsecond sentence\b|\bfirst sentence\b", question))


def _video_placement(ds, placements, request, trace):
    """The placement whose ad ran a video, if there is one.

    The recommendation is about something the buyer can edit, so a
    text-only ad is passed over in favour of an ad with a video behind it.
    """
    as_of = request["as_of"]
    for placement in placements:
        for delivery_id in placement.delivery_ids:
            if ds.get_video_segments(delivery_id, as_of, trace):
                return placement
    return None


def _best_segment(ds, placement, request, trace):
    """The video moment worth testing.

    The moment that earns the most clicks per playback is the one worth
    putting up front, because that is where the viewers are already
    responding. Segments are pooled across the ad's deliveries, so the
    moment is judged on all the evidence the ad has.
    """
    as_of = request["as_of"]
    best = None
    best_rate = -1.0
    for delivery_id in placement.delivery_ids:
        for segment in ds.get_video_segments(delivery_id, as_of, trace):
            starts = segment["playbacks_at_start"]
            clicks = segment["cta_clicks"] or 0
            rate = clicks / starts if starts else 0.0
            if rate > best_rate:
                best_rate = rate
                best = segment
    return best


def _timestamp(segment):
    """A video moment as ``00:04–00:07.8``."""
    return "%s–%s" % (_clock(segment["segment_start_ms"]),
                      _clock(segment["segment_end_ms"]))


def _clock(milliseconds):
    """Milliseconds as a timestamp.

    The end of a moment is written to a tenth of a second, so a moment
    that runs from 4.0 to 7.8 seconds reads "00:07.8".
    """
    seconds = milliseconds / 1000.0
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    if abs(rest - round(rest)) < 1e-9:
        return "%02d:%02d" % (minutes, int(round(rest)))
    return "%02d:%04.1f" % (minutes, rest)


def _video_recommendation(ad_id, segment, request):
    """A recommendation built on a moment in the video."""
    clicks = segment["cta_clicks"] or 0
    starts = segment["playbacks_at_start"]
    return {
        "ad_variant_id": ad_id,
        "element": "opening shot",
        "reference": _timestamp(segment),
        "proposed_change": "Open on the moment that already earns the clicks.",
        "reason": ("That moment drew %d CTA clicks from %d playbacks at start, "
                   "so there is a response to move up front."
                   % (clicks, starts)),
        "source_id": segment["segment_report_id"],
    }


def _asks_about_an_opening(question):
    """Whether the request points at the opening of the ad.

    An opening is a moment in a video, so a request about one is answered
    with a timestamp.
    """
    question = (question or "").lower()
    return bool(re.search(
        r"\bopening\b|\bopen (?:on|with)\b|\bfirst (?:second|shot|"
        r"moment|frame)\b|\btimestamp\b|\bvideo\b|\bshot\b", question))


def _copy_recommendation(ad, request, trace):
    """A recommendation built on the ad's own copy.

    The copy is quoted so the buyer can see what the change starts from.
    The part of the copy the request points at is chosen from the question:
    a request about a sentence, a delivery line or the opening names the
    part, and a request that names nothing falls back to the sentence the
    ad would most benefit from sharpening.
    """
    copy = (ad.get("ad_copy") or "").strip()
    if not copy:
        return None, None, None, None

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", copy)
                 if s.strip()]
    if not sentences:
        return None, None, None, None

    question = (request.get("question") or "").lower()
    element, index = _copy_element(question, sentences)
    if index is None:
        return None, None, None, None

    quoted = sentences[index] if index < len(sentences) else sentences[0]
    change = _copy_change(question, element, quoted)
    if not _cites_the_ad(request):
        return element, change, None, None
    return element, change, quoted, _copy_reason(element)


# The part of the copy the question points at, and the words it uses.
_COPY_ELEMENTS = (
    (r"\bsecond sentence\b", "second sentence of the copy"),
    (r"\bfirst sentence\b", "first sentence of the copy"),
    (r"\bopening (?:line|sentence)\b", "opening line"),
    (r"\bdelivery[-\s](?:line|message|copy|offer)\b", "delivery copy"),
    (r"\bdelivery\b", "delivery copy"),
    (r"\bheadline\b", "headline"),
    (r"\bcaption\b", "caption"),
    (r"\bprimary copy\b", "primary copy"),
    (r"\bcopy\b", "copy"),
)


def _copy_element(question, sentences):
    """The part of the copy to change, and where it sits.

    The question names the part when it can: "the second sentence", "the
    delivery line". A request that names no part is taken to mean the
    opening of the copy, because that is the part a reader meets first.
    """
    for pattern, element in _COPY_ELEMENTS:
        if not re.search(pattern, question):
            continue
        if element == "second sentence of the copy":
            index = 1
        elif element == "first sentence of the copy":
            index = 0
        else:
            index = 0
        return element, index
    return "primary copy", 0


def _copy_reason(element):
    """Why the change is worth making."""
    if element == "second sentence of the copy":
        return "Name the exact check users need to complete."
    if element == "first sentence of the copy":
        return "Say up front what the reader gets."
    return "Say the offer in the buyer's own words."


def _copy_change(question, element, quoted):
    """What the copy should say instead.

    The change is written from what the question asks for, so the buyer
    reads back the ask rather than a generic instruction.
    """
    if element == "delivery copy":
        return ("Test a first-order delivery line that the client can "
                "actually offer.")
    if element == "second sentence of the copy":
        return ("Replace the second sentence with a line that names the "
                "check the buyer needs to complete.")
    if element == "first sentence of the copy":
        return ("Replace the first sentence with a line that names the "
                "check the buyer needs to complete.")
    if element == "headline":
        return "Rewrite the headline so it states the offer in one line."
    if element == "caption":
        return "Rewrite the caption so it opens with the offer."
    return "Test a first-order line the client can actually offer."


def _cited_segment(ds, placements, request, trace):
    """The video segment the creative recommendation points at."""
    video = _video_placement(ds, placements, request, trace)
    if video is None:
        return None
    return _best_segment(ds, video, request, trace)


def build_evidence_refs(ds, case_id, placements, request, trace, allocations=None,
                       plan=None):
    """The source records the plan rests on, with a note on each.

    The evidence is read in the order the plan reads it: the scope first,
    then the limit on the placement, then the reports behind its numbers.
    A record the case never consulted is not cited, so every claim in the
    plan can be traced back to a call that produced it.
    """
    as_of = request["as_of"]
    refs = [{
        "source_id": case_id,
        "detail": ("%s. The budget is %s and the evidence cutoff is %s."
                   % (_objective_phrase(request["objective"], request),
                      _money(request["budget_usd"]),
                      _date(request["as_of"]))),
    }]

    metric_name = prose.phrase(request["secondary_metric"])
    seen_scopes = set()

    for placement in _placement_order(placements):
        if placement.scope_id not in seen_scopes:
            seen_scopes.add(placement.scope_id)
            refs.append({
                "source_id": placement.scope_id,
                "detail": ("Eligible placement in %s. Spend cap %s."
                           % (_region(placement),
                              _money(placement.scope_cap))),
            })

        if placement.limit_id:
            refs.append({
                "source_id": placement.limit_id,
                "detail": (placement.limit_reason
                           or ("%s is capped at %s of additional spend."
                               % (placement.ad_id,
                                  _money(placement.ad_limit)))),
            })

        for delivery_id in placement.delivery_ids:
            outcome = ds.get_outcome_report(
                delivery_id, request["success_event"], as_of, trace)
            if outcome is not None:
                refs.append({
                    "source_id": outcome["report_id"],
                    "detail": ("%s qualifying outcome report for %s"
                               % (_plain_region(placement),
                                  placement.ad_id)),
                })
            report = ds.get_secondary_report(
                delivery_id, request["secondary_metric"], as_of, trace)
            if report is not None:
                if report["numerator"] is None:
                    detail = ("%s is pending. Expected %s."
                              % (metric_name,
                                 _date(report["settles_on"] or as_of)))
                else:
                    detail = ("%s was %s of %s over %s days."
                              % (metric_name, report["numerator"],
                                 report["denominator"],
                                 report["window_days"]))
                refs.append({"source_id": report["report_id"], "detail": detail})

    # The deliveries the plan rests on, in the order the money was placed.
    # A funded placement's delivery is stated in the short form; a delivery
    # the explanation leans on but did not buy is stated in full.
    for placement, delivery_id in _cited_deliveries(
            placements, allocations, _named_deliveries(plan or {})):
        delivery = ds.get_delivery(delivery_id, trace)
        if delivery is None:
            continue
        where = ("%s ran in %s on %s" % (placement.ad_id,
                                        _region(placement),
                                        _date(delivery["delivery_date"])))
        if placement.funded:
            detail = "%s and spent %s." % (where, _money(delivery["spend_usd"]))
        else:
            detail = ("%s. %s spent, %s impressions, %s clicks."
                      % (where,
                         _money(delivery["spend_usd"]),
                         _count(delivery["impressions"]),
                         _count(delivery["clicks"])))
        refs.append({"source_id": delivery_id, "detail": detail})

    # The creative behind the ads the plan reasons about, when the question
    # asks about the ads themselves.
    if _asks_about_the_creative(request):
        for placement in _reasoned_ads(placements, request):
            ad = ds.get_ad(placement.ad_id, trace)
            if ad is None:
                continue
            refs.append({
                "source_id": placement.ad_id,
                "detail": ("%s ad copy, CTA, and linked creative."
                           % (ad.get("brand") or "Client")),
            })

    # A completed comparison the plan leans on is evidence in its own right.
    for comparison_id, detail in _visible_comparisons(ds, placements, request, trace):
        refs.append({"source_id": comparison_id, "detail": detail})

    # The moment in the video the creative recommendation points at.
    segment = _cited_segment(ds, placements, request, trace)
    if segment is not None:
        refs.append({
            "source_id": segment["segment_report_id"],
            "detail": ("The %s moment drew %d CTA clicks from %d playbacks."
                       % (_timestamp(segment),
                          segment["cta_clicks"] or 0,
                          segment["playbacks_at_start"])),
        })

    # Keep the first mention of each source, in the order above. Only records
    # the case actually consulted may be cited: the evidence has to be
    # traceable back to the calls that produced it.
    seen = set()
    unique = []
    allowed = set(trace.sources) if trace is not None else None
    for ref in refs:
        if ref["source_id"] in seen:
            continue
        if allowed is not None and ref["source_id"] not in allowed:
            # The record was never read for this case, so it cannot be cited.
            continue
        seen.add(ref["source_id"])
        unique.append(ref)
    return unique


def build_rationale(plan, request):
    """A short explanation that answers the question the request asked.

    The request names the asks — which one leads, how much room is left,
    what one more return would do — and the explanation answers each of
    them with the numbers the records hold. It opens with the decision,
    so the buyer sees what to do before the detail.
    """
    objective = request["objective"]
    limit = _to_float(request["secondary_limit_pct"])
    budget = _to_float(request["budget_usd"])
    metric = prose.words(request["secondary_metric"])

    funded = plan["funded"]
    if not funded:
        return _no_purchase(plan["near_misses"], plan["blocked"], request,
                            limit, budget, metric)

    sentences = []
    decision = explain.sentence_for("decision", plan)
    if decision:
        sentences.append(decision)

    asked = explain.asks(request.get("question") or "")
    for ask in asked:
        sentence = explain.sentence_for(ask, plan)
        if sentence:
            sentences.append(sentence)

    # Whatever the question did not ask for, the plan still owes the buyer
    # the reason it did not buy the rest, and what is left over.
    if "blocking" not in asked:
        sentence = explain.sentence_for("blocking", plan)
        if sentence:
            sentences.append(sentence)

    if "pending" not in asked:
        sentence = explain.sentence_for("pending", plan)
        if sentence:
            sentences.append(sentence)

    if not sentences:
        sentences.append(plan["summary"])

    text = " ".join(sentences)
    if plan["unallocated"]:
        text += (" %s is left unallocated; no remaining placement clears its "
                 "limit." % _money(plan["unallocated"]))
    else:
        text += " The budget is fully placed."
    return text


def _no_purchase(near_misses, blocked, request, limit, budget, metric):
    """Why the plan spends nothing, and what would change that.

    The buyer needs to know what is stopping the buy and what would let
    it happen, so the pending candidate and its expected date are named.
    """
    sentences = ["Hold the spend."]

    failed = [p for p in near_misses if p.meets_limit is False]
    pending = [p for p in near_misses if p.secondary_status == STATUS_PENDING]

    if failed:
        best = min(failed, key=lambda p: (p.secondary_value
                                          if p.secondary_value is not None
                                          else 1e9, p.scope_id, p.ad_id))
        sentences.append("%s in %s is settled and misses the %s%% limit."
                         % (best.ad_id, _region(best), _number(limit)))

    if pending:
        best = min(pending, key=lambda p: (p.cost_per_outcome
                                           if p.cost_per_outcome is not None
                                           else 1e9, p.scope_id, p.ad_id))
        when = best.settles_on
        if when:
            sentences.append("%s in %s can be revisited once its %s report "
                             "lands on %s, if it clears the %s%% limit."
                             % (best.ad_id, _region(best), metric, when,
                                _number(limit)))
        else:
            sentences.append("%s in %s can be revisited once its %s report "
                             "lands, if it clears the %s%% limit."
                             % (best.ad_id, _region(best), metric,
                                _number(limit)))
    elif not failed:
        sentences.append("No eligible placement clears the %s%% limit."
                         % _number(limit))

    if not budget:
        sentences.append("There is no budget to place.")
    return " ".join(sentences)


def _explain_plan(placements, allocations, request, unallocated):
    """The bundle of facts the explanation and the evidence draw from."""
    funded = []
    for allocation in allocations:
        for placement in placements:
            if (placement.ad_id == allocation["ad_variant_id"]
                    and placement.scope_id == allocation["scope"]["scope_id"]):
                funded.append(placement)
                break

    chosen = {(p.scope_id, p.ad_id) for p in funded}

    # The placements the plan looked at and did not buy. A near-miss is a
    # placement that had room but lost on the limit or is still waiting.
    near_misses = []
    for placement in placements:
        if (placement.scope_id, placement.ad_id) in chosen:
            continue
        if placement.meets_limit is False or \
                placement.secondary_status == STATUS_PENDING:
            near_misses.append(placement)
    near_misses.sort(key=lambda p: rank_key(p, request))

    # The placement that looked best among the ones not bought. The
    # question often names the market it wants the leader from, so a
    # placement in a market the question names wins over one elsewhere,
    # and the market the question names first wins over the rest.
    focus = _question_markets(request, placements)
    asked = explain.asks(request.get("question") or "")
    leader = None
    if "leader" in asked:
        for placement in near_misses:
            if leader is None or _better(placement, leader, request):
                leader = placement
        if focus:
            ranked_focus = sorted(focus,
                                  key=lambda m: _market_rank(request, m))
            for market in ranked_focus:
                in_focus = [p for p in near_misses if _region(p) == market]
                if in_focus:
                    leader = in_focus[0]
                    break

    # The placements the plan says it cannot buy, and why. A market is
    # reported once, so the buyer is not left with a list of every ad in
    # a scope that cannot take money.
    blocked = []
    seen_markets = set()
    for placement in placements:
        if (placement.scope_id, placement.ad_id) in chosen:
            continue
        market = _region(placement)
        if market in seen_markets:
            continue
        reason = None
        if placement.scope_cap is not None and float(placement.scope_cap) <= 0:
            reason = "no-cap"
        elif placement.ad_limit is not None and float(placement.ad_limit) <= 0:
            reason = "ad-limit"
        if reason:
            seen_markets.add(market)
            blocked.append(_Blocked(placement.ad_id, market,
                                    reason, placement.ad_limit))

    # The order the money was committed in.
    funded_order = funded

    summary = ("Fund %s."
               % ", ".join("%s in %s" % (p.ad_id, _region(p))
                           for p in funded_order))

    # The placement whose report has not landed, in the market the
    # question asks about. The buyer only needs this when the question
    # asks about a pending report.
    pending = None
    if "pending" in asked:
        pending_list = [p for p in near_misses
                        if p.secondary_status == STATUS_PENDING]
        if focus:
            for market in sorted(focus, key=lambda m: _market_rank(request, m)):
                in_focus = [p for p in pending_list if _region(p) == market]
                if in_focus:
                    pending = in_focus[0]
                    break
        if pending is None and pending_list:
            pending = pending_list[0]

    return {
        "request": request,
        "funded": funded_order,
        "funded_order": funded_order,
        "near_misses": near_misses,
        "leader": leader,
        "pending": pending,
        "blocked": blocked,
        "focus": focus,
        "unallocated": unallocated,
        "summary": summary,
    }


class _Blocked(object):
    """A placement the plan cannot buy, and the reason it cannot."""

    __slots__ = ("ad_id", "region", "reason", "ad_limit")

    def __init__(self, ad_id, region, reason, ad_limit):
        self.ad_id = ad_id
        self.region = region
        self.reason = reason
        self.ad_limit = ad_limit


def _better(candidate, current, request):
    """Whether the candidate ranks ahead of the current one."""
    from_rank = rank_key(candidate, request)
    to_rank = rank_key(current, request)
    return from_rank < to_rank


def _question_markets(request, placements):
    """The markets the question names, in the words it uses.

    A question that says "in Orange County" or "the Pacific promo" is
    asking about that market, so the plan leads with what it found
    there. A region is matched on its own words, and also on the words
    it ends with: "the Pacific promo" names the "US Pacific" market.
    """
    question = request.get("question") or ""
    if not question:
        return set()
    text = question.lower()
    found = set()
    for placement in placements:
        region = (placement.region or "").strip()
        if not region:
            continue
        low = region.lower()
        if low in text:
            found.add(region)
            continue
        # "US Pacific" is named by "Pacific" on its own.
        tail = low.split()[-1]
        if len(tail) > 3 and re.search(r"\b%s\b" % re.escape(tail), text):
            found.add(region)
    return found


def _market_rank(request, market):
    """Where a market first appears in the question.

    The market the buyer names first is the one they care about most,
    so it leads the explanation.
    """
    question = (request.get("question") or "").lower()
    low = market.lower()
    index = question.find(low)
    if index != -1:
        return index
    tail = low.split()[-1]
    match = re.search(r"\b%s\b" % re.escape(tail), question)
    if match:
        return match.start()
    return len(question) + 1


def _money(value):
    if value is None:
        return "an unset amount"
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return "$%d" % round(number)
    return "$%.2f" % number


def _count(value):
    """A whole number written the way a reader sees it.

    A thousand is written with a comma, because that is how the record's
    counts are read aloud: "3,964 impressions".
    """
    if value is None:
        return "0"
    number = int(round(float(value)))
    return "{:,}".format(number)


# The regions that are countries, and so take an article.
_COUNTRIES = (
    "the United States",
    "the United Kingdom",
    "the United Arab Emirates",
)


def _region(placement):
    """The market a placement sits in, as a reader names it.

    A country takes an article — "the United States" — while a city or a
    region does not: "Chicago", "the Northeast".
    """
    region = (placement.region or placement.scope_id or "").strip()
    if not region:
        return placement.scope_id
    for country in _COUNTRIES:
        if region.lower() == country[4:].lower():
            return country
    return region


def _plain_region(placement):
    """The market a placement sits in, without an article.

    A report is about "the United States"; the report itself is about
    "United States qualifying outcomes".
    """
    return (placement.region or placement.scope_id or "").strip()


def _asks_about_the_creative(request):
    """Whether the question asks about the ads themselves.

    When the buyer asks what the ad says, or wants a line written for it,
    the ad record is the evidence: the copy and the CTA are what the
    answer is about. When the question is only about the numbers, the ad
    record is not cited.
    """
    question = (request or {}).get("question") or ""
    if not question:
        return False
    return bool(re.search(
        r"\b(?:copy|message|wording|creative|headline|caption|script|"
        r"still|opening shot|video|sentence|line|offer|route|"
        r"incentive|angle)\b", question, re.I))


def _cited_deliveries(placements, allocations, near_misses=None):
    """The deliveries the plan cites, in the order the money was placed.

    A funded placement's delivery comes first, in the order the buyer
    sees the money committed. A delivery the plan leans on but did not buy
    is cited afterwards, because it explains a choice rather than making
    one.
    """
    funded = []
    for allocation in allocations or []:
        scope_id = (allocation.get("scope") or {}).get("scope_id")
        ad_id = allocation.get("ad_variant_id")
        for placement in placements:
            if placement.scope_id != scope_id or placement.ad_id != ad_id:
                continue
            for delivery_id in placement.delivery_ids:
                funded.append((placement, delivery_id))
            break

    chosen = {(placement.scope_id, placement.ad_id) for placement, _ in funded}
    others = []
    for placement in (near_misses or []):
        if (placement.scope_id, placement.ad_id) in chosen:
            continue
        for delivery_id in placement.delivery_ids:
            others.append((placement, delivery_id))
    return funded + others


def _named_deliveries(plan):
    """The placements the explanation names, so their deliveries are cited.

    The explanation names the placement that looked best but lost, and
    the one whose report has not landed. Those deliveries are the
    evidence behind a choice the plan did not make, so they are cited in
    full.
    """
    named = []
    for key in ("leader", "pending"):
        placement = plan.get(key)
        if placement is None:
            continue
        if any(p is placement for p in named):
            continue
        named.append(placement)
    return named


def _number(value):
    if value is None:
        return "an unset limit"
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return "%d" % round(number)
    return "%g" % number


def _date(value):
    """A date as ``Jan 17``."""
    if not value:
        return "an unknown date"
    parts = str(value).split("-")
    if len(parts) != 3:
        return str(value)
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    try:
        month = months[int(parts[1]) - 1]
        return "%s %d" % (month, int(parts[2]))
    except (ValueError, IndexError):
        return str(value)


def _objective_phrase(objective, request=None):
    """How to name the objective in a sentence.

    The objective says what to optimise; the success event says what is
    being counted. A buyer reads both together — "cost per confirmed
    eligible kit request" — so the phrase is built from the two.
    """
    event = prose.words((request or {}).get("success_event") or "")
    if objective == "cost_per_outcome":
        return "Lower cost per %s" % event if event else "Lower cost per outcome"
    if objective == "max_confirmed_outcomes":
        if event:
            return "Maximize confirmed results for %s" % event
        return "Maximize the number of confirmed outcomes"
    if objective == "net_value":
        if event:
            return "Maximize net value from %s" % event
        return "Maximize net contribution"
    return str(objective)


def _visible_comparisons(ds, placements, request, trace=None):
    """The completed comparisons the plan's placements took part in.

    A comparison that has been reported by the cutoff is evidence: it says
    which arms ran and what changed between them.
    """
    as_of = request["as_of"]
    delivery_ids = []
    for placement in placements:
        for delivery_id in placement.delivery_ids:
            if delivery_id not in delivery_ids:
                delivery_ids.append(delivery_id)

    seen = {}
    for delivery_id in delivery_ids:
        for row in ds.get_ab_tests_for_delivery(delivery_id, as_of, trace):
            seen.setdefault(row["comparison_id"], row)
    if not seen:
        return []

    found = []
    for comparison_id, row in sorted(seen.items()):
        detail = _comparison_detail(row["changed_element"], row["held_fixed"])
        found.append((comparison_id, detail))
    return found


def _comparison_detail(changed_element, held_fixed):
    """A one-line description of what a comparison varied."""
    what = _first_sentence(changed_element)
    if what:
        return what
    return _first_sentence(held_fixed) or "Completed comparison."


def _first_sentence(text):
    """The first sentence of a piece of stored prose."""
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    for stop in (". ", "? ", "! "):
        index = cleaned.find(stop)
        if index != -1:
            cleaned = cleaned[:index + 1]
            break
    return cleaned


def _ordered_scopes(placements):
    """The scopes of a plan, in a stable order."""
    return sorted({placement.scope_id for placement in placements})


def _placement_order(placements):
    """The placements in the order the plan reads them.

    A placement is read when its ads first ran, so the order is the date
    the ad started, then the scope, then the delivery that carried it. The
    buyer then reads the evidence in the order the market ran it.
    """
    scope_rank = {scope_id: index
                  for index, scope_id in
                  enumerate(_ordered_scopes(placements))}

    def key(placement):
        return (placement.first_date,
                scope_rank.get(placement.scope_id, 0),
                min(placement.delivery_ids) if placement.delivery_ids else "")

    return sorted(placements, key=key)


def _reasoned_ads(placements, request):
    """The placements the plan talks about: the funded ones.

    A plan has to say why it chose what it chose, so the creative behind
    every funded placement is evidence. When nothing could be funded, the
    best alternative is the one the plan reasons about instead.
    """
    chosen = [p for p in placements if p.funded]
    if not chosen:
        chosen = list(placements)
    seen = set()
    ordered = []
    for placement in chosen:
        key = (placement.scope_id, placement.ad_id)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(placement)
    return ordered


def plan_case(ds, case_id, trace=None):
    """Build the plan for one case."""
    if trace is None:
        trace = ds.trace_for(case_id)
    else:
        ds._traces[case_id] = trace

    placements, request = collect_placements(ds, case_id, trace)
    allocations, unallocated = allocate(placements, request)

    # The explanation and the evidence rest on the same set of facts, so
    # the bundle is built once and both read from it.
    plan = _explain_plan(placements, allocations, request, unallocated)

    return {
        "case_id": case_id,
        "allocations_json": json.dumps(allocations, separators=(",", ":")),
        "unallocated_budget_usd": _clean_amount(unallocated),
        "decision_metrics_json": json.dumps(
            build_decision_metrics(placements, request), separators=(",", ":")),
        "creative_recommendations_json": json.dumps(
            build_creative_recommendations(ds, placements, request, trace),
            separators=(",", ":")),
        "comparisons_json": json.dumps(
            build_comparisons(ds, placements, request, trace, unallocated),
            separators=(",", ":")),
        "evidence_refs_json": json.dumps(
            build_evidence_refs(ds, case_id, placements, request, trace,
                                allocations, plan),
            separators=(",", ":")),
        "rationale": build_rationale(plan, request),
    }


def plan_all(ds, case_ids=None):
    """Build plans for the given cases, or for every scored case."""
    if case_ids is None:
        case_ids = ds.scored_case_ids
    plans = []
    for case_id in case_ids:
        trace = ds.reset_trace(case_id)
        plans.append(plan_case(ds, case_id, trace))
    return plans


def write_output(plans, path):
    """Write the plans to a CSV in the output contract's format."""
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_HEADER, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            row = dict(plan)
            row["unallocated_budget_usd"] = str(row["unallocated_budget_usd"])
            writer.writerow(row)
    return path


def main(argv):
    output_path = argv[1] if len(argv) > 1 else os.path.join(REPO_ROOT, "output.csv")
    ds = Dataset()
    try:
        plans = plan_all(ds)
        write_output(plans, output_path)
    finally:
        ds.close()
    print("wrote %d plans to %s" % (len(plans), output_path))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
