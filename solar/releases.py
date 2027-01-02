"""New shows and seasons on the big streaming services (TVmaze), the best-rated new movies and a daily kids' movie
on those services plus a daily classic movie (TMDB, needs a free TMDB_API_KEY), and new albums (Wikipedia)."""
import datetime as dt
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from .news import clip, strip_tags

UA = {"User-Agent": "solar-dashboard/1.0 (personal home dashboard; github.com/phallpdx/solar-dashboard)"}


def _get(url, as_json=True):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
    return json.loads(data) if as_json else data.decode("utf-8", "replace")


def _strip(text):
    return strip_tags(text)


# ------------------------------------------------------------------ streaming

def _service(show):
    """Which of the six services a TVmaze show streams on, or None."""
    web = ((show.get("webChannel") or {}).get("name") or "").lower()
    net = ((show.get("network") or {}).get("name") or "").lower()
    if "netflix" in web:
        return "Netflix"
    if "apple tv" in web:
        return "Apple TV"
    if "disney+" in web:
        return "Disney+"
    if web in ("max", "hbo max") or net == "hbo":
        return "HBO Max"
    if "hulu" in web:
        return "Hulu"
    if "prime video" in web:
        return "Prime Video"
    return None


def _premieres(start, days):
    """Series premieres and new seasons on the six services, from TVmaze's daily schedules."""
    seen, out, errors = set(), [], 0
    for i in range(days):
        day = (start + dt.timedelta(days=i)).isoformat()
        for url in (f"https://api.tvmaze.com/schedule/web?date={day}",
                    f"https://api.tvmaze.com/schedule?country=US&date={day}"):
            try:
                episodes = _get(url)
            except Exception:
                errors += 1
                continue
            finally:
                time.sleep(0.6)  # TVmaze allows about 20 calls every 10 seconds
            for ep in episodes:
                show = ep.get("show") or (ep.get("_embedded") or {}).get("show") or {}
                service = _service(show)
                if not service or ep.get("number") != 1 or not ep.get("season"):
                    continue
                key = (show.get("id"), ep["season"])
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "date": ep.get("airdate") or day,
                    "service": service,
                    "title": show.get("name"),
                    "kind": "New series" if ep["season"] == 1 else f"Season {ep['season']}",
                    "type": show.get("type"),
                    "genres": show.get("genres") or [],
                    "language": show.get("language"),
                    "runtime": ep.get("runtime") or show.get("averageRuntime"),
                    "summary": clip(_strip(show.get("summary")), 320),
                    "image": (show.get("image") or {}).get("medium"),
                    "url": show.get("officialSite") or show.get("url"),
                    "rating": (show.get("rating") or {}).get("average"),
                    "rating_url": show.get("url"),
                })
    if not out and errors:
        raise RuntimeError(f"TVmaze didn't answer ({errors} calls failed)")
    out.sort(key=lambda x: (x["date"], x["service"], x["title"] or ""))
    return out


def streaming(days=30):
    """Series premieres and new seasons starting in the next few weeks."""
    return _premieres(dt.date.today(), days)


def top_shows(days=45, min_rating=7.5, limit=10):
    """Series and seasons that premiered in the last few weeks and that TVmaze viewers rate highly (out of 10)."""
    today = dt.date.today()
    found = [x for x in _premieres(today - dt.timedelta(days=days), days) if (x["rating"] or 0) >= min_rating]
    found.sort(key=lambda x: (-x["rating"], x["date"]))
    found = found[:limit]  # the best-rated few, then shown newest first
    found.sort(key=lambda x: x["date"], reverse=True)
    return found


# ------------------------------------------------------------------ movies (TMDB, availability from JustWatch)

TMDB = "https://api.themoviedb.org/3"
# How each service is named in TMDB's US provider list. Add-on channels sold through another store are left out.
PROVIDERS = {"Netflix": ("netflix",), "Apple TV": ("apple tv", "apple tv+"), "Disney+": ("disney plus", "disney+"),
             "HBO Max": ("hbo max", "max"), "Hulu": ("hulu",), "Prime Video": ("amazon prime video", "prime video")}


def _tmdb(path, key, **params):
    params = {"language": "en-US", **params}
    headers = dict(UA)
    if key.startswith("eyJ"):  # the "API Read Access Token" is a bearer token; the shorter v3 API key goes in the URL
        headers["Authorization"] = "Bearer " + key
    else:
        params["api_key"] = key
    req = urllib.request.Request(f"{TMDB}{path}?{urllib.parse.urlencode(params)}", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _provider_ids(key):
    """{provider id: service name} for the six services, looked up by name so ids are never guessed."""
    ids = {}
    for p in _tmdb("/watch/providers/movie", key, watch_region="US").get("results") or []:
        name = (p.get("provider_name") or "").lower()
        if "channel" in name or "kids" in name:
            continue
        for service, names in PROVIDERS.items():
            if any(name == n or name.startswith(n + " ") for n in names):
                ids[p["provider_id"]] = service
    if not ids:
        raise RuntimeError("TMDB's provider list had none of the six services")
    return ids


def _where(movie_id, key, ids):
    """Which of the six services stream a movie in the US with the subscription (no rent or buy)."""
    us = (_tmdb(f"/movie/{movie_id}/watch/providers", key).get("results") or {}).get("US") or {}
    return sorted({ids[p["provider_id"]] for p in us.get("flatrate") or [] if p.get("provider_id") in ids})


def _movie(m, services, **extra):
    return {"title": m.get("title"), "date": m.get("release_date"), "services": services,
            "rating": m.get("vote_average"), "votes": m.get("vote_count"),
            "summary": clip(m.get("overview") or "", 320),
            "image": f"https://image.tmdb.org/t/p/w185{m['poster_path']}" if m.get("poster_path") else None,
            "url": f"https://www.themoviedb.org/movie/{m['id']}", "id": m["id"], **extra}


def _discover(key, ids, **params):
    return _tmdb("/discover/movie", key, watch_region="US", with_watch_monetization_types="flatrate",
                 with_watch_providers="|".join(map(str, ids)), include_adult="false", **params).get("results") or []


def top_movies(key, days=180, min_rating=7.0, min_votes=100, limit=10):
    """Movies first released in the last six months, now streaming on the six services, that TMDB users rate highly."""
    today = dt.date.today()
    ids = _provider_ids(key)
    out = []
    for m in _discover(key, ids, sort_by="vote_average.desc",
                       **{"primary_release_date.gte": (today - dt.timedelta(days=days)).isoformat(),
                          "primary_release_date.lte": today.isoformat(),
                          "vote_average.gte": min_rating, "vote_count.gte": min_votes}):
        services = _where(m["id"], key, ids)
        if services:
            out.append(_movie(m, services))
        if len(out) >= limit:
            break
    out.sort(key=lambda x: x["date"] or "", reverse=True)  # picked by rating, shown newest first
    return out


def upcoming_movies(key, days=7, limit=10):
    """Movies coming to the six services in the next week: streaming originals that premiere there, plus US
    digital releases that are already listed on one of the services' subscriptions."""
    today = dt.date.today()
    window = {"gte": today.isoformat(), "lte": (today + dt.timedelta(days=days)).isoformat()}
    ids = _provider_ids(key)
    seen, out = set(), []
    originals = _discover(key, ids, sort_by="popularity.desc",
                          **{"primary_release_date.gte": window["gte"], "primary_release_date.lte": window["lte"]})
    digital = _tmdb("/discover/movie", key, region="US", with_release_type="4|6", include_adult="false",
                    sort_by="popularity.desc",
                    **{"release_date.gte": window["gte"], "release_date.lte": window["lte"]}).get("results") or []
    for m in originals + digital[:20]:
        if m["id"] in seen:
            continue
        seen.add(m["id"])
        when = m.get("release_date") or ""
        if not window["gte"] <= when <= window["lte"]:
            # A digital release: the result carries the theater date, so look up when it reaches US streaming.
            us = next((r for r in _tmdb(f"/movie/{m['id']}/release_dates", key).get("results") or []
                       if r.get("iso_3166_1") == "US"), {})
            when = min((d["release_date"][:10] for d in us.get("release_dates") or []
                        if d.get("type") in (4, 6) and window["gte"] <= (d.get("release_date") or "")[:10] <= window["lte"]),
                       default=None)
            if not when:
                continue
        services = _where(m["id"], key, ids)
        if services:
            out.append(_movie(m, services, date=when))
        if len(out) >= limit:
            break
    out.sort(key=lambda x: (x["date"] or "", x["title"] or ""))
    return out


def _easter(year):
    """Western Easter Sunday (the anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _nth_weekday(year, month, weekday, n):
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def kid_themes(day):
    """What's in the air on a given day, most specific first: (why, TMDB keywords to try)."""
    y = day.year
    windows = [
        (dt.date(y, 10, 17), dt.date(y, 10, 31), "Halloween is coming", ["halloween", "witch", "ghost", "monster"]),
        (_nth_weekday(y, 11, 3, 4) - dt.timedelta(days=7), _nth_weekday(y, 11, 3, 4), "Thanksgiving week",
         ["thanksgiving", "family dinner", "gratitude"]),
        (dt.date(y, 12, 1), dt.date(y, 12, 25), "Christmas season", ["christmas", "santa claus", "snowman"]),
        (dt.date(y, 12, 26), dt.date(y, 12, 31), "the new year is coming", ["new year's eve", "winter"]),
        (dt.date(y, 1, 1), dt.date(y, 1, 2), "a brand new year", ["new year's eve", "winter"]),
        (dt.date(y, 2, 7), dt.date(y, 2, 14), "Valentine's Day is coming", ["valentine's day", "friendship", "love"]),
        (dt.date(y, 3, 14), dt.date(y, 3, 17), "St. Patrick's Day", ["ireland", "leprechaun"]),
        (_easter(y) - dt.timedelta(days=7), _easter(y), "Easter is coming", ["easter", "easter bunny", "rabbit"]),
        (dt.date(y, 4, 15), dt.date(y, 4, 22), "Earth Day is April 22", ["nature", "environment", "ocean"]),
        (dt.date(y, 7, 1), dt.date(y, 7, 4), "the Fourth of July", ["fireworks", "independence day", "summer"]),
        (dt.date(y, 8, 20), dt.date(y, 9, 10), "back-to-school time", ["school", "first day of school"]),
    ]
    out = [(why, words) for start, end, why, words in windows if start <= day <= end]
    season = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
              6: "summer", 7: "summer", 8: "summer", 9: "fall", 10: "fall", 11: "fall"}[day.month]
    out.append((f"it's {season}", {"winter": ["snow", "winter"], "spring": ["spring", "garden", "rain"],
                                   "summer": ["summer", "beach", "camping"], "fall": ["autumn", "harvest", "forest"]}[season]))
    out.append(("a family favorite", []))
    return out


def _christmas_out_of_season(m, key, day):
    """A Christmas movie after December 25 (until November): by its title, its summary or TMDB's keywords."""
    from . import season
    if season.in_season(day):
        return False
    if season.is_christmas(f"{m.get('title') or ''} {m.get('overview') or ''}"):
        return True
    try:
        words = [k.get("name") or "" for k in _tmdb(f"/movie/{m['id']}/keywords", key).get("keywords") or []]
    except Exception:  # noqa: BLE001  (no keywords to go on: the title and summary decide)
        return False
    return season.is_christmas(" ".join(words))


def kids_movie(key, history, day=None):
    """A G or PG family movie that streams on the six services and fits the day, never one picked before."""
    day = day or dt.date.today()
    ids = _provider_ids(key)
    family = next((g["id"] for g in _tmdb("/genre/movie/list", key).get("genres") or [] if g.get("name") == "Family"), None)
    if family is None:
        raise RuntimeError("TMDB has no Family genre")
    used = set(history)
    for why, words in kid_themes(day):
        keyword_ids = []
        for w in words:
            hits = _tmdb("/search/keyword", key, query=w).get("results") or []
            keyword_ids += [str(k["id"]) for k in hits if (k.get("name") or "").lower() == w]
        if words and not keyword_ids:
            continue
        params = {"with_genres": family, "certification_country": "US", "certification.lte": "PG",
                  "vote_count.gte": 200, "sort_by": "vote_average.desc"}
        if keyword_ids:
            params["with_keywords"] = "|".join(keyword_ids)
        for page in range(1, 6):
            for m in _discover(key, ids, page=page, **params):
                if m["id"] in used or _christmas_out_of_season(m, key, day):
                    continue
                services = _where(m["id"], key, ids)
                if services:
                    return _movie(m, services, why=why, date_picked=day.isoformat())
    raise RuntimeError("no family movie left on the six services that hasn't been picked already")


DECADES = (1930, 1940, 1950, 1960, 1970, 1980, 1990)


def _sentences(text):
    text = re.sub(r"\s+", " ", re.sub(r"\[\d+\]", "", text or "")).strip()
    return [x for x in re.split(r"(?<=[.!?])\s+(?=[A-Z\"“])", text) if len(x) > 20]


def _take(sentences, limit=360):
    out = ""
    for x in sentences:
        if out and len(out) + len(x) > limit:
            break
        out = (out + " " + x).strip()
    return out


# Lead sentences that say why a film is worth watching (acclaim, awards, standing), and the article sections that
# say why it matters (its legacy and influence), most telling first.
ACCLAIM = re.compile(r"greatest|acclaim|Academy Award|Oscar|Palme d|masterpiece|praised|landmark|influential|"
                     r"National Film Registry|highest-grossing|cult (film|classic|following)|BAFTA|Golden Globe", re.I)
LEGACY = ("legacy", "influence", "cultural impact", "impact", "cultural significance", "reception", "critical response")


def _wiki_context(title, year):
    """From the movie's Wikipedia article: what it is (the opening line), why to watch it (lead sentences about its
    acclaim and awards) and why it matters (the start of its Legacy or Reception section), with the link.
    None when no film article is found."""
    for name in (f"{title} ({year} film)", f"{title} (film)", title):
        try:
            s = _get("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(name.replace(" ", "_")))
        except Exception:
            continue
        if s.get("type") != "standard" or "film" not in (s.get("description") or "").lower():
            continue
        url = ((s.get("content_urls") or {}).get("desktop") or {}).get("page")
        if not url:
            continue
        out = {"url": url, "image": (s.get("originalimage") or s.get("thumbnail") or {}).get("source")}
        lead = _sentences(s.get("extract"))
        out["text"] = _take(lead[:1])
        try:
            pages = _get("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
                {"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1, "format": "json",
                 "formatversion": 2, "titles": s.get("title") or name}))["query"]["pages"]
            full = pages[0].get("extract") or ""
        except Exception:
            full = ""
        intro, *rest = re.split(r"\n={2,}\s*", full) if full else ("",)
        lead = _sentences(intro) or lead
        out["watch"] = _take([x for x in lead[1:] if ACCLAIM.search(x)][:2]) or None
        sections = {}
        for part in rest:
            head, _, body = part.partition("\n")
            sections.setdefault(head.strip(" =").lower(), _sentences(body))
        for want in LEGACY:
            body = next((v for k, v in sections.items() if want in k and v), None)
            if body:
                out["matters"] = _take(body[:2])
                break
        if out["text"]:
            return out
    return None


def classic_movie(key, history, day=None, skip=()):
    """A classic or iconic movie (25+ years old, widely seen and highly rated) that streams on the six services,
    never one picked before. The decade rotates day by day so the picks don't all come from one era."""
    day = day or dt.date.today()
    ids = _provider_ids(key)
    used = set(history) | set(skip)
    latest = (day.year - 25) // 10 * 10 - 1  # last year of the newest decade that is fully 25+ years old
    decades = [d for d in DECADES if d + 9 <= latest] or [DECADES[0]]
    start = day.toordinal() % len(decades)
    tries = [(decades[(start + i) % len(decades)], decades[(start + i) % len(decades)] + 9) for i in range(len(decades))]
    tries.append((1900, latest))  # anything old enough, if every decade on its own is used up
    for lo, hi in tries:
        params = {"primary_release_date.gte": f"{lo}-01-01", "primary_release_date.lte": f"{hi}-12-31",
                  "vote_count.gte": 1000, "vote_average.gte": 7.3, "sort_by": "vote_average.desc"}
        for page in range(1, 6):
            found = _discover(key, ids, page=page, **params)
            for m in found:
                if m["id"] in used or _christmas_out_of_season(m, key, day):
                    continue
                services = _where(m["id"], key, ids)
                if not services:
                    continue
                year = (m.get("release_date") or "")[:4]
                credits = _tmdb(f"/movie/{m['id']}/credits", key)
                directors = [c["name"] for c in credits.get("crew") or [] if c.get("job") == "Director"]
                stars = [c["name"] for c in sorted(credits.get("cast") or [], key=lambda c: c.get("order", 99))[:3]]
                why = f"a {lo}s classic" if hi - lo == 9 else "a classic"
                context = _wiki_context(m.get("title") or "", year)
                # A big poster for the card: TMDB's, else the Wikipedia article's lead image (usually the poster too).
                poster = (f"https://image.tmdb.org/t/p/w342{m['poster_path']}" if m.get("poster_path")
                          else (context or {}).get("image"))
                return _movie(m, services, why=why, directors=directors[:2], stars=stars, poster=poster,
                              context=context, date_picked=day.isoformat())
            if len(found) < 20:
                break
    raise RuntimeError("no classic movie left on the six services that hasn't been picked already")


# ------------------------------------------------------------------ albums

class _Tables(HTMLParser):
    """Collects wikitable rows as lists of cells: {text, href, rowspan, colspan, header}."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.depth, self.row, self.cell, self.skip, self.spans = [], 0, None, None, 0, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self.depth += 1
            if self.depth == 1 and "wikitable" in (a.get("class") or ""):
                self.tables.append([])
            elif self.depth == 1:
                self.tables.append(None)
        if self.depth != 1 or not self.tables or self.tables[-1] is None:
            return
        if tag == "tr":
            self.row = []
            self.tables[-1].append(self.row)
        elif tag in ("td", "th") and self.row is not None:
            def num(v):
                m = re.match(r"\d+", v or "")
                return int(m.group()) if m else 1
            self.cell = {"text": "", "href": None, "rowspan": num(a.get("rowspan")),
                         "colspan": num(a.get("colspan")), "header": tag == "th"}
            self.row.append(self.cell)
        elif tag == "span":
            hide = "sortkey" in (a.get("class") or "") or "display:none" in (a.get("style") or "").replace(" ", "")
            self.spans.append(hide)
            self.skip += hide
        elif tag in ("sup", "style"):
            self.skip += 1
        elif tag == "br" and self.cell is not None:
            self.cell["text"] += "\n"
        elif tag == "a" and self.cell is not None and not self.skip and not self.cell["href"]:
            href = a.get("href") or ""
            if href.startswith("./") or href.startswith("/wiki/"):
                self.cell["href"] = "https://en.wikipedia.org/wiki/" + href.split("/")[-1]

    def handle_endtag(self, tag):
        if tag == "table":
            self.depth -= 1
        elif tag in ("sup", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "span" and self.spans:
            self.skip -= self.spans.pop()
        if tag in ("td", "th"):
            self.cell = None

    def handle_data(self, data):
        if self.cell is not None and not self.skip:
            self.cell["text"] += data


def _grid(rows):
    """Expand rowspan/colspan into a plain grid of cells."""
    grid, carry = [], {}
    for row in rows:
        out, col, cells = [], 0, list(row)
        while cells or col in carry:
            if col in carry:
                cell, left = carry[col]
                out.append(cell)
                if left <= 1:
                    del carry[col]
                else:
                    carry[col] = (cell, left - 1)
                col += 1
                continue
            cell = cells.pop(0)
            for _ in range(cell["colspan"]):
                out.append(cell)
                if cell["rowspan"] > 1:
                    carry[col] = (cell, cell["rowspan"] - 1)
                col += 1
        grid.append(out)
    return grid


MONTHS = ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST",
          "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"]


def _albums_on_page(title, year):
    url = ("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
        {"action": "parse", "page": title, "prop": "text", "format": "json", "formatversion": 2, "redirects": 1}))
    data = _get(url)
    if "error" in data:
        return None
    parser = _Tables()
    parser.feed(data["parse"]["text"])
    found, heads = [], []
    for table in filter(None, parser.tables):
        grid = _grid(table)
        # Skip navigation rows ("Go to: January | February ...") above the real header.
        start = next((i for i, row in enumerate(grid)
                      if any(c["text"].strip().lower().startswith("artist") for c in row)
                      and any(c["text"].strip().lower().startswith("album") for c in row)), None)
        if start is None:
            continue
        grid = grid[start:]
        head = [(c["text"] or "").strip().lower() for c in grid[0]]
        heads.append("/".join(head)[:80])
        col = {name: next((i for i, h in enumerate(head) if h.startswith(name)), None)
               for name in ("release date", "artist", "album", "genre", "label")}
        if col["artist"] is None or col["album"] is None:
            continue
        date_cols = [i for i, h in enumerate(head) if h.startswith("release date")] or list(range(col["artist"]))
        for row in grid[1:]:
            if len(row) <= max(col["artist"], col["album"]) or all(c["header"] for c in row):
                continue
            date_text = " ".join(row[i]["text"] for i in date_cols if i < len(row))
            squashed = re.sub(r"\s+", "", date_text).upper()
            month = next((m for m in MONTHS if m in squashed), None) or next((m for m in MONTHS if m[:3] in squashed), None)
            day = re.findall(r"\d{1,2}", date_text)
            if not month or not day:
                continue
            try:
                when = dt.date(year, MONTHS.index(month) + 1, int(day[-1]))
            except ValueError:
                continue

            def text(name):
                i = col[name]
                return re.sub(r"\s+", " ", row[i]["text"]).strip() if i is not None and i < len(row) else ""

            album_href, artist_href = row[col["album"]]["href"], row[col["artist"]]["href"]
            found.append({"date": when.isoformat(), "artist": text("artist"), "album": text("album"),
                          "genre": text("genre") or None, "label": text("label") or None,
                          "url": album_href or artist_href, "album_page": album_href, "artist_page": artist_href})
    if not found and heads:
        raise RuntimeError(f"{len(heads)} tables, headers like {heads[:2]}")
    return found


# Only notable albums make the list: ones critics liked, and big releases people are waiting for. Anticipation is
# measured by how many people read the album's own Wikipedia article in the last 30 days.
GOOD_REVIEWS = 75        # Metacritic score that counts as well reviewed
BUZZ_UPCOMING = 5_000    # article views for an album not out yet (U2, Peter Gabriel, Steven Wilson clear this)
BUZZ_RELEASED = 25_000   # article views for an album already out with no review score yet


def _wiki_title(url):
    if not url or "/wiki/" not in url:
        return None
    return urllib.parse.unquote(url.rsplit("/wiki/", 1)[-1].split("#")[0]).replace("_", " ") or None


def _wiki_query(titles, **params):
    """Run a Wikipedia query over many titles, 50 at a time, following continuations.
    Returns {title as asked: page}, mapping redirects and normalized titles back to what was asked."""
    pages = {}
    titles = sorted(set(filter(None, titles)))
    for i in range(0, len(titles), 50):
        batch, cont = titles[i:i + 50], {}
        while True:
            data = _get("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
                {"action": "query", "titles": "|".join(batch), "format": "json", "formatversion": 2,
                 "redirects": 1, **params, **cont}))
            q = data.get("query") or {}
            back = {}
            for step in ("normalized", "redirects"):
                for m in q.get(step) or []:
                    back[m["to"]] = back.get(m["from"], m["from"])
            for page in q.get("pages") or []:
                asked = back.get(page.get("title"), page.get("title"))
                merged = pages.setdefault(asked, {})
                for k, v in page.items():
                    if isinstance(v, dict) and isinstance(merged.get(k), dict):
                        merged[k].update(v)
                    elif v is not None:
                        merged.setdefault(k, v)
            cont = data.get("continue")
            if not cont:
                break
    return pages


def _views(titles):
    """Page views over the last 30 days for each Wikipedia title."""
    return {t: sum(v or 0 for v in (p.get("pageviews") or {}).values())
            for t, p in _wiki_query(titles, prop="pageviews", pvipdays=30).items()}


def _metacritic(titles):
    """Metacritic scores (out of 100) from album articles' review boxes or reception sections."""
    out = {}
    for t, p in _wiki_query(titles, prop="revisions", rvprop="content", rvslots="main").items():
        text = (((p.get("revisions") or [{}])[0].get("slots") or {}).get("main") or {}).get("content") or ""
        m = (re.search(r"\|\s*MC\s*=[^|\n]*?(\d{1,3})\s*/\s*100", text)
             or re.search(r"Metacritic[^.\n]{0,250}?(\d{1,3}) out of 100", text))
        if m and 0 < int(m.group(1)) <= 100:
            out[t] = int(m.group(1))
    return out


def _notable(found, today):
    """Keep the well-reviewed and much-anticipated albums, each with a short reason."""
    with_page = [a for a in found if a["album_page"]]  # an album with no article of its own isn't a big deal yet
    if not with_page:
        return []
    out = lambda a: a["date"] <= today.isoformat()
    views = _views(_wiki_title(a["album_page"]) for a in with_page)
    scores = _metacritic(_wiki_title(a["album_page"]) for a in with_page if out(a))
    picked = []
    for a in with_page:
        title = _wiki_title(a["album_page"])
        buzz, score = views.get(title, 0), scores.get(title) if out(a) else None
        if score is not None and score >= GOOD_REVIEWS:
            why = f"Metacritic {score}"
        elif not out(a) and buzz >= BUZZ_UPCOMING:
            why = "Much anticipated"
        elif out(a) and score is None and buzz >= BUZZ_RELEASED:
            why = "Big release"
        else:
            continue
        a = {k: v for k, v in a.items() if k not in ("album_page", "artist_page")}
        picked.append({**a, "score": score, "buzz": buzz, "why": why})
    return picked


def albums(days=60, back=30, limit=60):
    """Notable albums from the last month and the next couple of months, from Wikipedia's yearly album lists:
    released ones that critics rated well on Metacritic, and big releases people are reading up on.
    """
    today = dt.date.today()
    start, end = today - dt.timedelta(days=back), today + dt.timedelta(days=days)
    out, pages, notes = [], [], []
    for year in sorted({start.year, today.year, end.year}):
        for title in (f"List of {year} albums", f"List of {year} albums (January–June)",
                      f"List of {year} albums (July–December)"):
            try:
                rows = _albums_on_page(title, year)
                notes.append(f"{title}: {'missing' if rows is None else len(rows)}")
            except Exception as e:
                rows = None
                notes.append(f"{title}: {e}")
            if rows:
                pages.append(title)
                out.extend(rows)
    if not pages:
        raise RuntimeError("couldn't read Wikipedia's album lists (" + "; ".join(notes) + ")")
    seen, found = set(), []
    for a in sorted(out, key=lambda x: (x["date"], x["artist"].lower())):
        key = (a["artist"].lower(), a["album"].lower())
        if start.isoformat() <= a["date"] <= end.isoformat() and a["artist"] and a["album"] and key not in seen:
            seen.add(key)
            found.append(a)
    return _notable(found, today)[:limit]
