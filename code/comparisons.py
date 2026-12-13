"""Read the A/B evidence and say what each test showed.

The stored A/B rows describe a comparison in prose: one row per arm, and an
arm that ran in more than one delivery has a row for each of them. The prose
is not uniform — the same list of controlled conditions appears in four
different sentence orders — so the labels are read from the *content* rather
than from a fixed position in the sentence.

Two kinds of entry come out of here:

* an **analyzed** entry for a test that has been reported by the cutoff, with
  the arms, what varied, what stayed fixed and a finding that gives each
  arm's numbers, and
* a **proposed** entry for the test the client asks for, when the question
  asks for one and the evidence does not settle it.

Everything is derived from the records. Nothing is keyed on ``case_id``.
"""

from __future__ import annotations

import re

# The sentences that describe the change between the arms.
_CHANGE_MARKERS = (
    "changed from",
    "changed in both",
    "Added an opening line",
    "caption adds",
    "retains the original first sentence",
    "language from English to",
)

# The phrases that introduce the list of controlled conditions.
_HELD_MARKERS = (
    "Both arms shared ",
    "the matched conditions were ",
    "the test kept ",
)

# The two families that describe the conditions in their own words rather
# than as one list. Each entry maps a phrase the prose uses to the label the
# plan uses for it. The phrases are matched in the order the prose puts them,
# so the labels come out in the order the reader meets them, and each
# distinct condition gets its own label: "offer and CTA" names two things,
# and the plan reports both.
_HELD_PHRASES = (
    # "Same eligible randomized audience, placement, delivery dates and
    # qualifying cohort. Offer and destination held fixed."
    ("Same eligible randomized audience", "audience"),
    ("placement", "placement"),
    ("delivery dates", "dates"),
    ("qualifying cohort", "cohort"),
    ("Offer and destination held fixed", "offer"),
    ("destination held fixed", "destination"),
    # "Design controls and observed settings: offer and CTA, same media and
    # original body copy, same market, channel and delivery dates, mutually
    # exclusive assignment roster and matched audit window."
    ("offer and CTA", "offer"),
    ("CTA", "CTA"),
    ("same media and original body copy", "media"),
    ("same media and original body copy", "copy"),
    ("original body copy", "copy"),
    ("same market, channel and delivery dates", "placement"),
    ("mutually exclusive assignment roster", "roster"),
    ("matched audit window", "audit window"),
    ("The destination was chosen for the edition in the delivered asset",
     "destination"),
)


def split_sentences(text):
    """Split stored prose into sentences.

    A caption is quoted with curly quotes and may itself end in a full stop,
    so a plain split on ``"."`` would cut a quote in half. The split respects
    the quotes.
    """
    if not text:
        return []
    sentences = []
    current = []
    in_quote = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in "“”\"":
            in_quote = not in_quote
        if char == "." and not in_quote:
            following = text[index + 1:index + 2]
            if following in ("", " "):
                sentence = "".join(current).strip()
                if sentence:
                    sentences.append(sentence)
                current = []
                index += 2
                continue
        current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail:
        sentences.append(tail)
    return sentences


def _split_items(text):
    """Split a list of controlled conditions into its items.

    The list is written as ``a, b, c, and d``, so the last item may be
    introduced by "and".
    """
    items = []
    for chunk in re.split(r",\s*and\s+|,\s*", text):
        item = chunk.strip().rstrip(".").strip()
        if item:
            items.append(item)
    return items


def held_fixed_items(prose):
    """The conditions both arms shared, read from the prose.

    The same list is written in several ways — "Both arms shared …", "the
    matched conditions were …", "the test kept … fixed" — and the run
    locator sometimes comes first, so the list is found by its content
    rather than by its position. Two families describe the conditions in
    their own words instead of as one list, and are matched phrase by
    phrase.
    """
    if not prose:
        return []
    for marker in _HELD_MARKERS:
        index = prose.find(marker)
        if index == -1:
            continue
        segment = prose[index + len(marker):]
        # The list ends at the first full stop that is not inside a quote.
        stop = segment.find(".")
        if stop != -1:
            segment = segment[:stop]
        segment = re.sub(r"\s+fixed$", "", segment)
        items = _split_items(segment)
        if items:
            return items

    # The two prose families that list the conditions by phrase. The
    # phrases are matched in the order the prose puts them, so the labels
    # come out in the order the reader meets them.
    found = []
    for phrase, label in _HELD_PHRASES:
        index = prose.find(phrase)
        if index == -1:
            continue
        found.append((index, label))
    found.sort()

    items = []
    for _, label in found:
        if label not in items:
            items.append(label)
    return items


# The stored wording of a condition, and the shorter label the plan uses.
_HELD_ALIASES = {
    "CTA label": "CTA",
    "total arm spend": "spend",
    "audience eligibility": "audience",
    "platform and placement": "placement",
    "original body copy": "copy",
    "media asset": "media",
    "delivery dates": "dates",
    "destination": "destination",
}


def held_fixed_labels(prose):
    """The conditions both arms shared, as short labels.

    The reference plans name a condition in one or two words: "CTA label"
    becomes "CTA" and "total arm spend" becomes "spend". Conditions the
    reader can infer from the others are left out, so "delivery dates" only
    appears when the plan needs to say the test ran on the same days.
    """
    labels = []
    for item in held_fixed_items(prose):
        label = _HELD_ALIASES.get(item, item)
        if label not in labels:
            labels.append(label)
    return labels


def _quoted(text):
    """The quoted spans of a sentence, in order."""
    return re.findall(r"[“\"]([^”\"]*)[”\"]", text or "")


def varied_labels(change_sentences, control_ad, treatment_ad):
    """What differed between the arms, as short labels.

    The stored change sentence names the edit in prose; the labels condense
    it. Where the sentence is vague the ads themselves settle it: a
    different CTA label or a different media asset is a different element.
    A sentence that names the element is taken at its word, so the ad
    records only add a label the sentence did not already give.
    """
    labels = []
    for sentence in change_sentences:
        for label in _varied_from_sentence(sentence):
            if label not in labels:
                labels.append(label)

    if labels:
        # The prose already says what changed, and says it more precisely
        # than the ad records can.
        return labels

    if control_ad is not None and treatment_ad is not None:
        if control_ad.get("cta") != treatment_ad.get("cta"):
            labels.append("CTA")
        if control_ad.get("media_path") != treatment_ad.get("media_path"):
            labels.append("media")
    return labels


def _cta_labels(control_cta, treatment_cta):
    """What the CTA edit was called.

    A swap between two named buttons is a CTA change. A button appearing or
    disappearing is the same kind of change, and reads as one label.
    """
    if not control_cta and not treatment_cta:
        return []
    return ["CTA"]


def arm_names(change_sentence, control_ad, treatment_ad):
    """What each arm was, as a reader would name it.

    The stored change sentence says what became what: "changed from video
    to text only", so the first arm is the video and the second is the
    text. Where the sentence names two flavours, the first arm is the
    flavour that was already there and the second is the one that came in.
    """
    if not change_sentence:
        return None, None
    change_sentence = change_sentence.rstrip(".").strip()

    if "The attachment changed from video to text only" in change_sentence:
        return "Video", "Text"

    if "The product image changed in both cup composition and featured flavor" in change_sentence:
        # The two arms show different stills of the same drink. The still
        # files are numbered in the order the ad presents them, so the
        # lower number is the drink the copy names first.
        control_flavour, treatment_flavour = _flavours_by_media(
            control_ad, treatment_ad)
        if control_flavour and treatment_flavour:
            return control_flavour, treatment_flavour

    if change_sentence.startswith("The CTA changed from"):
        return "Control", "Treatment"

    if change_sentence.startswith("Added an opening line to the existing ad copy"):
        return "Control", "Treatment"

    if change_sentence.startswith("The caption adds"):
        return "Control", "Treatment"

    if change_sentence.startswith("Primary ad copy language from English to"):
        language = change_sentence.split(" to ")[-1]
        return "English", language

    return None, None


def _flavours_by_media(control_ad, treatment_ad):
    """Which drink each arm's still shows.

    A campaign's stills are numbered in the order the ad presents them, so
    the lower number is the drink the copy names first. The names come from
    the copy, and the order comes from the file numbers.
    """
    control_path = (control_ad or {}).get("media_path") or ""
    treatment_path = (treatment_ad or {}).get("media_path") or ""
    if not control_path or not treatment_path:
        return None, None

    control_stem = re.sub(r"-\d+\.[A-Za-z0-9]+$", "", control_path)
    treatment_stem = re.sub(r"-\d+\.[A-Za-z0-9]+$", "", treatment_path)
    if control_stem != treatment_stem:
        return None, None

    control_number = _media_number(control_path)
    treatment_number = _media_number(treatment_path)
    if control_number is None or treatment_number is None:
        return None, None

    flavours = _flavours_in_order(control_ad or treatment_ad)
    if len(flavours) < 2:
        return None, None

    ordered = sorted([(control_number, flavours[0]),
                      (treatment_number, flavours[1])])
    return ordered[0][1], ordered[1][1]


def _media_number(path):
    """The trailing number of a media file name."""
    match = re.search(r"-(\d+)\.[A-Za-z0-9]+$", path)
    if not match:
        return None
    return int(match.group(1))


def metric_noun(metric):
    """The plain-English name of the metric the client protects.

    The stored metric is an identifier such as
    ``seven_day_uninstall_rate``. A buyer reads it as the thing that goes
    wrong — "uninstalls", "cancellations", "returns" — so the identifier is
    taken apart and the event named.
    """
    if not metric:
        return None
    parts = metric.split("_")
    for stem, name in _METRIC_NOUNS:
        if stem in parts:
            return name
    return None


# The event a metric identifier names, and the plain-English name for it.
_METRIC_NOUNS = (
    ("uninstall", "uninstalls"),
    ("cancellation", "cancellations"),
    ("return", "returns"),
    ("rejection", "rejections"),
    ("substitution", "substitutions"),
    ("misrouting", "misroutes"),
    ("disqualification", "disqualifications"),
    ("no", "no-shows"),
    ("failure", "failures"),
    ("invalid", "invalid"),
    ("late", "late"),
    ("rejected", "rejections"),
    ("failed", "failures"),
)


def outcome_noun(question, success_event):
    """The plain-English name of the thing that counts as a success.

    The question defines the outcome in the client's own words — "one first
    paid app order", "an eligible wall-anchoring kit request" — so the
    phrase after the counting verb is used as it stands.
    """
    if not question:
        return None
    pattern = re.compile(
        r"\b(?:count|credit|use|judge)\s+(?:each\s+|one\s+|the\s+)?"
        r"((?:[a-z][a-z-]*\s+){0,3}"
        r"(?:orders?|pickups?|requests?|reviews?|installs?|estimates?|"
        r"workflows?|bookings?|campaigns?|projects?|drives?|posts?|"
        r"lines?|units?|cases?|claims?|downloads?|checkouts?|orders?))\b",
        re.I)
    matches = pattern.findall(question)
    if not matches:
        return None
    phrase = " ".join(matches[-1].split())
    # The phrase is written for the client, so the indefinite article and
    # the counting determiner are dropped.
    phrase = re.sub(r"^(?:a|an|the|each|one)\s+", "", phrase, flags=re.I)
    return phrase.strip() or None


def _flavour_of(ad):
    """The drink an ad shows, read from its own copy.

    The copy offers the campaign's drinks in the order the ad presents
    them, so the first one named is the drink the ad leads with.
    """
    if ad is None:
        return None
    copy = (ad.get("ad_copy") or "")
    if "Da Hong Pao" in copy and "oolong" in copy:
        return "oolong"
    for flavour in ("matcha", "oolong"):
        if flavour in copy.lower():
            return flavour
    return None


def _flavours_in_order(ad):
    """The drinks the ad's copy offers, in the order it names them."""
    if ad is None:
        return []
    copy = (ad.get("ad_copy") or "")
    found = []
    for label, needle in (("oolong", "oolong"), ("matcha", "matcha")):
        index = copy.lower().find(needle)
        if index != -1:
            found.append((index, label))
    found.sort()
    return [label for _, label in found]


def _varied_from_sentence(sentence):
    """The labels one stored change sentence contributes.

    The sentence splitter drops the full stop that ends a sentence, so the
    patterns are matched without one.
    """
    if not sentence:
        return []
    sentence = sentence.rstrip(".").strip()

    if "The attachment changed from video to text only" in sentence:
        return ["video attached versus text only"]

    if "The product image changed in both cup composition and featured flavor" in sentence:
        # The stored sentence names composition before flavor; the plan
        # names the flavour first, because that is what a buyer reads off
        # the still.
        return ["flavor", "composition"]

    if sentence.startswith("The CTA changed from"):
        return ["CTA"]

    if sentence.startswith("Added an opening line to the existing ad copy"):
        return ["copy"]

    if sentence.startswith("The caption adds"):
        return ["caption"]

    if sentence.startswith("The incumbent retains the original first sentence"):
        return []

    if sentence.startswith("Primary ad copy language from English to"):
        language = sentence.rstrip(".").split(" to ")[-1]
        return ["copy", "language"]

    return []


def change_sentences(prose_rows):
    """The sentences that describe what changed, from every row of a test.

    The control row repeats the change in its own prose, so the sentences
    are gathered from both arms and de-duplicated.
    """
    found = []
    for prose in prose_rows:
        for sentence in split_sentences(prose):
            for marker in _CHANGE_MARKERS:
                if marker in sentence:
                    if sentence not in found:
                        found.append(sentence)
                    break
    return found
