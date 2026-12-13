"""Dump a case's raw records straight from SQLite, for a hand check.

This reads the tables with plain SQL, bypassing ``code/tools.py`` entirely,
so what it shows is the database and not the solution's reading of it.

Run it with::

    python3 code/dump_case.py case_256
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASET = os.path.join(REPO_ROOT, "dataset")

DB = {
    "scopes": "case_scopes.sqlite",
    "ads": "ads.sqlite",
    "deliveries": "delivery_report.sqlite",
    "outcomes": "outcome_reports.sqlite",
    "secondary": "secondary_reports.sqlite",
    "limits": "ad_limits.sqlite",
    "ab": "ab_tests.sqlite",
    "video": "video_segment_metrics.sqlite",
}


def rows(name, query, params=()):
    """Run a query against one of the dataset files, read-only."""
    path = os.path.join(DATASET, DB[name])
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, params)]
    finally:
        conn.close()


def request(case_id):
    """The marketing request, read from the CSV."""
    import csv
    for name in ("marketing_requests.csv", "sample_marketing_requests.csv"):
        path = os.path.join(DATASET, name)
        if not os.path.exists(path):
            continue
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if row["case_id"] == case_id:
                    return row
    return None


def dump(case_id):
    req = request(case_id)
    if req is None:
        print("no request for %s" % case_id)
        return
    as_of = req["as_of"]

    print("=" * 78)
    print("%s   campaign=%s   as_of=%s   deadline=%s" % (
        case_id, req["campaign_id"], as_of, req["decision_deadline"]))
    print("budget=%s  objective=%s  event=%s" % (
        req["budget_usd"], req["objective"], req["success_event"]))
    print("secondary: %s %s %s" % (req["secondary_metric"],
                                    req["secondary_operator"],
                                    req["secondary_limit_pct"]))
    print("outcome_value_usd=%s incentive_cost_usd=%s" % (
        req["outcome_value_usd"], req["incentive_cost_usd"]))
    print()
    print("QUESTION:")
    print("  " + req["question"])
    print()

    scopes = rows("scopes",
                  "SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id",
                  (case_id,))
    print("SCOPES")
    for s in scopes:
        print("  %-12s eligible=%s cap=%-8s region=%s" % (
            s["scope_id"], s["eligible"], s["max_spend_usd"], s["region"]))
    print()

    scope_ids = [s["scope_id"] for s in scopes]
    if not scope_ids:
        return
    marks = ",".join("?" * len(scope_ids))

    print("DELIVERIES (visible at cutoff)")
    dels = rows("deliveries",
                "SELECT * FROM delivery_report WHERE scope_id IN (%s) "
                "ORDER BY scope_id, delivery_id" % marks, scope_ids)
    visible = [d for d in dels if d["delivery_date"] <= as_of]
    for d in visible:
        print("  %-14s %-12s ad=%-10s date=%s spend=%-9s impr=%-8s clicks=%s"
              % (d["delivery_id"], d["scope_id"], d["ad_id"],
                 d["delivery_date"], d["spend_usd"], d["impressions"],
                 d["clicks"]))
    hidden = [d for d in dels if d["delivery_date"] > as_of]
    if hidden:
        print("  (hidden: %s)" % ", ".join(
            "%s on %s" % (d["delivery_id"], d["delivery_date"])
            for d in hidden))
    print()

    dids = [d["delivery_id"] for d in visible]
    if not dids:
        return
    dmarks = ",".join("?" * len(dids))

    print("OUTCOME REPORTS for %s" % req["success_event"])
    for r in rows("outcomes",
                  "SELECT * FROM outcome_reports WHERE delivery_id IN (%s) "
                  "AND event=? ORDER BY delivery_id, reported_on" % (dmarks,
                                                                      ),
                  dids + [req["success_event"]]):
        flag = ""
        if r["reported_on"] > as_of:
            flag = "  <-- published after cutoff"
        elif r["count"] is None:
            flag = "  <-- PENDING (null count)"
        print("  %-18s %-14s count=%-6s reported_on=%s settles_on=%s%s" % (
            r["report_id"], r["delivery_id"], r["count"], r["reported_on"],
            r["settles_on"], flag))
    print()

    print("SECONDARY REPORTS for %s" % req["secondary_metric"])
    for r in rows("secondary",
                  "SELECT * FROM secondary_reports WHERE delivery_id IN (%s) "
                  "AND metric=? ORDER BY delivery_id, reported_on" % dmarks,
                  dids + [req["secondary_metric"]]):
        flag = ""
        if r["reported_on"] > as_of:
            flag = "  <-- published after cutoff"
        elif r["numerator"] is None:
            flag = "  <-- PENDING (null numerator)"
        print("  %-18s %-14s num=%-6s den=%-6s window=%s reported_on=%s%s"
              % (r["report_id"], r["delivery_id"], r["numerator"],
                 r["denominator"], r["window_days"], r["reported_on"], flag))
    print()

    print("SPEND LIMITS")
    for r in rows("limits",
                  "SELECT * FROM ad_limits WHERE scope_id IN (%s) "
                  "ORDER BY scope_id, ad_id, effective_on" % marks, scope_ids):
        flag = ""
        if r["reported_on"] > as_of or r["effective_on"] > as_of:
            flag = "  <-- not effective at cutoff"
        print("  %-14s %-12s ad=%-10s max=%-8s eff=%s rep=%s reason=%s%s" % (
            r["limit_id"], r["scope_id"], r["ad_id"], r["max_spend_usd"],
            r["effective_on"], r["reported_on"], r["reason"], flag))
    print()

    ad_ids = sorted({d["ad_id"] for d in visible})
    if ad_ids:
        amarks = ",".join("?" * len(ad_ids))
        print("ADS")
        for r in rows("ads",
                      "SELECT * FROM ads WHERE ad_id IN (%s) ORDER BY ad_id"
                      % amarks, ad_ids):
            print("  %-10s source=%-10s campaign=%s" % (
                r["ad_id"], r["ad_source"], r["campaign_id"]))
            print("      copy: %s" % (r["ad_copy"] or "")[:160])
            print("      cta:  %s" % (r["cta"] or "")[:100])
        print()

    print("A/B TESTS")
    abr = rows("ab",
               "SELECT * FROM ab_tests WHERE delivery_id IN (%s) "
               "ORDER BY comparison_id, arm_id" % dmarks, dids)
    if not abr:
        print("  (none)")
    for r in abr:
        flag = "  <-- published after cutoff" if r["reported_on"] > as_of else ""
        print("  %-14s %-8s %-14s rep=%s%s" % (
            r["comparison_id"], r["arm_id"], r["delivery_id"],
            r["reported_on"], flag))
        print("      changed: %s" % (r["changed_element"] or "")[:200])
        print("      held:    %s" % (r["held_fixed"] or "")[:200])
    print()

    print("VIDEO SEGMENTS")
    vr = rows("video",
              "SELECT * FROM video_segment_metrics WHERE delivery_id IN (%s) "
              "ORDER BY delivery_id, segment_start_ms" % dmarks, dids)
    if not vr:
        print("  (none)")
    for r in vr:
        flag = "  <-- published after cutoff" if r["reported_on"] > as_of else ""
        print("  %-18s %-14s %s-%s ms  starts=%s clicks=%s%s" % (
            r["segment_report_id"], r["delivery_id"], r["segment_start_ms"],
            r["segment_end_ms"], r["playbacks_at_start"], r["cta_clicks"],
            flag))


def main(argv):
    if len(argv) < 2:
        sys.stderr.write(__doc__)
        return 2
    for case_id in argv[1:]:
        dump(case_id)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
