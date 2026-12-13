"""Turn the stored identifiers into the words a buyer would read.

The records name things in code: ``cost_per_outcome``,
``confirmed_eligible_kit_request``, ``seven_day_uninstall_rate``. The plan
has to speak the buyer's language, so the words are rebuilt from the
identifier.

Two kinds of compound are written with a hyphen — "no-show", "test-mode" —
because that is how the compound is spelled in English. The rest are
written with spaces.
"""

from __future__ import annotations

import re

# The compounds English writes as one word.
_COMPOUNDS = (
    "no-show",
    "test-mode",
    "in-store",
    "two-channel",
    "seven-day",
    "first-order",
    "follow-up",
    "cross-post",
    "walk-in",
    "on-site",
    "add-on",
    "trade-in",
)

# The words that keep their own capital, because they are names.
_CAPITALISED = (
    "creme bar",
    "fold8",
    "air monarch iv",
    "chatgpt",
    "e tech",
)

# The brands that keep their own capital.
_BRANDS = (
    "chagée",
    "starbucks",
    "ikea",
    "target",
    "nvidia",
    "barnes & noble",
    "ramp",
    "fanout",
    "red bull",
    "amul",
    "renault",
    "amazon grocery",
    "flipkart",
    "nike",
    "puma",
    "jbl",
    "bose",
    "hershey",
    "linkedin",
    "cursor",
    "github",
    "meesho",
    "hitachi",
    "toyota",
    "zappos",
    "pepsi",
    "disney",
    "microsoft",
    "salesforce",
    "adobe",
    "spotify",
)


def words(identifier):
    """An identifier as the words a buyer would read.

    ``confirmed_eligible_kit_request`` becomes
    "confirmed eligible kit request". A compound English spells as one
    word keeps its hyphen, and a brand keeps its capital.
    """
    if not identifier:
        return ""
    text = str(identifier).replace("_", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""

    for compound in _COMPOUNDS:
        text = re.sub(r"\b%s\b" % re.escape(compound.replace("-", r"\s+")),
                      compound, text, flags=re.I)

    for name in _CAPITALISED:
        text = re.sub(r"\b%s\b" % re.escape(name), name, text, flags=re.I)

    for brand in _BRANDS:
        text = re.sub(r"\b%s\b" % re.escape(brand), brand.title(),
                      text, flags=re.I)

    return text


def phrase(identifier):
    """An identifier as a sentence phrase, with its first letter capital.

    ``kit_request_rejection_rate`` becomes
    "Kit request rejection rate".
    """
    text = words(identifier)
    if not text:
        return ""
    return text[0].upper() + text[1:]
