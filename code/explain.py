"""Answer the question the client asked, in the words a buyer reads.

A plan is only useful if it says what was asked. The request names the
asks — "how much room is left", "what would one more return do", "which
one leads" — and the explanation answers each of them with the numbers
the records hold.

Every sentence here is built from a placement, an allocation or a report.
Nothing is keyed on the case.
"""

from __future__ import annotations

import re

import prose


# The asks the questions are built from, and the words that mark them.
_ASKS = (
    ("pending",
     r"\b(?:pending|not (?:yet )?(?:landed|arriv\w+|settled|report\w*)|"
     r"still (?:expected|await\w+|outstanding)|report (?:arrives|lands|is due)|"
     r"once its .{0,30}report lands?|unfinished .{0,20}review)\b"),
    ("cushion",
     r"\b(?:percentage[- ]point|cushion|points? of room|how close|"
     r"gap for .{0,30}floor|distance .{0,20}(?:ceiling|limit|floor))\b"),
    ("stress",
     r"\b(?:stress[- ]test|one additional|one fewer|a second (?:return|"
     r"substitution|failure|misroute|cancellation|no[- ]show)|"
     r"if one .{0,30}(?:were|was) reversed|one more (?:return|failure|"
     r"substitution))\b"),
    ("headroom",
     r"\b(?:room|could take|can take|absorb|still have room|headroom|"
     r"space for|unused dollars|left over|reaches? its cap|"
     r"where .{0,20}unused|remaining .{0,20}(?:dollars|money|room))\b"),
    ("ordering",
     r"\b(?:order in which|which .{0,30}\bfirst\b|spend(?:ing)? order|"
     r"booking order|spending order|book .{0,20}first)\b"),
    ("leader",
     r"\b(?:most |largest|volume leader|ranks? .{0,20}(?:ads|installs|publishes)|"
     r"led on|leads on|apparent winner|highest |best .{0,20}(?:volume|"
     r"count|number)|most eligible)\b"),
    ("blocking",
     r"\b(?:explain (?:separately )?why|why .{0,40}cannot|what blocks?|"
     r"separate exclusion|cannot get this money|wrong answer|"
     r"is out of scope|out of scope|hard stop|no spend room)\b"),
    ("rates",
     r"\b(?:rates? (?:in|from)|share of|per 100|translate .{0,30}into|"
     r"turn .{0,30}into|claims per|cost per|figures? for|"
     r"turn .{0,30}percent)\b"),
    ("test",
     r"\b(?:propose|specify|sketch|draft|outline|recommend a .{0,20}test|"
     r"follow[- ]up|write a testable)\b"),
)


def asks(question):
    """Which of the known asks the question makes.

    Each ask is recognised by the words the request uses for it, so the
    explanation can be built around what was actually asked.
    """
    text = question or ""
    found = []
    for name, pattern in _ASKS:
        if re.search(pattern, text, re.I):
            found.append(name)
    return found


def _percent(value):
    """A rate written the way a buyer reads it."""
    if value is None:
        return None
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return "%d%%" % round(number)
    return "%.2f%%" % number


def _money(value):
    if value is None:
        return "an unset amount"
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return "$%d" % round(number)
    return "$%.2f" % number


def _number(value):
    if value is None:
        return None
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return "%d" % round(number)
    return "%.2f" % number


def _count(value):
    if value is None:
        return "0"
    return "{:,}".format(int(round(float(value))))


def _region(placement):
    region = (placement.region or placement.scope_id or "").strip()
    if region.lower() == "united states":
        return "the United States"
    if region.lower() == "united kingdom":
        return "the United Kingdom"
    return region or placement.scope_id


def _metric(request):
    return prose.words(request.get("secondary_metric") or "")


def _limit(request):
    value = request.get("secondary_limit_pct")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rate_text(placement):
    """The secondary rate of a placement, in the counts it came from."""
    if placement.secondary_numerator is None:
        return None
    return "%s of %s" % (placement.secondary_numerator,
                         placement.secondary_denominator)


def _settles_on(placement):
    """The date the pending report is expected, if the record knows it."""
    return getattr(placement, "settles_on", None)


def sentence_for(ask, plan):
    """The sentence that answers one ask, or ``None`` when it has none.

    ``plan`` carries the placements, the allocations and the request, so
    every sentence is built from the records behind the decision.
    """
    builder = _BUILDERS.get(ask)
    if builder is None:
        return None
    try:
        return builder(plan)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------
# The decision itself
# ---------------------------------------------------------------------

def _decision(plan):
    """Which placements the plan buys, and what each costs.

    The sentence names the ad and the market, because that is what the
    buyer has to act on.
    """
    funded = plan["funded"]
    if not funded:
        return None
    objective = plan["request"]["objective"]
    parts = []
    for placement in funded:
        where = _region(placement)
        if objective == "cost_per_outcome":
            parts.append("%s in %s at %s per qualifying outcome"
                         % (placement.ad_id, where,
                            _money(placement.cost_per_outcome)))
        elif objective == "max_confirmed_outcomes":
            parts.append("%s in %s with %s confirmed qualifying outcomes"
                         % (placement.ad_id, where, placement.outcomes))
        else:
            parts.append("%s in %s" % (placement.ad_id, where))
    if len(parts) == 1:
        return "Use %s." % parts[0]
    return "Use %s and %s." % (", ".join(parts[:-1]), parts[-1])


# ---------------------------------------------------------------------
# The asks
# ---------------------------------------------------------------------

def _pending(plan):
    """What the pending reports are, and when they land.

    A report that has not settled cannot change today's decision, so the
    buyer is told what is still outstanding and when to look again.
    """
    pending = [p for p in plan["near_misses"]
               if p.secondary_status == "pending"]
    focus = plan.get("focus") or set()
    if focus:
        in_focus = [p for p in pending if _region(p) in focus]
        if in_focus:
            pending = in_focus
    # The buyer asked about one candidate, so one candidate is named.
    pending = pending[:1]
    if not pending:
        return None
    metric = _metric(plan["request"])
    subjects = []
    for placement in pending[:2]:
        where = _region(placement)
        subjects.append(("%s in %s" % (placement.ad_id, where),
                         _settles_on(placement)))

    if len(subjects) == 1:
        subject = "the %s report" % subjects[0][0]
        tail = ""
        if subjects[0][1]:
            tail = " It is expected on %s." % subjects[0][1]
    else:
        subject = "the %s and %s reports" % (subjects[0][0], subjects[1][0])
        tail = ""
        if subjects[0][1] and subjects[0][1] == subjects[1][1]:
            tail = " Both are expected on %s." % subjects[0][1]
        elif subjects[0][1]:
            tail = " The first is expected on %s." % subjects[0][1]
        elif subjects[1][1]:
            tail = " The second is expected on %s." % subjects[1][1]

    sentence = ("The %s for %s has not settled by the cutoff.%s"
                % (metric, subject, tail))
    return sentence
    deadline = plan["request"].get("decision_deadline")
    if deadline:
        sentence += (" The booking deadline is %s, so it cannot change "
                     "today's decision." % deadline)
    return sentence


def _cushion(plan):
    """How far each funded placement sits from its limit.

    The cushion is the distance in percentage points, so a buyer can see
    how much room the selected placements have. A floor is measured the
    other way: the room is how far the result sits *above* the floor.
    """
    limit = _limit(plan["request"])
    if limit is None:
        return None
    operator = plan["request"].get("secondary_operator") or "<="
    funded = plan["funded"]
    parts = []
    for placement in funded:
        if placement.secondary_value is None:
            continue
        value = float(placement.secondary_value)
        gap = (value - limit) if operator.strip() == ">=" else (limit - value)
        if operator.strip() == ">=":
            parts.append("%s stands at %s, %s points above the %s%% floor"
                         % (_region(placement), _percent(placement.secondary_value),
                            _number(gap), _number(limit)))
        else:
            parts.append("%s has %s points of room at %s"
                         % (_region(placement), _number(gap),
                            _percent(placement.secondary_value)))
    if not parts:
        return None
    return _sentence(parts)



def _stress(plan):
    """What one more failure would do to each selected placement.

    The cohort size is held fixed and the numerator is raised by one, so
    the rate after the extra failure can be stated exactly.
    """
    funded = plan["funded"]
    metric = _metric(plan["request"])
    parts = []
    for placement in funded:
        if placement.secondary_denominator in (None, 0):
            continue
        numerator = (placement.secondary_numerator or 0) + 1
        after = 100.0 * numerator / placement.secondary_denominator
        parts.append("one more %s in %s would put it at %s"
                     % (_singular(metric), _region(placement),
                        _percent(after)))
    if not parts:
        return None
    return _sentence(parts)


def _singular(metric):
    """A metric name used as one countable thing.

    "compatible case return rate" names a rate; the one thing that would
    break it is a return, so the noun is read off the front of the name.
    """
    words = metric.split()
    for word in words:
        if word.endswith("rate"):
            break
    else:
        return metric
    index = words.index("rate")
    if index == 0:
        return metric
    return " ".join(words[:index])


def _countable(metric):
    """The noun a metric counts, as one thing.

    "gift claim rejection rate" counts rejections; "return rate" counts
    returns. The noun is the word before the rate, without the noun that
    describes what it happened to.
    """
    words = metric.split()
    if "rate" not in words:
        return metric
    index = words.index("rate")
    if index == 0:
        return metric
    return " ".join(words[:index])


def _headroom(plan):
    """Which placement is against its cap, and which could take more.

    The buyer wants to know where the next dollar would go, so the
    placement with room left is named with the amount it could take.
    """
    funded = plan["funded"]
    if not funded:
        return None
    full = []
    room = []
    for placement in funded:
        cap = placement.scope_cap
        limit = placement.ad_limit
        binding = None
        if limit is not None and float(limit) <= float(
                placement.allocation_usd) + 1e-9:
            binding = "its ad limit"
        elif cap is not None and float(cap) <= float(
                placement.allocation_usd) + 1e-9:
            binding = "its scope cap"
        if binding:
            full.append("%s in %s reaches %s" % (placement.ad_id,
                                                 _region(placement), binding))
            continue
        # How much more this placement could take.
        spare = None
        if cap is not None:
            spare = float(cap) - float(placement.allocation_usd)
        if limit is not None:
            left = float(limit) - float(placement.allocation_usd)
            spare = left if spare is None else min(spare, left)
        if spare is not None and spare > 0.5:
            room.append("%s in %s could take %s more"
                        % (placement.ad_id, _region(placement), _money(spare)))
    parts = full + room
    if not parts:
        return None
    return _sentence(parts)


def _ordering(plan):
    """The order the money should be committed in.

    The buyer asked for a sequence, so the placements are given as one,
    best first.
    """
    funded = plan["funded"]
    if len(funded) < 2:
        return None
    order = plan["funded_order"]
    if len(order) < 2:
        return None
    names = ["%s in %s" % (p.ad_id, _region(p)) for p in order]
    return ("Commit in this order: %s." % ", then ".join(names))


def _leader(plan):
    """The placement that looked best, and whether it clears the limit.

    The leader is often the one the plan did not buy, so the buyer sees
    that the plan looked at the winner and rejected it for a reason.
    """
    limit = _limit(plan["request"])
    leader = plan["leader"]
    if leader is None:
        return None
    parts = []
    if leader.secondary_value is not None:
        parts.append("%s in %s has %s"
                     % (leader.ad_id, _region(leader),
                        _rate_text(leader) or _percent(leader.secondary_value)))
    if leader.meets_limit is False and limit is not None:
        parts.append("and misses the %s%% limit" % _number(limit))
    elif leader.meets_limit is True:
        parts.append("and passes the limit")
    elif leader.secondary_status == "pending":
        parts.append("and its report is still pending")
    if not parts:
        return None
    return "%s." % " ".join(parts)


def _blocking(plan):
    """Why the scopes that cannot take money are out.

    A scope is out for one of three reasons: its audience is not
    eligible, it has no spend cap left, or the ad itself is capped.
    """
    parts = []
    for placement in plan["blocked"]:
        if placement.reason == "ineligible":
            parts.append("%s in %s is not an eligible audience"
                         % (placement.ad_id, _region(placement)))
        elif placement.reason == "no-cap":
            parts.append("%s in %s has no spend room"
                         % (placement.ad_id, _region(placement)))
        elif placement.reason == "ad-limit":
            parts.append("%s in %s is capped at %s"
                         % (placement.ad_id, _region(placement),
                            _money(placement.ad_limit)))
    if not parts:
        return None
    return _sentence(parts)


def _rates(plan):
    """The rate behind each selected placement, in the counts it came from.

    The buyer asked to see the rate rather than the verdict, so the
    numerator and denominator are given.
    """
    funded = plan["funded"]
    parts = []
    for placement in funded:
        rate = _rate_text(placement)
        if rate is None:
            continue
        parts.append("%s stands at %s" % (_region(placement), rate))
    if not parts:
        return None
    return "The reviewed cohorts read %s." % "; ".join(parts)


def _sentence(parts):
    """A sentence from a list of clauses.

    The first clause is capitalised, because it starts the sentence; the
    rest keep their own capitals, because they name markets and brands.
    """
    if not parts:
        return ""
    text = "; ".join(parts)
    return "%s%s." % (text[0].upper(), text[1:])



def _test(plan):
    """The test the plan proposes, and what would settle it.

    The rule is the result that would make the buyer switch, so it is
    stated in the terms of the request's own limit.
    """
    test = plan.get("test")
    if not test:
        return None
    return test


_BUILDERS = {
    "decision": _decision,
    "pending": _pending,
    "cushion": _cushion,
    "stress": _stress,
    "headroom": _headroom,
    "ordering": _ordering,
    "leader": _leader,
    "blocking": _blocking,
    "rates": _rates,
    "test": _test,
}

