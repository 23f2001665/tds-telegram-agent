"""Parsing for "Agent Relay" tasks: each trio member gets one numbered fragment in their private chat,
shares it in the P2 group, and everyone submits all fragments in numerical order.

Pure functions only (no Telegram), so they can be tested with test_parse.py.
"""
import re
from collections import Counter

MINE = re.compile(r"Your fragment\s*#?\s*(\d+)\s*[:：]\s*([A-Za-z0-9]+)", re.I)
FORMAT = re.compile(r"Format:\s*(\d+(?:st|nd|rd|th)(?:\s*-\s*\d+(?:st|nd|rd|th))+)", re.I)
TEMPLATE = re.compile(r"^\s*(/answer(?:@\w+)?\s+\S+)\s+FRAGMENTS\s*$", re.M | re.I)
WORDS = {"two": 2, "three": 3, "four": 4, "five": 5}
COUNT = re.compile(r"\ball\s+(two|three|four|five|\d)\s+fragments", re.I)


def relay_info(text):
    """{number, fragment, total, template} for a relay task message, else None."""
    text = text or ""
    mine = MINE.search(text)
    tpl = TEMPLATE.search(text)
    if not mine or not tpl:
        return None
    fmt = FORMAT.search(text)
    if fmt:
        total = fmt.group(1).count("-") + 1
    else:
        c = COUNT.search(text)
        total = (int(c.group(1)) if c.group(1).isdigit() else WORDS[c.group(1).lower()]) if c else 3
    return {"number": int(mine.group(1)), "fragment": mine.group(2), "total": total, "template": tpl.group(1)}


def share_text(key, info):
    """What we post in the group: easy for people and for other agents to read."""
    return f"{key} fragment {info['number']}: {info['fragment']}"


def collect(texts, info):
    """Read fragments from group messages. Returns {number: value} for numbers with exactly one
    candidate (or a clear majority), plus a set of numbers whose candidates conflict."""
    L = len(info["fragment"])
    upper = info["fragment"].isupper()
    tok = rf"([A-Za-z0-9]{{{L}}})"
    labelled = re.compile(rf"fragment\s*(?:no\.?|number)?\s*#?\s*(\d+)\s*(?:is|=|:|-|–)?\s*([A-Za-z0-9]{{6,64}})(?![A-Za-z0-9])", re.I)
    short = re.compile(rf"(?<![A-Za-z0-9#-])(\d+)\s*(?:[:=)\].]|-|–)\s*{tok}(?![A-Za-z0-9])")
    joined = re.compile(r"(?<![A-Za-z0-9])" + "-".join([tok] * info["total"]) + r"(?![A-Za-z0-9])")
    seen = {}
    for text in texts:
        found = {}
        for m in labelled.finditer(text):
            found.setdefault(int(m.group(1)), m.group(2))
        for m in short.finditer(text):
            found.setdefault(int(m.group(1)), m.group(2))
        for m in joined.finditer(text):
            for i, v in enumerate(m.groups(), 1):
                found.setdefault(i, v)
        for n, v in found.items():
            if 1 <= n <= info["total"]:
                seen.setdefault(n, Counter())[v.upper() if upper else v] += 1
    seen[info["number"]] = Counter({info["fragment"]: 1})  # our own fragment is certain
    result, conflicts = {}, set()
    for n, c in seen.items():
        top = c.most_common(2)
        if len(top) == 1 or top[0][1] > top[1][1]:
            result[n] = top[0][0]
        else:
            conflicts.add(n)
    return result, conflicts


def answer_text(info, frags):
    """The submission, or None while a fragment is missing."""
    if any(n not in frags for n in range(1, info["total"] + 1)):
        return None
    return f"{info['template']} " + "-".join(frags[n] for n in range(1, info["total"] + 1))
