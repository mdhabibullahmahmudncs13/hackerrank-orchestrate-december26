"""Read-only data access for the HackerRank Orchestrate December 2026 dataset.

Every accessor is a pure read: nothing here writes to the dataset, and nothing
here decides what to fund. This module only answers questions about what the
records say at a given ``as_of`` cutoff.

Cutoff rules enforced here
---------------------------
* Reports are visible only when ``reported_on <= as_of``.
* Spend limits are visible only when ``reported_on <= as_of`` **and**
  ``effective_on <= as_of``. A limit that was published early but takes effect
  after the cutoff does not apply to today's decision.
* When several reports exist for the same ``(delivery_id, metric)`` or
  ``(delivery_id, event)``, the one with the newest ``reported_on`` wins. This
  is what makes a pending report (published early, settling later) give way to
  the settled report that supersedes it.
* A ``NULL`` count or numerator means **pending**, never zero. Zero is only
  reported when the record explicitly carries ``0``.

Call tracing
------------
Each accessor records the records it returned in a per-case trace. The trace is
the evidence log for one case: which records were consulted, which were
visible at the cutoff, and which were withheld because they were not yet
published or not yet effective.
"""

from __future__ import annotations

import csv
import os
import sqlite3
from collections import defaultdict

__all__ = [
    "Dataset",
    "Trace",
    "STATUS_CONFIRMED",
    "STATUS_PENDING",
    "STATUS_UNAVAILABLE",
]

# Status values from dataset/output_json.md.
STATUS_CONFIRMED = "confirmed"
STATUS_PENDING = "pending"
STATUS_UNAVAILABLE = "unavailable"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASET_DIR = os.path.join(REPO_ROOT, "dataset")

_DB_FILES = {
    "case_scopes": "case_scopes.sqlite",
    "ad_limits": "ad_limits.sqlite",
    "ads": "ads.sqlite",
    "delivery_report": "delivery_report.sqlite",
    "outcome_reports": "outcome_reports.sqlite",
    "secondary_reports": "secondary_reports.sqlite",
    "ab_tests": "ab_tests.sqlite",
    "video_segment_metrics": "video_segment_metrics.sqlite",
}

# Each table has a single-column primary key that names the source record.
_ID_COLUMNS = {
    "case_scopes": "scope_id",
    "ad_limits": "limit_id",
    "ads": "ad_id",
    "delivery_report": "delivery_id",
    "outcome_reports": "report_id",
    "secondary_reports": "report_id",
    "ab_tests": None,  # composite: (comparison_id, arm_id, delivery_id)
    "video_segment_metrics": "segment_report_id",
}


class Trace:
    """The record of one case's evidence retrieval.

    ``calls`` keeps one entry per accessor call. ``sources`` is the flat,
    de-duplicated list of source IDs the case actually used, which becomes
    ``evidence_refs_json``.
    """

    def __init__(self, case_id):
        self.case_id = case_id
        self.calls = []
        self._sources = []

    def record(self, tool, params, source_ids, note=None):
        """Log one accessor call and the records it returned."""
        ids = [i for i in source_ids if i is not None]
        entry = {
            "tool": tool,
            "params": dict(params),
            "source_ids": list(ids),
        }
        if note:
            entry["note"] = note
        self.calls.append(entry)
        for i in ids:
            if i not in self._sources:
                self._sources.append(i)
        return entry

    @property
    def sources(self):
        """Unique source IDs consulted for this case, in first-seen order."""
        return list(self._sources)

    def sources_for(self, tool):
        """Source IDs returned by one particular accessor."""
        out = []
        for call in self.calls:
            if call["tool"] == tool:
                out.extend(call["source_ids"])
        return out

    def to_dict(self):
        return {
            "case_id": self.case_id,
            "calls": list(self.calls),
            "sources": self.sources,
        }

    def __repr__(self):
        return "<Trace %s: %d calls, %d sources>" % (
            self.case_id,
            len(self.calls),
            len(self._sources),
        )


class Dataset:
    """Read-only view over the supplied dataset.

    The whole dataset is loaded once and held in memory; the accessor methods
    then apply the cutoff rules. Nothing is mutated, so several cases can be
    worked on in any order without interfering with each other.
    """

    def __init__(self, dataset_dir=DATASET_DIR):
        self.dataset_dir = dataset_dir
        self._conns = {}
        self._traces = {}

        self.requests = self._load_requests()
        self.requests_by_case = {r["case_id"]: r for r in self.requests}
        self.scored_case_ids = self._scored_case_ids()
        self.briefs = self._load_briefs()

        self.scopes = self._load("case_scopes")
        self.ad_limits = self._load("ad_limits")
        self.ads = self._load("ads")
        self.deliveries = self._load("delivery_report")
        self.outcomes = self._load("outcome_reports")
        self.secondary = self._load("secondary_reports")
        self.ab_tests = self._load("ab_tests")
        self.video_segments = self._load("video_segment_metrics")

        self._index()

    # ------------------------------------------------------------------
    # loading
    # ------------------------------------------------------------------
    def _conn(self, table):
        if table not in self._conns:
            path = os.path.join(self.dataset_dir, _DB_FILES[table])
            conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
            conn.row_factory = sqlite3.Row
            self._conns[table] = conn
        return self._conns[table]

    def _load(self, table):
        rows = [dict(r) for r in self._conn(table).execute(
            "SELECT * FROM %s" % table)]
        return rows

    def _load_requests(self):
        """All requests: the scored file first, then the sample file.

        The scored file holds the 500 cases that need a plan. The sample file
        holds the 37 worked examples, which are read-only references used to
        develop and check the planner. Both are loaded so a case can be worked
        by ``case_id`` regardless of which file it came from.
        """
        rows = []
        for name in ("marketing_requests.csv", "sample_marketing_requests.csv"):
            path = os.path.join(self.dataset_dir, name)
            if not os.path.exists(path):
                continue
            with open(path, newline="", encoding="utf-8") as fh:
                rows.extend(dict(r) for r in csv.DictReader(fh))
        return rows

    def _scored_case_ids(self):
        """The case IDs that need a plan, from the scored request file."""
        path = os.path.join(self.dataset_dir, "marketing_requests.csv")
        with open(path, newline="", encoding="utf-8") as fh:
            return [r["case_id"] for r in csv.DictReader(fh)]

    def _load_briefs(self):
        """Campaign briefs, keyed by campaign_id."""
        brief_dir = os.path.join(self.dataset_dir, "campaign_briefs")
        briefs = {}
        if not os.path.isdir(brief_dir):
            return briefs
        for name in sorted(os.listdir(brief_dir)):
            if not name.endswith(".md"):
                continue
            with open(os.path.join(brief_dir, name), encoding="utf-8") as fh:
                text = fh.read()
            campaign_id = None
            for line in text.splitlines():
                if "Campaign ID" in line:
                    for token in line.split("`"):
                        if token.strip().startswith("campaign_"):
                            campaign_id = token.strip()
                            break
                if campaign_id:
                    break
            if campaign_id:
                briefs[campaign_id] = {"text": text, "path": name}
        return briefs

    def _index(self):
        """Pre-group rows so the accessors stay cheap."""
        self.scopes_by_case = defaultdict(list)
        for row in self.scopes:
            if row["case_id"]:
                self.scopes_by_case[row["case_id"]].append(row)

        self.deliveries_by_scope = defaultdict(list)
        for row in self.deliveries:
            self.deliveries_by_scope[row["scope_id"]].append(row)

        self.limits_by_scope_ad = defaultdict(list)
        for row in self.ad_limits:
            self.limits_by_scope_ad[(row["scope_id"], row["ad_id"])].append(row)

        self.ads_by_id = {row["ad_id"]: row for row in self.ads}
        self.ads_by_campaign = defaultdict(list)
        for row in self.ads:
            self.ads_by_campaign[row["campaign_id"]].append(row)

        self.outcomes_by_delivery_event = defaultdict(list)
        for row in self.outcomes:
            self.outcomes_by_delivery_event[(row["delivery_id"], row["event"])].append(row)

        self.secondary_by_delivery_metric = defaultdict(list)
        for row in self.secondary:
            self.secondary_by_delivery_metric[(row["delivery_id"], row["metric"])].append(row)

        self.ab_by_delivery = defaultdict(list)
        self.ab_by_comparison = defaultdict(list)
        for row in self.ab_tests:
            self.ab_by_delivery[row["delivery_id"]].append(row)
            self.ab_by_comparison[row["comparison_id"]].append(row)

        self.video_by_delivery = defaultdict(list)
        for row in self.video_segments:
            self.video_by_delivery[row["delivery_id"]].append(row)

    # ------------------------------------------------------------------
    # tracing
    # ------------------------------------------------------------------
    def trace_for(self, case_id):
        """The trace for one case, created on first use."""
        if case_id not in self._traces:
            self._traces[case_id] = Trace(case_id)
        return self._traces[case_id]

    def reset_trace(self, case_id):
        """Start a fresh trace for a case (used when a case is replanned)."""
        self._traces[case_id] = Trace(case_id)
        return self._traces[case_id]

    def trace(self, case_id):
        """The trace for one case, or None if it was never touched."""
        return self._traces.get(case_id)

    # ------------------------------------------------------------------
    # accessors: request and brief
    # ------------------------------------------------------------------
    def get_request(self, case_id, trace=None):
        """The scored marketing request for one case."""
        row = self.requests_by_case.get(case_id)
        if trace is not None:
            trace.record("get_request", {"case_id": case_id},
                         [case_id] if row else [],
                         note=None if row else "no such case_id")
        return row

    def get_campaign_brief(self, campaign_id, trace=None):
        """The campaign brief for a campaign, or None when there is no brief."""
        brief = self.briefs.get(campaign_id)
        if trace is not None:
            trace.record("get_campaign_brief", {"campaign_id": campaign_id},
                         [campaign_id] if brief else [],
                         note=None if brief else "no brief for campaign")
        return brief

    # ------------------------------------------------------------------
    # accessors: scopes and deliveries
    # ------------------------------------------------------------------
    def get_case_scopes(self, case_id, trace=None, eligible_only=False):
        """The scopes belonging to a case.

        ``eligible_only`` keeps only scopes that may receive spend. Ineligible
        scopes still matter as evidence, so the default returns all of them.
        """
        rows = list(self.scopes_by_case.get(case_id, []))
        if eligible_only:
            rows = [r for r in rows if r["eligible"] == 1]
        rows.sort(key=lambda r: r["scope_id"])
        if trace is not None:
            trace.record("get_case_scopes",
                         {"case_id": case_id, "eligible_only": eligible_only},
                         [r["scope_id"] for r in rows])
        return rows

    def get_scope(self, scope_id, trace=None):
        """One scope row by ID."""
        for row in self.scopes:
            if row["scope_id"] == scope_id:
                if trace is not None:
                    trace.record("get_scope", {"scope_id": scope_id}, [scope_id])
                return row
        if trace is not None:
            trace.record("get_scope", {"scope_id": scope_id}, [],
                         note="scope not found")
        return None

    def get_scope_deliveries(self, scope_id, trace=None, as_of=None):
        """The delivery rows for a scope.

        Deliveries are filtered by ``delivery_date <= as_of`` when a cutoff is
        given: a delivery that had not run yet at the cutoff is not evidence
        for the decision.
        """
        rows = list(self.deliveries_by_scope.get(scope_id, []))
        if as_of is not None:
            rows = [r for r in rows if r["delivery_date"] <= as_of]
        rows.sort(key=lambda r: r["delivery_id"])
        if trace is not None:
            trace.record("get_scope_deliveries",
                         {"scope_id": scope_id, "as_of": as_of},
                         [r["delivery_id"] for r in rows])
        return rows

    def get_case_deliveries(self, case_id, trace=None, as_of=None):
        """Every delivery across every scope of a case."""
        out = []
        for scope in self.get_case_scopes(case_id, trace=None):
            out.extend(self.get_scope_deliveries(scope["scope_id"], trace=None,
                                                 as_of=as_of))
        out.sort(key=lambda r: r["delivery_id"])
        if trace is not None:
            trace.record("get_case_deliveries",
                         {"case_id": case_id, "as_of": as_of},
                         [r["delivery_id"] for r in out])
        return out

    def get_delivery(self, delivery_id, trace=None):
        """One delivery row by ID."""
        for row in self.deliveries:
            if row["delivery_id"] == delivery_id:
                if trace is not None:
                    trace.record("get_delivery", {"delivery_id": delivery_id},
                                 [delivery_id])
                return row
        if trace is not None:
            trace.record("get_delivery", {"delivery_id": delivery_id}, [],
                         note="delivery not found")
        return None

    # ------------------------------------------------------------------
    # accessors: outcome reports
    # ------------------------------------------------------------------
    def get_outcome_report(self, delivery_id, event, as_of, trace=None):
        """The latest visible outcome report for one delivery and event.

        Returns ``None`` when no report was published on or before the cutoff.
        The returned row keeps its ``count`` and ``settles_on`` exactly as
        stored; ``count is None`` means the result is still pending.
        """
        candidates = [
            r for r in self.outcomes_by_delivery_event.get((delivery_id, event), [])
            if r["reported_on"] <= as_of
        ]
        row = _latest(candidates)
        if trace is not None:
            trace.record(
                "get_outcome_report",
                {"delivery_id": delivery_id, "event": event, "as_of": as_of},
                [row["report_id"]] if row else [],
                note=None if row else "no report published by the cutoff",
            )
        return row

    def get_delivery_outcomes(self, delivery_id, as_of, trace=None):
        """Every visible outcome report for a delivery, newest report per event.

        Each event keeps only its latest visible report, so a pending row is
        replaced by the settled row that supersedes it and never both appear.
        """
        by_event = defaultdict(list)
        for (d_id, event), rows in self.outcomes_by_delivery_event.items():
            if d_id == delivery_id:
                by_event[event].extend(r for r in rows if r["reported_on"] <= as_of)
        picked = []
        for event, rows in by_event.items():
            row = _latest(rows)
            if row is not None:
                picked.append(row)
        picked.sort(key=lambda r: (r["event"], r["report_id"]))
        if trace is not None:
            trace.record("get_delivery_outcomes",
                         {"delivery_id": delivery_id, "as_of": as_of},
                         [r["report_id"] for r in picked])
        return picked

    def get_outcome_count(self, delivery_id, event, as_of, trace=None):
        """The qualifying count for an event at the cutoff.

        Returns ``(count, status)``. ``count`` is ``None`` and status is
        ``pending`` when the visible report has a NULL count; a report that
        never arrived gives ``unavailable``.
        """
        row = self.get_outcome_report(delivery_id, event, as_of, trace=None)
        if trace is not None:
            trace.record("get_outcome_count",
                         {"delivery_id": delivery_id, "event": event, "as_of": as_of},
                         [row["report_id"]] if row else [])
        if row is None:
            return None, STATUS_UNAVAILABLE
        if row["count"] is None:
            return None, STATUS_PENDING
        return row["count"], STATUS_CONFIRMED

    # ------------------------------------------------------------------
    # accessors: secondary reports
    # ------------------------------------------------------------------
    def get_secondary_report(self, delivery_id, metric, as_of, trace=None):
        """The latest visible secondary report for one delivery and metric.

        A NULL numerator is pending, not zero: the row is returned with
        ``numerator`` still ``None`` so the caller can report
        ``status = pending`` and ``value = null``.
        """
        candidates = [
            r for r in self.secondary_by_delivery_metric.get((delivery_id, metric), [])
            if r["reported_on"] <= as_of
        ]
        row = _latest(candidates)
        if trace is not None:
            trace.record(
                "get_secondary_report",
                {"delivery_id": delivery_id, "metric": metric, "as_of": as_of},
                [row["report_id"]] if row else [],
                note=None if row else "no report published by the cutoff",
            )
        return row

    def get_delivery_secondary(self, delivery_id, as_of, trace=None):
        """Every visible secondary report for a delivery, latest per metric."""
        by_metric = defaultdict(list)
        for (d_id, metric), rows in self.secondary_by_delivery_metric.items():
            if d_id == delivery_id:
                by_metric[metric].extend(r for r in rows if r["reported_on"] <= as_of)
        picked = []
        for metric, rows in by_metric.items():
            row = _latest(rows)
            if row is not None:
                picked.append(row)
        picked.sort(key=lambda r: (r["metric"], r["report_id"]))
        if trace is not None:
            trace.record("get_delivery_secondary",
                         {"delivery_id": delivery_id, "as_of": as_of},
                         [r["report_id"] for r in picked])
        return picked

    def get_secondary_rate(self, delivery_id, metric, as_of, trace=None):
        """The secondary metric rate for a delivery at the cutoff.

        Returns ``(value, status, numerator, denominator)``. The value is a
        percentage. ``pending`` means the numerator was still NULL at the
        cutoff; ``unavailable`` means no report was published by the cutoff or
        the denominator was zero.
        """
        row = self.get_secondary_report(delivery_id, metric, as_of, trace=None)
        if trace is not None:
            trace.record("get_secondary_rate",
                         {"delivery_id": delivery_id, "metric": metric, "as_of": as_of},
                         [row["report_id"]] if row else [])
        if row is None:
            return None, STATUS_UNAVAILABLE, None, None
        if row["numerator"] is None:
            return None, STATUS_PENDING, None, row["denominator"]
        denominator = row["denominator"]
        if not denominator:
            return None, STATUS_UNAVAILABLE, row["numerator"], denominator
        value = round(100.0 * row["numerator"] / denominator, 2)
        return value, STATUS_CONFIRMED, row["numerator"], denominator

    # ------------------------------------------------------------------
    # accessors: ads and spend limits
    # ------------------------------------------------------------------
    def get_ad(self, ad_id, trace=None):
        """One ad row by ID."""
        row = self.ads_by_id.get(ad_id)
        if trace is not None:
            trace.record("get_ad", {"ad_id": ad_id},
                         [ad_id] if row else [],
                         note=None if row else "ad not found")
        return row

    def get_campaign_ads(self, campaign_id, trace=None, source=None):
        """The ads of a campaign, optionally filtered by ``ad_source``."""
        rows = list(self.ads_by_campaign.get(campaign_id, []))
        if source is not None:
            rows = [r for r in rows if r["ad_source"] == source]
        rows.sort(key=lambda r: r["ad_id"])
        if trace is not None:
            trace.record("get_campaign_ads",
                         {"campaign_id": campaign_id, "source": source},
                         [r["ad_id"] for r in rows])
        return rows

    def get_ad_limit(self, scope_id, ad_id, as_of, trace=None):
        """The spend limit that applies to an ad in a scope at the cutoff.

        A limit counts only when it was published (``reported_on``) and is
        effective (``effective_on``) on or before the cutoff. Among those, the
        one effective latest wins: an "updated" clearance supersedes the
        provisional one, and a "next window" limit that takes effect after the
        cutoff does not apply today.

        Returns ``None`` when no limit applies at the cutoff.
        """
        candidates = [
            r for r in self.limits_by_scope_ad.get((scope_id, ad_id), [])
            if r["reported_on"] <= as_of and r["effective_on"] <= as_of
        ]
        row = _latest(candidates, key="effective_on")
        if trace is not None:
            trace.record("get_ad_limit",
                         {"scope_id": scope_id, "ad_id": ad_id, "as_of": as_of},
                         [row["limit_id"]] if row else [],
                         note=None if row else "no limit effective by the cutoff")
        return row

    def get_scope_ad_limits(self, scope_id, as_of, trace=None):
        """Every ad limit in a scope that is effective at the cutoff."""
        out = []
        for (s_id, ad_id), rows in self.limits_by_scope_ad.items():
            if s_id != scope_id:
                continue
            candidates = [
                r for r in rows
                if r["reported_on"] <= as_of and r["effective_on"] <= as_of
            ]
            row = _latest(candidates, key="effective_on")
            if row is not None:
                out.append(row)
        out.sort(key=lambda r: (r["ad_id"], r["limit_id"]))
        if trace is not None:
            trace.record("get_scope_ad_limits",
                         {"scope_id": scope_id, "as_of": as_of},
                         [r["limit_id"] for r in out])
        return out

    def get_scope_spend_cap(self, scope_id, as_of, trace=None):
        """The total spend a scope may take at the cutoff.

        The cap is the scope's ``max_spend_usd`` when the scope is eligible.
        An ineligible scope has no cap and cannot receive spend at all.
        """
        scope = self.get_scope(scope_id, trace=None)
        if trace is not None:
            trace.record("get_scope_spend_cap",
                         {"scope_id": scope_id, "as_of": as_of},
                         [scope_id] if scope else [])
        if scope is None or scope["eligible"] != 1:
            return None
        return scope["max_spend_usd"]

    # ------------------------------------------------------------------
    # accessors: comparisons and video
    # ------------------------------------------------------------------
    def get_ab_tests_for_delivery(self, delivery_id, as_of, trace=None):
        """The arm rows a delivery was assigned to, visible at the cutoff."""
        rows = [r for r in self.ab_by_delivery.get(delivery_id, [])
                if r["reported_on"] <= as_of]
        rows.sort(key=lambda r: (r["comparison_id"], r["arm_id"]))
        if trace is not None:
            trace.record("get_ab_tests_for_delivery",
                         {"delivery_id": delivery_id, "as_of": as_of},
                         [r["comparison_id"] for r in rows])
        return rows

    def get_comparison(self, comparison_id, as_of, trace=None):
        """The arm rows of one comparison, visible at the cutoff."""
        rows = [r for r in self.ab_by_comparison.get(comparison_id, [])
                if r["reported_on"] <= as_of]
        rows.sort(key=lambda r: (r["arm_id"], r["delivery_id"]))
        if trace is not None:
            trace.record("get_comparison",
                         {"comparison_id": comparison_id, "as_of": as_of},
                         [comparison_id] if rows else [],
                         note=None if rows else "comparison not visible by the cutoff")
        return rows

    def get_comparison_deliveries(self, comparison_id, as_of, trace=None):
        """``(arm_id, delivery_id)`` pairs of one comparison."""
        rows = self.get_comparison(comparison_id, as_of, trace=None)
        pairs = [(r["arm_id"], r["delivery_id"]) for r in rows]
        if trace is not None:
            trace.record("get_comparison_deliveries",
                         {"comparison_id": comparison_id, "as_of": as_of},
                         [comparison_id] if pairs else [])
        return pairs

    def get_video_segments(self, delivery_id, as_of, trace=None):
        """The video segment windows for a delivery, visible at the cutoff."""
        rows = [r for r in self.video_by_delivery.get(delivery_id, [])
                if r["reported_on"] <= as_of]
        rows.sort(key=lambda r: r["segment_start_ms"])
        if trace is not None:
            trace.record("get_video_segments",
                         {"delivery_id": delivery_id, "as_of": as_of},
                         [r["segment_report_id"] for r in rows])
        return rows

    def get_case_video_segments(self, case_id, as_of, trace=None):
        """Every video segment in a case, visible at the cutoff."""
        out = []
        for delivery in self.get_case_deliveries(case_id, trace=None, as_of=as_of):
            out.extend(self.get_video_segments(delivery["delivery_id"], as_of,
                                                trace=None))
        if trace is not None:
            trace.record("get_case_video_segments",
                         {"case_id": case_id, "as_of": as_of},
                         [r["segment_report_id"] for r in out])
        return out

    # ------------------------------------------------------------------
    # convenience
    # ------------------------------------------------------------------
    def close(self):
        """Close the read-only database handles."""
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()


def _latest(rows, key="reported_on"):
    """The row with the newest ``key``; ties break on the record ID."""
    if not rows:
        return None
    id_col = "report_id"
    best = None
    for row in rows:
        if best is None:
            best = row
            continue
        row_key = (row[key], row.get(id_col) or "")
        best_key = (best[key], best.get(id_col) or "")
        if row_key > best_key:
            best = row
    return best
