"""No Christmas picks once Christmas is over. Christmas movies, discs, records, lights, markets and gift sets
are only recommended from November 1 through December 25; the rest of the year they are dropped.

Taking down the tree is still useful after the 25th, so tree recycling and drop-offs are kept.
"""
import datetime as dt
import json
import re

CHRISTMAS = re.compile(
    r"christmas|x-?mas\b|\bsanta\s*claus|\bsanta'?s\b|\bsanta\b(?!\s+(?:cruz|fe|monica|barbara|clara|rosa|ana|anita|"
    r"maria|catalina|cecilia|teresa|paula|lucia|ynez|inez)\b)|\bst\.? nick|nutcracker|grinch|\byule|mistletoe|"
    r"reindeer|rudolph|north pole|\bsleigh|jingle bell|\bcarol(?:s|ing|ers)\b|"
    r"\bholidays?\s+(?:lights?|light show|market|bazaar|gifts?|gift sets?|shows?|concerts?|train|trees?|part(?:y|ies)|"
    r"specials?|sweaters?|cookies?|editions?|season(?:al)?|classics?|movies?|films?|albums?|music|songs?|"
    r"spectacular|festival|fair|brunch|menu|drinks?|cocktails?|pop-?up|outings?|events?|sipper|cheer|spirit)\b|"
    r"\bhome for the holidays\b|\bholiday-themed\b|festival of (?:lights|trees)|tree lighting|"
    r"home alone|polar express|wonderful life|miracle on 34th|love actually|scrooge|frosty the|\belf\b(?=\s*(?:\(|4k|$))|"
    r"winter wonderland|zoolights|peacock lane|christmas ships?|gingerbread|\bstocking stuffers?\b|\belf on\b",
    re.I)
# Dealing with the tree after the 25th is a chore worth knowing about, not a Christmas pick.
TREE_CHORE = re.compile(r"\btrees?\b[^.]{0,40}\b(?:recycl|drop[- ]?off|pick[- ]?up|collection|chipp|biochar|compost)|"
                        r"\b(?:recycl|drop[- ]?off|pick[- ]?up|collect|chipp)\w*[^.]{0,40}\btrees?\b", re.I)

# Fields that aren't shown as words (links, ids), and the source list an item cites.
SKIP_KEYS = {"url", "link", "href", "image", "poster", "id", "sources", "source_url", "where_to_buy"}


def in_season(day):
    """True from November 1 through December 25, when Christmas picks are welcome."""
    return day.month == 11 or (day.month == 12 and day.day <= 25)


def _text(x):
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        return " ".join(_text(v) for k, v in x.items() if k not in SKIP_KEYS)
    if isinstance(x, list):
        return " ".join(_text(v) for v in x)
    return ""


def is_christmas(x):
    """True when an item (a string, or a dict or list of them) is a Christmas pick."""
    t = _text(x)
    return bool(CHRISTMAS.search(t)) and not TREE_CHORE.search(t)


ITEM_KEYS = ("title", "name", "headline", "album", "show", "event")


def scrub(data, day):
    """Outside the season, drops every listed item (a dict with a title or name, in a list) that is a Christmas
    pick, at any depth. Returns the data unchanged in season."""
    if in_season(day):
        return data
    return _scrub(data)


def _scrub(data):
    if isinstance(data, dict):
        return {k: (v if k in SKIP_KEYS else _scrub(v)) for k, v in data.items()}
    if isinstance(data, list):
        out = []
        for v in data:
            if isinstance(v, dict) and any(k in v for k in ITEM_KEYS) and is_christmas(v):
                continue
            out.append(_scrub(v))
        return out
    return data


if __name__ == "__main__":
    # python -m solar.season web/kids.json ...: drops Christmas picks from list files in place, after the 25th.
    import sys
    today = dt.date.today()
    for path in sys.argv[1:]:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        clean = scrub(data, today)
        if clean != data:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(clean, indent=2, ensure_ascii=False) + "\n")
            print(f"{path}: dropped Christmas picks")
