"""Checks for code/tools.py against the two worked sample plans.

case_01 and case_02 are the worked examples in dataset/sample_output.csv. This
script exercises every accessor on both cases and asserts that the values the
tools return are the values the worked plans were built from. It also checks
the cutoff behaviour that the worked plans depend on: the pending Seattle text
report in case_01, and the superseded limit rows.

Run: python3 code/test_tools.py
"""

from __future__ import annotations

import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tools import (  # noqa: E402
    STATUS_CONFIRMED,
    STATUS_PENDING,
    STATUS_UNAVAILABLE,
    Dataset,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAILURES = []
CHECKS = [0]


def check(label, got, expected):
    """Assert one value and report the result."""
    CHECKS[0] += 1
    if got != expected:
        FAILURES.append("%s: got %r, expected %r" % (label, got, expected))
        print("  FAIL %s: got %r, expected %r" % (label, got, expected))
    else:
        print("  ok   %s = %r" % (label, got))


def sample_rows():
    path = os.path.join(REPO_ROOT, "dataset", "sample_output.csv")
    with open(path, newline="", encoding="utf-8") as fh:
        return {r["case_id"]: r for r in csv.DictReader(fh)}


def test_case_01(ds):
    """The Starbucks case: pending Seattle text report, Boston A/B comparison."""
    print("\n=== case_01 (Starbucks) ===")
    tr = ds.trace_for("case_01")

    req = ds.get_request("case_01", tr)
    check("case_01 campaign_id", req["campaign_id"], "campaign_03")
    check("case_01 as_of", req["as_of"], "2026-06-05")
    check("case_01 budget", float(req["budget_usd"]), 180.0)
    check("case_01 success_event", req["success_event"],
          "first_fulfilled_attributed_app_order")
    check("case_01 secondary", req["secondary_metric"], "seven_day_uninstall_rate")
    check("case_01 operator", req["secondary_operator"], "<=")
    check("case_01 limit_pct", float(req["secondary_limit_pct"]), 10.0)

    brief = ds.get_campaign_brief("campaign_03", tr)
    check("brief found", brief is not None, True)
    check("brief mentions campaign", "campaign_03" in brief["text"], True)

    scopes = ds.get_case_scopes("case_01", tr)
    check("scope count", len(scopes), 2)
    check("scope ids", sorted(s["scope_id"] for s in scopes),
          ["scope_110", "scope_29"])
    check("Seattle cap", ds.get_scope_spend_cap("scope_29", "2026-06-05", tr), 110.0)
    check("Boston cap", ds.get_scope_spend_cap("scope_110", "2026-06-05", tr), 70.0)

    eligible = ds.get_case_scopes("case_01", tr, eligible_only=True)
    check("eligible scope count", len(eligible), 2)

    # --- Boston video (ad_13) and text (ad_12) --------------------------
    # delivery_01 Boston video: spend 72, 12 qualifying orders -> $6.00
    d01 = ds.get_delivery("delivery_01", tr)
    check("delivery_01 ad", d01["ad_id"], "ad_13")
    check("delivery_01 spend", d01["spend_usd"], 72.0)
    check("delivery_01 video_starts", d01["video_starts"], 1040)

    count, status = ds.get_outcome_count(
        "delivery_01", "first_fulfilled_attributed_app_order", "2026-06-05", tr)
    check("delivery_01 outcome count", count, 12)
    check("delivery_01 outcome status", status, STATUS_CONFIRMED)

    value, status, num, den = ds.get_secondary_rate(
        "delivery_01", "seven_day_uninstall_rate", "2026-06-05", tr)
    check("delivery_01 secondary value", value, 12.0)
    check("delivery_01 secondary status", status, STATUS_CONFIRMED)
    check("delivery_01 secondary num/den", (num, den), (3, 25))
    # 12% misses the 10% limit -> not fundable
    check("delivery_01 meets_limit", value <= 10.0, False)

    # delivery_02 Boston text: spend 72, 8 orders -> $9.00, 1/25 = 4%
    d02 = ds.get_delivery("delivery_02", tr)
    check("delivery_02 ad", d02["ad_id"], "ad_12")
    count, _ = ds.get_outcome_count(
        "delivery_02", "first_fulfilled_attributed_app_order", "2026-06-05", tr)
    check("delivery_02 outcome count", count, 8)
    value, status, num, den = ds.get_secondary_rate(
        "delivery_02", "seven_day_uninstall_rate", "2026-06-05", tr)
    check("delivery_02 secondary value", value, 4.0)
    check("delivery_02 secondary num/den", (num, den), (1, 25))
    check("delivery_02 meets_limit", value <= 10.0, True)

    # --- Seattle (scope_29) ---------------------------------------------
    # delivery_03 video: spend 90, 15 orders -> $6.00, 1/30 = 3.33%
    d03 = ds.get_delivery("delivery_03", tr)
    check("delivery_03 ad", d03["ad_id"], "ad_13")
    count, _ = ds.get_outcome_count(
        "delivery_03", "first_fulfilled_attributed_app_order", "2026-06-05", tr)
    check("delivery_03 outcome count", count, 15)
    value, status, num, den = ds.get_secondary_rate(
        "delivery_03", "seven_day_uninstall_rate", "2026-06-05", tr)
    check("delivery_03 secondary value", value, 3.33)
    check("delivery_03 secondary num/den", (num, den), (1, 30))

    # delivery_04 text: the uninstall report is PENDING at the cutoff.
    d04 = ds.get_delivery("delivery_04", tr)
    check("delivery_04 ad", d04["ad_id"], "ad_12")
    count, status = ds.get_outcome_count(
        "delivery_04", "first_fulfilled_attributed_app_order", "2026-06-05", tr)
    check("delivery_04 outcome count", count, 9)
    check("delivery_04 outcome status", status, STATUS_CONFIRMED)

    value, status, num, den = ds.get_secondary_rate(
        "delivery_04", "seven_day_uninstall_rate", "2026-06-05", tr)
    check("delivery_04 secondary value", value, None)
    check("delivery_04 secondary status", status, STATUS_PENDING)
    check("delivery_04 secondary numerator", num, None)
    check("delivery_04 secondary denominator", den, 28)

    # The pending row is visible but its numerator is NULL: pending, not zero.
    pending = ds.get_secondary_report(
        "delivery_04", "seven_day_uninstall_rate", "2026-06-05", tr)
    check("delivery_04 pending report id", pending["report_id"], "secondary-report_04")
    check("delivery_04 pending numerator is NULL", pending["numerator"], None)
    check("delivery_04 pending settles_on", pending["settles_on"], "2026-06-08")

    # One day later the settled report supersedes it: 0 uninstalls, confirmed.
    # A separate trace keeps the cutoff-06-05 evidence set clean.
    tr_later = ds.reset_trace("case_01_later")
    value, status, num, den = ds.get_secondary_rate(
        "delivery_04", "seven_day_uninstall_rate", "2026-06-08", tr_later)
    check("delivery_04 settled value", value, 0.0)
    check("delivery_04 settled status", status, STATUS_CONFIRMED)
    check("delivery_04 settled num/den", (num, den), (0, 28))
    check("later trace cites settled report", "secondary-report_05" in tr_later.sources, True)

    # A zero count is a measured zero, not a missing value.
    count, status = ds.get_outcome_count(
        "delivery_04", "first_fulfilled_attributed_app_order", "2026-06-08", tr)
    check("delivery_04 outcome still 9", count, 9)

    # --- spend limits ---------------------------------------------------
    # Boston text is capped at $55 by ad-limit_01, effective on the cutoff.
    limit = ds.get_ad_limit("scope_110", "ad_12", "2026-06-05", tr)
    check("Boston text limit id", limit["limit_id"], "ad-limit_01")
    check("Boston text limit max", limit["max_spend_usd"], 55.0)
    # No limit for the Boston video at this cutoff.
    check("Boston video limit", ds.get_ad_limit("scope_110", "ad_13", "2026-06-05", tr), None)

    # --- the completed Boston comparison --------------------------------
    arms = ds.get_comparison_deliveries("ab-test_01", "2026-06-05", tr)
    check("ab-test_01 arms", arms,
          [("arm_01", "delivery_01"), ("arm_02", "delivery_02")])
    check("ab-test_01 arm_01 delivery",
          ds.get_ab_tests_for_delivery("delivery_01", "2026-06-05", tr)[0]["arm_id"],
          "arm_01")
    # Not visible before it was reported.
    check("ab-test_01 before report", ds.get_comparison("ab-test_01", "2026-05-30", tr), [])

    # --- video segments --------------------------------------------------
    segments = ds.get_video_segments("delivery_03", "2026-06-05", tr)
    check("delivery_03 segment count", len(segments), 4)
    check("first segment window",
          (segments[0]["segment_start_ms"], segments[0]["segment_end_ms"]), (0, 3000))
    # The 3s-4s window is the one the worked plan cites.
    seg = segments[1]
    check("cited segment id", seg["segment_report_id"], "video-segment_02")
    check("cited segment window",
          (seg["segment_start_ms"], seg["segment_end_ms"]), (3000, 4000))
    check("cited segment cta_clicks", seg["cta_clicks"], 36)

    # --- ads -------------------------------------------------------------
    ad13 = ds.get_ad("ad_13", tr)
    check("ad_13 source", ad13["ad_source"], "campaign")
    check("ad_13 cta", ad13["cta"], "Install Now")
    check("ad_13 has media", ad13["media_path"].endswith(".mp4"), True)
    check("ad_12 has no media", ds.get_ad("ad_12", tr)["media_path"], "")

    # --- trace -----------------------------------------------------------
    check("trace case", tr.case_id, "case_01")
    check("trace has calls", len(tr.calls) > 0, True)
    for source_id in ["case_01", "ab-test_01", "outcome-report_02",
                      "secondary-report_01", "ad-limit_01", "video-segment_02",
                      "scope_29", "delivery_04"]:
        check("trace cites %s" % source_id, source_id in tr.sources, True)
    # The superseded settled report must not be cited for this case at its cutoff.
    check("trace excludes settled report_05", "secondary-report_05" in tr.sources, False)


def test_case_02(ds):
    """The IKEA case: city name is a trap, eligibility decides."""
    print("\n=== case_02 (IKEA) ===")
    tr = ds.trace_for("case_02")

    req = ds.get_request("case_02", tr)
    check("case_02 campaign_id", req["campaign_id"], "campaign_01")
    check("case_02 as_of", req["as_of"], "2026-01-17")
    check("case_02 budget", float(req["budget_usd"]), 171.0)
    check("case_02 secondary", req["secondary_metric"], "kit_request_rejection_rate")
    check("case_02 limit_pct", float(req["secondary_limit_pct"]), 8.0)

    scopes = ds.get_case_scopes("case_02", tr)
    check("scope count", len(scopes), 4)
    eligible = ds.get_case_scopes("case_02", tr, eligible_only=True)
    check("eligible scope count", len(eligible), 2)
    check("eligible scope ids", sorted(s["scope_id"] for s in eligible),
          ["scope_40", "scope_54"])
    # Chicago appears twice; only the 18+ audience is bookable.
    check("scope_35 eligible", ds.get_scope("scope_35", tr)["eligible"], 0)
    check("scope_40 eligible", ds.get_scope("scope_40", tr)["eligible"], 1)
    check("scope_40 cap", ds.get_scope_spend_cap("scope_40", "2026-01-17", tr), 77.0)
    check("scope_54 cap", ds.get_scope_spend_cap("scope_54", "2026-01-17", tr), 77.0)
    check("scope_35 cap", ds.get_scope_spend_cap("scope_35", "2026-01-17", tr), None)

    # The 30 Chicago kit requests came from the ineligible 18-24 audience
    # (scope_35), not the bookable Chicago scope.
    d20 = ds.get_delivery("delivery_20", tr)
    check("delivery_20 scope", d20["scope_id"], "scope_35")
    check("delivery_20 ad", d20["ad_id"], "ad_03")
    check("delivery_20 spend", d20["spend_usd"], 63.0)
    count, status = ds.get_outcome_count(
        "delivery_20", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_20 outcome count", count, 30)
    check("delivery_20 outcome status", status, STATUS_CONFIRMED)

    # --- Chicago (scope_40) ---------------------------------------------
    # ad_01: spend 62, 13 outcomes -> 4.77; rejection 1/14 = 7.14% -> passes
    d18 = ds.get_delivery("delivery_18", tr)
    check("delivery_18 ad", d18["ad_id"], "ad_01")
    check("delivery_18 spend", d18["spend_usd"], 62.0)
    count, _ = ds.get_outcome_count(
        "delivery_18", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_18 outcome count", count, 13)
    value, status, num, den = ds.get_secondary_rate(
        "delivery_18", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_18 secondary value", value, 7.14)
    check("delivery_18 secondary num/den", (num, den), (1, 14))
    check("delivery_18 meets_limit", value <= 8.0, True)

    # ad_05 Chicago: spend 72, 20 outcomes -> 3.6; rejection 5/25 = 20% -> fails
    count, _ = ds.get_outcome_count(
        "delivery_15", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_15 outcome count", count, 20)
    value, _, num, den = ds.get_secondary_rate(
        "delivery_15", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_15 secondary value", value, 20.0)
    check("delivery_15 secondary num/den", (num, den), (5, 25))
    check("delivery_15 meets_limit", value <= 8.0, False)

    # ad_02 Chicago: rejection report is PENDING at the cutoff.
    count, status = ds.get_outcome_count(
        "delivery_17", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_17 outcome count", count, 16)
    value, status, num, den = ds.get_secondary_rate(
        "delivery_17", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_17 secondary value", value, None)
    check("delivery_17 secondary status", status, STATUS_PENDING)
    check("delivery_17 secondary numerator", num, None)
    check("delivery_17 secondary denominator", den, 17)

    # ad_04 Chicago: spend 75, 19 outcomes -> 3.95; rejection 1/20 = 5% -> passes
    d16 = ds.get_delivery("delivery_16", tr)
    check("delivery_16 ad", d16["ad_id"], "ad_04")
    check("delivery_16 spend", d16["spend_usd"], 75.0)
    count, _ = ds.get_outcome_count(
        "delivery_16", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_16 outcome count", count, 19)
    value, _, num, den = ds.get_secondary_rate(
        "delivery_16", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_16 secondary value", value, 5.0)
    check("delivery_16 secondary num/den", (num, den), (1, 20))
    check("delivery_16 meets_limit", value <= 8.0, True)

    # --- New York City (scope_54) ---------------------------------------
    # ad_05: spend 52, 19 outcomes -> 2.74; rejection 1/20 = 5% -> passes
    d06 = ds.get_delivery("delivery_06", tr)
    check("delivery_06 scope", d06["scope_id"], "scope_54")
    count, _ = ds.get_outcome_count(
        "delivery_06", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_06 outcome count", count, 19)
    value, _, num, den = ds.get_secondary_rate(
        "delivery_06", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_06 secondary value", value, 5.0)
    check("delivery_06 secondary num/den", (num, den), (1, 20))
    check("delivery_06 meets_limit", value <= 8.0, True)

    # ad_04 NY: rejection report is PENDING at the cutoff.
    value, status, num, den = ds.get_secondary_rate(
        "delivery_07", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_07 secondary value", value, None)
    check("delivery_07 secondary status", status, STATUS_PENDING)

    # ad_03 NY: spend 65, 13 outcomes -> 5.0; rejection 1/14 = 7.14% -> passes
    count, _ = ds.get_outcome_count(
        "delivery_08", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_08 outcome count", count, 13)
    value, _, num, den = ds.get_secondary_rate(
        "delivery_08", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_08 secondary value", value, 7.14)
    check("delivery_08 secondary num/den", (num, den), (1, 14))

    # ad_01 NY: spend 79, 8 outcomes -> 9.88; rejection 1/9 = 11.11% -> fails
    count, _ = ds.get_outcome_count(
        "delivery_09", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_09 outcome count", count, 8)
    value, _, num, den = ds.get_secondary_rate(
        "delivery_09", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_09 secondary value", value, 11.11)
    check("delivery_09 secondary num/den", (num, den), (1, 9))
    check("delivery_09 meets_limit", value <= 8.0, False)

    # ad_02 NY: spend 68, 21 outcomes -> 3.24; rejection 5/26 = 19.23% -> fails
    count, _ = ds.get_outcome_count(
        "delivery_05", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("delivery_05 outcome count", count, 21)
    value, _, num, den = ds.get_secondary_rate(
        "delivery_05", "kit_request_rejection_rate", "2026-01-17", tr)
    check("delivery_05 secondary value", value, 19.23)
    check("delivery_05 secondary num/den", (num, den), (5, 26))

    # --- funnel vs outcome stage ----------------------------------------
    started = ds.get_outcome_report(
        "delivery_05", "kit_request_started", "2026-01-17", tr)
    check("funnel report id", started["report_id"], "outcome-report_09")
    check("funnel stage", started["stage"], "funnel")
    check("funnel count", started["count"], 39)
    outcome = ds.get_outcome_report(
        "delivery_05", "confirmed_eligible_kit_request", "2026-01-17", tr)
    check("outcome stage", outcome["stage"], "outcome")

    # --- no comparisons in this case ------------------------------------
    check("no ab rows", ds.get_comparison_deliveries("ab-test_01", "2026-01-17", tr), [])

    # --- trace -----------------------------------------------------------
    for source_id in ["case_02", "scope_40", "scope_54", "delivery_06",
                      "delivery_16", "delivery_20", "outcome-report_30",
                      "secondary-report_17", "secondary-report_06"]:
        check("trace cites %s" % source_id, source_id in tr.sources, True)


def test_cutoff_mechanics(ds):
    """Cutoff behaviour that both cases rely on, checked directly."""
    print("\n=== cutoff mechanics ===")
    tr = ds.trace_for("case_01")

    # A report published after the cutoff is invisible.
    check("invisible before publish",
          ds.get_outcome_report("delivery_01", "first_fulfilled_attributed_app_order",
                                "2026-05-28", tr), None)
    # A report published on the cutoff date is visible.
    check("visible on publish date",
          ds.get_outcome_report("delivery_01", "first_fulfilled_attributed_app_order",
                                "2026-05-29", tr)["report_id"], "outcome-report_02")

    # A delivery that had not run yet is not evidence.
    check("future delivery hidden",
          [d["delivery_id"] for d in ds.get_scope_deliveries(
              "scope_29", tr, as_of="2026-05-30")], ["delivery_03"])
    check("all Seattle deliveries",
          [d["delivery_id"] for d in ds.get_scope_deliveries(
              "scope_29", tr, as_of="2026-06-05")], ["delivery_03", "delivery_04"])

    # The comparison was reported on 2026-06-03.
    check("comparison invisible before report",
          ds.get_comparison("ab-test_01", "2026-06-02", tr), [])
    check("comparison visible on report date",
          len(ds.get_comparison("ab-test_01", "2026-06-03", tr)), 2)

    # Peer ads are evidence, not spend.
    check("ad_source values", sorted({a["ad_source"] for a in ds.ads}),
          ["campaign", "peer"])

    # Bulk accessors keep only the latest report per event and per metric.
    outcomes = ds.get_delivery_outcomes("delivery_03", "2026-06-05", tr)
    check("bulk outcome events",
          [r["event"] for r in outcomes],
          ["attributed_new_install", "first_fulfilled_attributed_app_order"])
    check("bulk outcome one row per event",
          len({r["event"] for r in outcomes}), len(outcomes))
    secondary = ds.get_delivery_secondary("delivery_04", "2026-06-05", tr)
    check("bulk secondary one row per metric",
          len({r["metric"] for r in secondary}), len(secondary))
    check("bulk secondary keeps pending numerator",
          secondary[0]["numerator"], None)
    check("case deliveries", len(ds.get_case_deliveries("case_02", tr, "2026-01-17")), 20)
    check("case video segments", len(ds.get_case_video_segments("case_01", "2026-06-05", tr)), 4)
    check("scope limits", [(r["limit_id"], r["ad_id"], r["max_spend_usd"])
                           for r in ds.get_scope_ad_limits("scope_110", "2026-06-05", tr)],
          [("ad-limit_01", "ad_12", 55.0)])

    # Unknown identifiers give empty or unavailable results, never a crash.
    check("unknown secondary", ds.get_secondary_rate(
        "delivery_99999", "seven_day_uninstall_rate", "2026-06-05", tr),
        (None, STATUS_UNAVAILABLE, None, None))
    check("unknown outcome", ds.get_outcome_count(
        "delivery_99999", "x", "2026-06-05", tr), (None, STATUS_UNAVAILABLE))
    check("unknown scope cap", ds.get_scope_spend_cap("scope_99999", "2026-06-05", tr), None)
    check("unknown ad", ds.get_ad("ad_99999", tr), None)
    check("unknown request", ds.get_request("case_99999", tr), None)


def test_dataset_coverage(ds):
    """Every scored case must resolve through the accessors."""
    print("\n=== dataset coverage ===")
    for case_id in ds.scored_case_ids:
        req = ds.get_request(case_id)
        if req is None:
            FAILURES.append("no request for %s" % case_id)
            continue
        if not ds.scopes_by_case.get(case_id):
            FAILURES.append("no scopes for %s" % case_id)
    CHECKS[0] += 1
    print("  ok   all %d scored cases have a request and scopes" % len(ds.scored_case_ids))

    # Every success_event and secondary_metric named by a request must exist
    # in the reports, or the tools would silently report "unavailable".
    events = {r["event"] for r in ds.outcomes}
    metrics = {r["metric"] for r in ds.secondary}
    missing_events = set()
    missing_metrics = set()
    for case_id in ds.scored_case_ids:
        req = ds.get_request(case_id)
        if req["success_event"] and req["success_event"] not in events:
            missing_events.add(req["success_event"])
        if req["secondary_metric"] and req["secondary_metric"] not in metrics:
            missing_metrics.add(req["secondary_metric"])
    CHECKS[0] += 1
    check("every success_event is reportable", sorted(missing_events), [])
    check("every secondary_metric is reportable", sorted(missing_metrics), [])


def main():
    ds = Dataset()
    try:
        test_case_01(ds)
        test_case_02(ds)
        test_cutoff_mechanics(ds)
        test_dataset_coverage(ds)
    finally:
        ds.close()

    print("\n%d checks, %d failures" % (CHECKS[0], len(FAILURES)))
    if FAILURES:
        print("\nFAILURES:")
        for failure in FAILURES:
            print("  -", failure)
        return 1
    print("all tools checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
