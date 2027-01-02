r"""Refresh the dashboard's researched lists with a local model in LM Studio.

Runs on Parker's desktop PC every night (see local\setup.ps1). For each list it
fetches the pages in local\sources.json, asks the LM Studio model to pull out
items as JSON, checks them (real future dates, links that exist on the page
and still load, no duplicates), merges them into the current list from main,
and pushes the changed files to the claude/local-lists branch. The "Publish
researched lists" workflow then copies them onto main.

Only the standard library is used, so a plain Python install is enough.

    python local\refresh_lists.py                  # refresh everything and push
    python local\refresh_lists.py --only jazz,kids # just some lists
    python local\refresh_lists.py --dry-run        # write to local\out\ instead of pushing
    python local\refresh_lists.py --check-sources  # fetch each source and report, no model needed
    python local\refresh_lists.py --search "query" # one web search through Open WebUI, no model needed
"""
import argparse
import csv
import datetime as dt
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
from solar import portland, season  # noqa: E402  Portland, Maine filter shared with the dashboard
CONFIG = json.load(open(os.path.join(HERE, "sources.json"), encoding="utf-8"))
LLM = CONFIG["lmstudio"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) solar-dashboard-local/1.0"
TODAY = dt.date.today()


LOG_FILE = os.environ.get("SOLAR_LISTS_LOG")


def log(*args):
    line = " ".join([time.strftime("%H:%M:%S"), *map(str, args)])
    print(line, flush=True)
    if LOG_FILE:  # set by run_daily.ps1 so progress shows up while the run is going
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def _alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes  # on Windows os.kill(pid, 0) would end the process, so ask the kernel instead
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    code = ctypes.c_ulong()
    k32.GetExitCodeProcess(handle, ctypes.byref(code))
    k32.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


def watch_parent():
    """Stops this run when run_daily.ps1 goes away, so End in Task Scheduler stops everything."""
    pid = int(os.environ.get("SOLAR_PARENT_PID") or 0)
    if not pid:
        return

    def loop():
        while _alive(pid):
            time.sleep(10)
        log("The scheduled task was stopped; stopping too.")
        os._exit(1)

    threading.Thread(target=loop, daemon=True).start()


# ---------------------------------------------------------------- fetching

class _TextAndLinks(HTMLParser):
    """Turns a page into plain text, keeping links as [text](url)."""

    SKIP = {"script", "style", "noscript", "svg", "head", "nav", "footer", "form", "iframe"}
    BLOCK = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "article", "section", "time"}

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.out, self.links = base, [], set()
        self.skip, self.href, self.atext = 0, None, []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "a" and not self.skip:
            href = dict(attrs).get("href") or ""
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self.href, self.atext = urllib.parse.urljoin(self.base, href), []
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "a" and self.href:
            text = " ".join("".join(self.atext).split())
            if text:
                self.out.append(f"[{text}]({self.href})")
                self.links.add(self.href)
            self.href = None
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self.skip:
            return
        (self.atext if self.href else self.out).append(data)


def _squeeze(text):
    lines = (" ".join(l.split()) for l in text.splitlines())
    return "\n".join(l for l in lines if l)


def _strip_tags(s):
    return _squeeze(html.unescape(re.sub(r"<[^>]+>", " ", s or "")))


_prefetched = {}


def prefetch_reddit(urls, gap=65):
    """Reddit answers 429 to a second request within about a minute, so its feeds are read
    in the background at the start of the run, a minute apart, while the other lists work."""
    def worker():
        for i, url in enumerate(urls):
            if i:
                time.sleep(gap)
            try:
                _prefetched[url] = fetch(url, prefetched=False)
            except Exception as e:  # noqa: BLE001 - the list falls back to a normal fetch
                _prefetched[url] = e
    for url in urls:
        _prefetched[url] = None
    threading.Thread(target=worker, daemon=True).start()


def fetch(url, timeout=30, prefetched=True):
    if prefetched and url in _prefetched:
        while _prefetched[url] is None:
            time.sleep(1)
        got = _prefetched.pop(url)
        if not isinstance(got, Exception):
            return got
    # Reddit throttles browser-like user agents hardest and asks scripts to name themselves.
    ua = "solar-dashboard-lists/1.0 (personal dashboard feed reader)" if "reddit.com" in url else UA
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "en-US"})
    for wait in (30, None):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(3_000_000)
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, "replace"), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            # Reddit answers 429 when feeds are read back to back; wait and try again.
            if e.code != 429 or wait is None:
                raise
            log(f"  {urllib.parse.urlsplit(url).hostname} said too many requests (429), retrying in {wait} s")
            time.sleep(wait)


def page_text(source, max_age_days=None):
    """Returns (text, links) for a source: an RSS/Atom feed, an HTML page or a web search."""
    if "search" in source:
        return search_text(web_search(source["search"]))
    body, ctype = fetch(source["url"])
    head = body.lstrip()[:300].lower()
    if "xml" in ctype or head.startswith("<?xml") or "<rss" in head or "<feed" in head:
        return feed_text(body, max_age_days)
    p = _TextAndLinks(source["url"])
    p.feed(body)
    return _squeeze("".join(p.out)), p.links


def feed_text(body, max_age_days=None):
    root = ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", body))
    out, links = [], set()
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        f = {c.tag.split("}")[-1]: c for c in el}
        title = _strip_tags(f["title"].text if "title" in f else "")
        link = ""
        if "link" in f:
            link = (f["link"].text or "").strip() or f["link"].get("href", "")
        when = None
        for k in ("pubDate", "published", "updated", "date"):
            if k in f and f[k].text:
                try:
                    when = parsedate_to_datetime(f[k].text)
                except (TypeError, ValueError):
                    try:
                        when = dt.datetime.fromisoformat(f[k].text.strip().replace("Z", "+00:00"))
                    except ValueError:
                        pass
                break
        if when and max_age_days is not None:
            age = dt.datetime.now(dt.timezone.utc) - (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc))
            if age.days > max_age_days:
                continue
        summary = ""
        for k in ("description", "summary", "content", "encoded"):
            if k in f and f[k].text:
                summary = _strip_tags(f[k].text)[:600]
                break
        stamp = when.date().isoformat() if when else "date unknown"
        out.append(f"- {title} ({stamp}) [{link}]\n  {summary}")
        if link:
            links.add(link)
    return "\n".join(out), links


# ---------------------------------------------------------------- web search

OWUI = CONFIG.get("openwebui", {})
SEARCH_CACHE_PATH = os.path.join(HERE, "cache", "searches.json")
SEARCHES = {"ok": 0, "failed": 0}  # reported in localstatus.json so the cloud runs know the deep passes happened


def web_search(query):
    """Searches the web through Open WebUI on this PC, which passes the query to its search
    engine (Tavily) and keeps that engine's key to itself. Returns [{title, url, snippet}].

    Each search spends paid search credits, so the 2:05 and 4:05 runs reuse the 12:05 run's
    results for the same query, and a day stops at openwebui.max_searches_per_day."""
    try:
        cache = json.load(open(SEARCH_CACHE_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if cache.get("date") != TODAY.isoformat():
        cache = {"date": TODAY.isoformat(), "count": 0, "results": {}}
    if query in cache["results"]:
        SEARCHES["ok"] += 1
        return cache["results"][query]
    SEARCHES["failed"] += 1  # until it succeeds below
    key = os.environ.get("OPENWEBUI_API_KEY")
    if not key:
        raise RuntimeError("no Open WebUI API key (run local\\set_openwebui_key.ps1 once)")
    if cache["count"] >= OWUI.get("max_searches_per_day", 12):
        raise RuntimeError("today's web search limit is used up")
    req = urllib.request.Request(OWUI.get("url", "http://localhost:3000") + "/api/v1/retrieval/process/web/search",
                                 data=json.dumps({"queries": [query]}).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    cache["count"] += 1  # counted even when it fails, since the engine may have charged for it
    try:
        with urllib.request.urlopen(req, timeout=OWUI.get("timeout_seconds", 300)) as resp:
            items = json.load(resp).get("items") or []
        cache["results"][query] = [{"title": clean(i.get("title"), 200), "url": i["link"],
                                    "snippet": clean(i.get("snippet"), 900)} for i in items if i.get("link")]
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 404 is Open WebUI's answer for "no results"
            raise RuntimeError(f"Open WebUI search failed: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}")
        cache["results"][query] = []
    finally:
        os.makedirs(os.path.dirname(SEARCH_CACHE_PATH), exist_ok=True)
        with open(SEARCH_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    SEARCHES["failed"] -= 1
    SEARCHES["ok"] += 1
    return cache["results"][query]


def due(src):
    """False for a source limited to some weekdays ("days": ["Mon", "Thu"]) on other days, so the
    weekly deep searches spread over the week instead of spending credits every night."""
    return not src.get("days") or TODAY.strftime("%a") in src["days"]


def search_text(results):
    """Search results laid out like a feed, so extraction and the link checks treat them the same way."""
    out = [f"- {r['title']} (date unknown) [{r['url']}]\n  {r['snippet']}" for r in results]
    return "\n".join(out), {r["url"] for r in results}


# ---------------------------------------------------------------- model

MODEL_ERRORS = [0]  # failed model calls this run; a list that hits any is reported as failed
_FAILED = object()  # what _ask_model returns when LM Studio errors rather than answers

# On the Vulkan runtime Gemma loses the GPU ("device lost") some 18 minutes after it's loaded, and every
# call after that fails until it is reloaded (flipfinder saw the same). So reload it every 14 minutes, and
# when a call fails, reload, give the GPU a few minutes to settle, and try that call once more.
RELOAD_EVERY = LLM.get("reload_every_seconds", 840)
MAX_CRASH_RELOADS = 4
_model = {"loaded_at": time.time(), "crash_reloads": 0}


def lms(*args):
    exe = os.path.join(os.path.expanduser("~"), ".lmstudio", "bin", "lms.exe")
    if not os.path.exists(exe):
        exe = shutil.which("lms") or "lms"
    # A console of its own (with no window), so a Ctrl+C that lms sends can't end this script.
    r = subprocess.run([exe, *args], capture_output=True, timeout=900,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace").strip()


def _loaded_instances():
    """Copies of our model that LM Studio has in memory right now (from "lms ps --json")."""
    try:
        code, out = lms("ps", "--json")
        key = LLM["model"].split("/")[-1]
        return [m for m in json.loads(out[out.index("["):]) if m.get("modelKey") == key]
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []


def reload_model(settle_seconds, why):
    log(f"  {why}")
    lms("unload", LLM["model"])
    time.sleep(settle_seconds)
    # Another client (a chat, the local-llm tool) may have loaded it again while we waited. A second
    # copy doesn't fit on the card and loses the GPU, so use that one; LM Studio's per-model defaults
    # (set to the same context and offload as here) give it the safe settings.
    if _loaded_instances():
        _model["loaded_at"] = time.time()
        log("  someone else already reloaded it; using that copy")
        return True
    args = ["load", LLM["model"], "--context-length", str(LLM.get("context_length", 16384)), "-y"]
    if LLM.get("gpu_offload"):
        args += ["--gpu", str(LLM["gpu_offload"])]
    try:
        code, out = lms(*args)
    except (OSError, subprocess.TimeoutExpired) as e:
        code, out = 1, str(e)
    _model["loaded_at"] = time.time()
    if code != 0:
        log(f"  reloading the model failed: {out[-300:]}")
    return code == 0


def ask_model(task, text, schema, temperature=0.1):
    """Asks the LM Studio model to fill `schema` from `text`. Returns a dict or None."""
    if time.time() - _model["loaded_at"] > RELOAD_EVERY:
        reload_model(20, "reloading the model before it usually loses the GPU")
    result = _ask_model(task, text, schema, temperature)
    if result is _FAILED and _model["crash_reloads"] < MAX_CRASH_RELOADS:
        _model["crash_reloads"] += 1
        if reload_model(180, f"reloading the model after that error and trying again "
                             f"({_model['crash_reloads']} of {MAX_CRASH_RELOADS} tonight)"):
            result = _ask_model(task, text, schema, temperature)
    if result is _FAILED:
        MODEL_ERRORS[0] += 1
        return None
    return result


def _ask_model(task, text, schema, temperature):
    messages = [
        {"role": "system", "content": "You extract facts from web pages into JSON. Use only what the page says. "
                                      "Never invent dates, prices or links. Links on the page are numbered like (#12); for a link "
                                      "field give that number, e.g. \"#12\". Keep every text field short, under 20 words. "
                                      "Write dates as YYYY-MM-DD. Write compact JSON with no indentation or line breaks. "
                                      f"Today is {TODAY:%A, %B %d, %Y} ({TODAY.isoformat()}). Reply with JSON only."},
        {"role": "user", "content": f"{task}\n\n--- PAGE ---\n{text}\n--- END ---"},
    ]
    payload = {
        "model": LLM["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": 3000,
        # Gemma's thinking step is slow on this laptop and not needed for extraction.
        # LM Studio honours reasoning_effort for Gemma 4; enable_thinking is for other models.
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "result", "strict": True, "schema": schema}},
    }
    for attempt in range(2):
        try:
            choice = _post("/v1/chat/completions", payload)["choices"][0]
            content = choice["message"].get("content") or ""
        except urllib.error.HTTPError as e:
            if e.code == 400 and "response_format" in payload:
                payload.pop("response_format")  # model or server without structured output
                continue
            try:
                detail = e.read().decode("utf-8", "replace")[:300].strip()
            except Exception:  # noqa: BLE001 - the reason is a nice-to-have
                detail = ""
            log("  model error:", e, detail)
            return _FAILED
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            log("  model error:", e)
            return _FAILED
        parsed = _parse_json(content)
        if parsed is not None:
            return parsed
        if choice.get("finish_reason") == "length":
            # Asking again would spend the same minutes the same way.
            thought = len(choice["message"].get("reasoning_content") or "")
            log(f"  model ran out of tokens{' while thinking' if thought else ''}; skipping this page")
            return None
        log("  model reply was not JSON, retrying")
    return None


def ask_checked(task, text, schema):
    """ask_model, then a second look: the model checks its own draft against the same text and fixes
    or drops anything the text doesn't support. If the review fails, the draft stands."""
    draft = ask_model(task, text, schema)
    if draft is None or not LLM.get("review", True):
        return draft
    review = ask_model(f"Below is a draft answer you wrote for this task:\n{task}\n\nDRAFT:\n{json.dumps(draft, ensure_ascii=False)}\n\n"
                       "Check the draft line by line against the page. Drop anything the page doesn't support or that doesn't "
                       "fit the task, and correct any name, date, time, number, price or link number the page contradicts. "
                       "Tighten wording that is vague or repetitive. Don't add anything new. Return the corrected answer in "
                       "the same JSON shape.", text, schema)
    if not isinstance(review, dict):
        return draft
    if isinstance(draft.get("items"), list):
        review["items"] = (review.get("items") or [])[:len(draft["items"])]  # a review only removes or fixes
        if len(review["items"]) != len(draft["items"]):
            log(f"  review dropped {len(draft['items']) - len(review['items'])} of {len(draft['items'])}")
    return review


def _post(path, payload):
    req = urllib.request.Request(LLM["url"] + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=LLM.get("timeout_seconds", 900)) as resp:
        return json.load(resp)


def _parse_json(content):
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S)
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(content[start:end + 1])
    except json.JSONDecodeError:
        return None


def items_schema(props, required=None):
    item = {"type": "object", "properties": props, "required": required or list(props), "additionalProperties": False}
    return {"type": "object", "properties": {"items": {"type": "array", "items": item, "maxItems": 12}},
            "required": ["items"], "additionalProperties": False}


S = {"type": "string"}
NS = {"type": ["string", "null"]}
DATE = {"anyOf": [{"type": "string", "pattern": "^20(2[6-9]|3[0-9])-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"}, {"type": "null"}],
        "description": "YYYY-MM-DD or null"}
DATE_FIELDS = ("date", "ends", "starts", "by")


# ---------------------------------------------------------------- checks

def as_date(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def loose_date(s):
    """Reads the dates a model writes despite being asked for YYYY-MM-DD:
    "October 26", "Tue, Oct 27, 2026", "10/26". Without a year, the next one to come."""
    d = as_date(s)
    if d and d.year < 2000:
        # Gemma sometimes puts the month in the year ("1027-10-27"); keep month and day.
        try:
            d = dt.date(TODAY.year, d.month, d.day)
        except ValueError:
            return s
        return (d if d >= TODAY - dt.timedelta(days=60) else d.replace(year=d.year + 1)).isoformat()
    if not s or d:
        return s
    text = str(s).lower()
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", text)
    if m:
        month, day, year = MONTHS[m.group(1)], int(m.group(2)), m.group(3)
    else:
        m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text)
        if not m:
            return s
        month, day, year = int(m.group(1)), int(m.group(2)), m.group(3)
        if year and len(year) == 2:
            year = "20" + year
    try:
        if year:
            return dt.date(int(year), month, day).isoformat()
        d = dt.date(TODAY.year, month, day)
        return (d if d >= TODAY - dt.timedelta(days=60) else d.replace(year=d.year + 1)).isoformat()
    except ValueError:
        return s


JUNK = {"null", "none", "n/a", "na", "tbd", "tba", "unknown", "multiple dates", "various", "-"}


def clean(s, limit=400):
    """Plain one-line text; the model's stand-ins for "nothing" ("null", "N/A") become empty."""
    s = " ".join(str(s or "").replace("[…]", "").replace("[...]", "").split())
    if re.fullmatch(r"[#\d,;\s]*#[#\d,;\s]*", s):  # a stray link number ("#12") where text belongs
        return ""
    if s.lower().rstrip(".") in JUNK or re.match(r"(no|not) (\w+ ){0,2}(info|information|details|provided|specified|stated|given)\b", s, re.I):
        return ""
    return s[:limit].rstrip() if s else ""


def strip_tracking(url):
    """Drops utm_* and similar tracking parameters so the same deal doesn't look like two links."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
         if not k.lower().startswith(("utm_", "fbclid", "gclid", "mc_"))]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


_url_ok_cache = {}


def url_ok(url):
    """False only when a link is clearly dead (404/410, bad host). Sites that block bots still count."""
    if url in _url_ok_cache:
        return _url_ok_cache[url]
    ok = True
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="GET")
        urllib.request.urlopen(req, timeout=20).close()
    except urllib.error.HTTPError as e:
        ok = e.code not in (404, 410)
    except (urllib.error.URLError, ValueError):
        ok = False
    except (TimeoutError, OSError):
        ok = True
    _url_ok_cache[url] = ok
    return ok


def pick_url(url, links, fallback):
    """Uses the model's link only if it was really on the page and still loads."""
    url = (url or "").strip()
    if url.startswith("http") and url in links and url_ok(url):
        return strip_tracking(url)
    return fallback


def words(s):
    return set(re.findall(r"[a-z0-9]+", (s or "").lower())) - {"the", "a", "and", "with", "at", "of", "in", "live"}


def same_thing(a_title, a_date, b_title, b_date):
    if a_date and b_date and a_date != b_date:
        return False
    a, b = words(a_title), words(b_title)
    if not a or not b:
        return False
    if a_date and a_date == b_date and _first_word(a_title) == _first_word(b_title):
        return True  # "Gorillaz The Mountain Tour" and "Gorillaz with Little Simz" on the same night
    # Without a date to go on, ask for more overlap: "Mt Hood Meadows season pass" isn't "Mt Hood Skibowl season pass".
    return len(a & b) / min(len(a), len(b)) >= (0.6 if a_date else 0.85)


def _first_word(title):
    found = re.findall(r"[a-z0-9]+", (title or "").lower())
    return next((w for w in found if w not in ("the", "a", "an")), "")


def last_date(item, fields):
    dates = [as_date(item.get(f)) for f in fields]
    dates = [d for d in dates if d]
    return max(dates) if dates else None


def still_current(item, fields):
    d = last_date(item, fields)
    return d is None or d >= TODAY


def merge(old, new, title_key, date_key, keep, sort_key, limit, reverse=False, tidy=None):
    """Old items go through the same checks as new ones (`tidy` can fix an item or drop it
    by returning None), so problems left by earlier runs get cleaned up too."""
    out = []
    items = [x for x in old if keep(x)] + list(new)
    if tidy:
        items = [t for t in map(tidy, items) if t]
    for item in items:
        if not any(same_thing(item[title_key], item.get(date_key), o[title_key], o.get(date_key)) for o in out):
            out.append(item)
    out.sort(key=sort_key, reverse=reverse)
    return out[:limit]


def by_date(*fields):
    def key(x):
        d = [as_date(x.get(f)) for f in fields]
        d = [v for v in d if v]
        return min(d) if d else dt.date.max
    return key


# ---------------------------------------------------------------- lists

LINK_FIELDS = ("url", "buy_url")


def number_links(text):
    """Swaps each link for a short number: a URL costs the model 30-40 tokens to copy, "#12" costs two."""
    table = {}

    def swap(m):
        n = table.setdefault(m.group(2), len(table) + 1)
        return f"{m.group(1)}#{n}{m.group(3)}"

    text = re.sub(r"([(\[])(https?://[^)\]\s]+)([)\]])", swap, text)
    return text, {n: url for url, n in table.items()}


def unnumber(value, table):
    m = re.fullmatch(r"#?(\d+)", str(value or "").strip())
    return table.get(int(m.group(1))) if m else value


CACHE_PATH = os.path.join(HERE, "cache", "pages.json")
_cache = None


def cached_items(key, digest):
    global _cache
    if _cache is None:
        try:
            _cache = json.load(open(CACHE_PATH, encoding="utf-8"))
        except (OSError, ValueError):
            _cache = {}
    entry = _cache.get(key)
    return entry["items"] if entry and entry["hash"] == digest else None


def remember_items(key, digest, items):
    _cache[key] = {"hash": digest, "items": items, "seen": TODAY.isoformat()}
    for k in [k for k, v in _cache.items() if v.get("seen", "") < (TODAY - dt.timedelta(days=14)).isoformat()]:
        del _cache[k]
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(_cache, f)


def extract(sources, task, props, build, max_age_days=None, focus=None):
    """Runs one extraction task over each source and returns the built items.

    The model is the slow part (about 30 tokens a second on the PC), so a page
    whose text hasn't changed since an earlier run reuses that run's answer, and
    `focus` can cut a page down to the lines worth reading, or to nothing."""
    found = []
    for src in sources:
        if not due(src):
            continue
        if "search" in src:
            # A search has no page of its own to fall back on, so items must link one of its results.
            src = dict(src, url="search:" + src["search"])
        try:
            text, links = page_text(src, max_age_days)
        except Exception as e:  # noqa: BLE001 - one broken source must not stop the rest
            log(f"  {src['name']}: fetch failed ({e})")
            continue
        if len(text) < 200:
            log(f"  {src['name']}: almost no text (the page probably needs JavaScript)")
            continue
        if focus:
            text = focus(text)
            if not text:
                log(f"  {src['name']}: nothing relevant on the page, skipped the model")
                continue
        text, table = number_links(text)
        text = text[:LLM.get("max_chars_per_page", 9000)]
        key = src["url"] + " " + hashlib.sha1(task.encode()).hexdigest()[:8]
        # Clock times and long ids change between fetches on some pages without the events changing.
        digest = hashlib.sha1(re.sub(r"\d{1,2}:\d{2}(:\d{2})?|\d{5,}", "", text).encode()).hexdigest()
        t0 = time.time()
        raw = cached_items(key, digest)
        if raw is not None:
            how = "page unchanged, reused the last answer"
        else:
            log(f"  {src['name']}: asking the model ({len(text)} chars)")
            result = ask_checked(task, text, items_schema(props))
            raw = (result or {}).get("items") or []
            if result is not None:
                remember_items(key, digest, raw)
            how = f"{time.time() - t0:.0f}s"
        kept = 0
        for r in raw:
            r = dict(r)
            for f in DATE_FIELDS:
                if f in r:
                    r[f] = loose_date(r[f])
            for f in LINK_FIELDS:
                if f in r:
                    r[f] = unnumber(r[f], table)
            item = build(r, src, links)
            if item and "search" in src and src["url"] in json.dumps(item):
                item = None
            if item:
                found.append(item)
                kept += 1
        log(f"  {src['name']}: {kept} of {len(raw)} items passed checks ({how})")
    return found


def future_ok(*fields, days=400):
    """Dates must be real, still to come, and within `days`: pages list next summer's
    festivals with guessed first-of-the-month dates, which aren't worth showing yet."""
    def check(r):
        dates = [as_date(r.get(f)) for f in fields]
        if any(r.get(f) and not d for f, d in zip(fields, dates)):
            return False  # a date that isn't a real date
        dates = [d for d in dates if d]
        return bool(dates) and max(dates) >= TODAY and min(dates) <= TODAY + dt.timedelta(days=days)
    return check


def refresh_jazz(data, sources):
    kinds = ["Local", "Touring", "Big band", "Vocal", "Latin", "Festival"]
    ok = future_ok("date", days=75)

    def build(r, src, links):
        if not ok(r) or not clean(r.get("artist")):
            return None
        url = pick_url(r.get("url"), links, src["url"])
        return {"artist": clean(r["artist"], 120), "kind": r["kind"] if r.get("kind") in kinds else "Local",
                "date": r["date"], "time": clean(r.get("time"), 20) or None, "venue": clean(r.get("venue"), 80) or src["name"],
                "price": clean(r.get("price"), 40) or None, "what": clean(r.get("what"), 300),
                "tickets": url, "sources": [{"name": src["name"], "url": url}]}

    new = extract(sources, "List every upcoming JAZZ performance in the Portland, Oregon area on this page. "
                           f"kind is one of {kinds}. time like '7:30 pm' or null. price like '$25' or null. "
                           "what is one plain sentence about the act. url is the event or ticket link number.",
                  {"artist": S, "kind": {"type": "string", "enum": kinds}, "date": DATE, "time": NS, "venue": S,
                   "price": NS, "what": S, "url": S}, build)
    def tidy(x):
        return dict(x, time=clean(x.get("time"), 20) or None, price=clean(x.get("price"), 40) or None)

    data["shows"] = merge(data.get("shows", []), new, "artist", "date", lambda x: still_current(x, ["date"]),
                          by_date("date"), 30, tidy=tidy)
    return data


def refresh_concerts(data, sources):
    """Adds newly acclaimed albums to 'missing' from review feeds, then moves an artist
    from 'missing' to 'shows' once a venue lists a Portland date."""
    ok = future_ok("date", days=400)
    add_acclaimed(data, [s for s in sources if s.get("use") == "albums"])
    add_scored(data, [s for s in sources if s.get("use") == "scores" and due(s)])
    sources = [s for s in sources if s.get("use") not in ("albums", "scores")]

    def build(r, src, links):
        if not ok(r) or not clean(r.get("artist")):
            return None
        return {"artist": clean(r["artist"], 120), "date": r["date"], "venue": clean(r.get("venue"), 80) or src["name"],
                "tickets": pick_url(r.get("url"), links, src["url"])}

    shows = [x for x in data.get("shows", []) if still_current(x, ["date"])]
    missing = data.get("missing", [])
    if not missing:
        data["shows"] = shows
        return data
    names = [m["artist"].lower() for m in missing]

    def focus(text):
        # Only the calendar lines that name an artist we're waiting on, plus a little context.
        lines = text.splitlines()
        keep = sorted({j for i, l in enumerate(lines) if any(n in l.lower() for n in names)
                       for j in range(max(0, i - 2), min(len(lines), i + 4))})
        return "\n".join(lines[j] for j in keep)

    listed = extract(sources, "List the upcoming concerts on this venue calendar excerpt: headlining artist, date, venue and the event or ticket url.",
                     {"artist": S, "date": DATE, "venue": S, "url": S}, build, focus=focus)
    still_missing = []
    for m in missing:
        name = words(m["artist"])
        hit = next((s for s in listed if name and name <= words(s["artist"])), None)
        if not hit:
            still_missing.append(m)
            continue
        log(f"  found a date for {m['artist']}: {hit['date']} at {hit['venue']}")
        shows.append({"artist": m["artist"], "album": m["album"], "score": m.get("score"),
                      "score_source": m.get("score_source") or ("Metacritic" if "metacritic" in (m.get("score_url") or "") else "Critics"),
                      "score_url": m.get("score_url"), "date": hit["date"], "venue": hit["venue"], "tickets": hit["tickets"]})
    data["shows"] = sorted(shows, key=by_date("date"))
    data["missing"] = still_missing
    return data


def review_byline(url):
    """(artist, album) from a review page's title, e.g. "Djrum: DJ-Kicks Album Review | Pitchfork".
    The feed itself only carries the album title, and the model guesses artists ("UK selector")."""
    body, _ = fetch(url)
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    title = " ".join(html.unescape(m.group(1)).split()) if m else ""
    title = re.sub(r"\s*\|\s*Pitchfork\s*$", "", title)
    title = re.sub(r"\s+(Album|EP) Review$", "", title)
    artist, sep, album = title.partition(": ")
    if sep and album and not re.search(r"\w", artist):
        # A name that is only symbols ("@") is spelled out in the link: /reviews/albums/at-sign-autosmile/
        slug, tail = url.rstrip("/").rsplit("/", 1)[-1], re.sub(r"[^a-z0-9]+", "-", album.lower()).strip("-")
        artist = slug[:-len(tail) - 1].replace("-", " ").title() if tail and slug.endswith("-" + tail) else ""
    return (clean(artist, 120), clean(album, 160)) if sep and artist and album else (None, None)


def add_acclaimed(data, sources):
    """Adds albums from a "best new music" feed to 'missing', so the venue check looks for their tours.
    No model here: the artist and album come from each review's page title. The feed gives no number,
    so the score stays empty and score_source names the feed."""
    shows, missing = data.get("shows", []), data.setdefault("missing", [])
    seen = {x.get("score_url") for x in shows + missing}
    fresh = []
    for src in sources:
        try:
            text, _ = page_text(src, max_age_days=21)
        except Exception as e:  # noqa: BLE001
            log(f"  {src['name']}: fetch failed ({e})")
            continue
        links = re.findall(r"^- .+? \((?:\d{4}-\d{2}-\d{2}|date unknown)\) \[(\S+)\]", text, re.M)
        for url in [u for u in links if u not in seen][:10]:
            try:
                artist, album = review_byline(url)
            except Exception as e:  # noqa: BLE001
                log(f"  {url}: fetch failed ({e})")
                continue
            if not artist or any(same_thing(artist, None, x["artist"], None) for x in shows + missing + fresh):
                continue
            log(f"  newly acclaimed: {artist}, {album}")
            fresh.append({"artist": artist, "album": album, "score": None, "score_source": src.get("label") or src["name"],
                          "score_url": url, "why": "No Portland date found yet"})
    # Newest first; the cloud run's scored picks keep their place ahead of feed picks it hasn't checked.
    scored = [m for m in missing if m.get("score") is not None]
    unscored = fresh + [m for m in missing if m.get("score") is None]
    data["missing"] = scored + unscored[:8]


def add_scored(data, sources):
    """Adds well-reviewed new albums with their critic score (Metacritic where there is one) from web
    searches to 'missing'. The score and album must both appear in the search result the item links."""
    shows, missing = data.get("shows", []), data.setdefault("missing", [])
    schema = items_schema({"artist": S, "album": S, "score": {"type": ["integer", "null"]}, "url": S})
    for src in sources:
        try:
            results = web_search(src["search"])
        except Exception as e:  # noqa: BLE001
            log(f"  {src['name']}: search failed ({e})")
            continue
        text, table = number_links(search_text(results)[0])
        r = ask_checked("List albums released in the last two months with a critic score (Metacritic metascore where given) "
                      "of 75 or more. score is the number the result states, or null. url is the result's link number.",
                      text, schema) or {}
        snippets = {x["url"]: f"{x['title']} {x['snippet']}".lower() for x in results}
        for x in r.get("items") or []:
            url, artist, album = unnumber(x.get("url"), table), clean(x.get("artist"), 120), clean(x.get("album"), 160)
            seen = snippets.get(url, "")
            if (not artist or not album or not isinstance(x.get("score"), int) or not 75 <= x["score"] <= 100
                    or str(x["score"]) not in seen or album.lower() not in seen
                    or any(same_thing(artist, None, m["artist"], None) for m in shows + missing)):
                continue
            log(f"  scored album: {artist}, {album} ({x['score']})")
            missing.insert(0, {"artist": artist, "album": album, "score": x["score"],
                               "score_source": "Metacritic" if "metacritic.com" in url else urllib.parse.urlsplit(url).hostname,
                               "score_url": url, "why": "No Portland date found yet"})
    scored = [m for m in missing if m.get("score") is not None]
    data["missing"] = scored[:20] + [m for m in missing if m.get("score") is None]


def removed_upstream(path, list_key, days=30):
    """Items that someone other than this PC took off a list in the last `days` days: a cloud run
    dropping an entry it couldn't confirm, or fixing a wrong date (the old date counts as removed)."""
    try:
        out = git("log", f"--since={days}.days", "--format=%H%x09%s", "origin/main", "--", path)
    except subprocess.CalledProcessError:
        return []

    def items(rev):
        try:
            return json.loads(git("show", f"{rev}:{path}")).get(list_key) or []
        except (subprocess.CalledProcessError, ValueError):
            return []

    gone = []
    for line in out.splitlines():
        sha, _, subject = line.partition("\t")
        if "(from claude/local-lists)" in subject:
            continue  # this PC's own pushes
        after = items(sha)
        gone += [x for x in items(f"{sha}^") if x not in after]
    return gone


def skip_removed(new, current, path, list_key, title_key, date_key):
    """Leaves out new items matching something a cloud run removed lately. Answers saved for
    unchanged pages would otherwise put the same dropped or misdated items back every night."""
    gone = [g for g in removed_upstream(path, list_key)
            if not any(same_thing(g.get(title_key), g.get(date_key), c.get(title_key), c.get(date_key)) for c in current)]
    keep = []
    for x in new:
        if any(same_thing(x.get(title_key), x.get(date_key), g.get(title_key), g.get(date_key)) for g in gone):
            log(f"  skipped {x.get(title_key)!r} ({x.get(date_key)}): removed from the list by a cloud run")
        else:
            keep.append(x)
    return keep


def refresh_events(data, sources):
    kinds = ["Concert", "Sports", "Convention", "Expo", "Festival", "Parade", "Holiday", "Holiday lights", "Theater", "Other"]
    ok = future_ok("date", "ends", days=60)  # the cloud runs cover the next 60 days too

    def build(r, src, links):
        # An event without a venue or a "why" is a bare calendar line, not worth a card.
        if not ok(r) or not clean(r.get("title")) or not clean(r.get("venue")) or not clean(r.get("why")):
            return None
        return {"title": clean(r["title"], 140), "date": r.get("date"), "ends": r.get("ends"),
                "venue": clean(r.get("venue"), 100), "kind": r["kind"] if r.get("kind") in kinds else "Other",
                "why": clean(r.get("why"), 240),
                "sources": [{"name": src["name"], "url": pick_url(r.get("url"), links, src["url"])}]}

    new = extract(sources, "List BIG upcoming events in Portland, Oregon on this page: arena concerts, big games, conventions, "
                           "festivals, parades, holiday lights. Skip small club shows and classes. ends is the last day or null. "
                           "why is one short sentence on the crowds or traffic to expect.",
                  {"title": S, "date": DATE, "ends": DATE, "venue": S, "kind": {"type": "string", "enum": kinds}, "why": S, "url": S},
                  build)
    new = skip_removed(new, data.get("events", []), "web/events.json", "events", "title", "date")
    places = {s["name"]: s["place"] for s in sources if s.get("place")}

    def tidy(x):
        x = dict(x, why=clean(x.get("why"), 240), venue=clean(x.get("venue"), 100))
        place = places.get(((x.get("sources") or [{}])[0]).get("name"))
        if place and place.lower() not in x["venue"].lower():
            x["venue"] = f"{x['venue']}, {place}" if x["venue"] else place  # "Hall A" alone means nothing on the dashboard
        return x

    events = merge(data.get("events", []), new, "title", "date", lambda x: still_current(x, ["date", "ends"]),
                   by_date("date", "ends"), 40, tidy=tidy)
    data["events"] = drop_opening_acts(events)[:25]
    return data


def drop_opening_acts(events):
    """Drops "Max McNown" when the same night at the same venue is "The Wolf's Nice Christmas Show" featuring him."""
    def text(x):
        return f"{x.get('title', '')} {x.get('why', '')}".lower()
    return [x for x in events
            if not any(o is not x and o.get("date") == x.get("date") and _lead(o.get("venue"), 1) == _lead(x.get("venue"), 1)
                       and x["title"].lower() in text(o) and len(o["title"]) != len(x["title"])
                       for o in events)]


def _lead(title, n=2):
    found = re.findall(r"[a-z0-9]+", (title or "").lower())
    return tuple(w for w in found if w not in ("the", "a", "an"))[:n]


def drop_sessions_of_runs(events):
    """Drops a one-day "Curiosity Kids: Sasquatch Science Team" inside the "Curiosity Kids" run that covers it."""
    def covers(run, x):
        start, end, day = as_date(run.get("date")), as_date(run.get("ends")), as_date(x.get("date"))
        return run is not x and start and end and day and start <= day <= end \
            and _lead(run["title"]) == _lead(x["title"]) and (as_date(x.get("ends")) or day) - day < end - start
    return [x for x in events if not any(covers(o, x) for o in events)]


# The north coast (Astoria, Seaside, Cannon Beach) is a usual day trip; these aren't.
FAR_TOWNS = ("olympia", "seattle", "tacoma", "eugene", "bend", "corvallis", "albany", "longview", "kelso",
             "centralia", "newport", "medford", "spokane", "yakima")


def refresh_kids(data, sources):
    ok = future_ok("date", "ends", days=60)

    def tidy(x):
        if re.search(r"\b(" + "|".join(FAR_TOWNS) + r")\b", f"{x.get('where', '')} {x.get('title', '')}", re.I):
            return None  # more than about an hour from Portland
        return dict(x, detail=clean(x.get("detail"), 300))

    def build(r, src, links):
        if not ok(r) or not clean(r.get("title")):
            return None
        return {"title": clean(r["title"], 140), "date": r.get("date"), "ends": r.get("ends"),
                "where": clean(r.get("where"), 80), "detail": clean(r.get("detail"), 300),
                "url": pick_url(r.get("url"), links, src["url"])}

    new = extract(sources, "List upcoming events on this page that suit a TODDLER (ages 1 to 4) and family in or near Portland, Oregon. "
                           "Only real events at a place; skip holidays and closures on their own. "
                           "Skip places farther than the Portland area, Vancouver WA, Mt. Hood or the north Oregon coast. "
                           "ends is the last day for multi-day events, else null. where is the neighborhood or town. "
                           "detail is one plain sentence in your own words, with hours and price if given.",
                  {"title": S, "date": DATE, "ends": DATE, "where": S, "detail": S, "url": S}, build)
    events = merge(data.get("events", []), new, "title", "date", lambda x: still_current(x, ["date", "ends"]),
                   by_date("date", "ends"), 40, tidy=tidy)
    data["events"] = drop_sessions_of_runs(events)[:25]
    return data


def refresh_bluray(data, sources):
    def build(r, src, links):
        if not clean(r.get("title")):
            return None
        if r.get("ends") and (not as_date(r["ends"]) or as_date(r["ends"]) < TODAY):
            return None
        url = pick_url(r.get("url"), links, None)
        if not url:
            return None  # a deal without its own link isn't usable
        if not re.search(r"\b(4k|uhd|2160p)\b", f"{r.get('title')} {r.get('detail')}", re.I):
            return None  # the list is 4K deals only
        return {"title": clean(r["title"], 140), "store": clean(r.get("store"), 60), "detail": clean(r.get("detail"), 300),
                "ends": r.get("ends"), "url": url}

    new = extract(sources, "List every current 4K UHD disc deal and every sale that includes 4K UHD discs on this page. "
                           "Skip deals that are only regular Blu-ray or DVD. store is the retailer. "
                           "detail gives the price and what is included. ends is the end date if stated, else null.",
                  {"title": S, "store": S, "detail": S, "ends": DATE, "url": S}, build, max_age_days=4)
    old = data.get("deals", [])
    # Deals with no end date are only replaced when there is fresh news to replace them with.
    keep = (lambda x: x.get("ends") and still_current(x, ["ends"])) if len(new) >= 3 else (lambda x: still_current(x, ["ends"]))
    data["deals"] = merge(old, new, "title", "ends", keep, by_date("ends"), 40)
    return data


def refresh_foodfinds(data, sources):
    kinds = ["New product", "New brand", "Seasonal", "Award"]

    def build(r, src, links):
        d = as_date(r.get("date"))
        if not clean(r.get("name")) or not d or d > TODAY or (TODAY - d).days > 45:
            return None
        url = pick_url(r.get("url"), links, None)
        if not url:
            return None
        buy = pick_url(r.get("buy_url"), links, None)
        return {"name": clean(r["name"], 100), "maker": clean(r.get("maker"), 80),
                "kind": r["kind"] if r.get("kind") in kinds else "New product", "what": clean(r.get("what"), 320),
                "where_to_buy": [{"store": clean(r.get("buy_store"), 80) or "Buy", "url": buy}] if buy else [],
                "date": r["date"], "sources": [{"name": clean(r.get("headline"), 140) or src["name"], "url": url}]}

    new = extract(sources, "From these news items, list NEW food or drink products, brands, seasonal releases or awards from makers "
                           "in OREGON (Portland especially) that people can buy to take home. Skip restaurants, bars, hotels and "
                           "anything not from Oregon. date is the news date. "
                           f"kind is one of {kinds}. url is the article link. buy_url and buy_store only if the item gives one, else null.",
                  {"name": S, "maker": S, "kind": {"type": "string", "enum": kinds}, "what": S, "date": DATE,
                   "headline": S, "url": S, "buy_store": NS, "buy_url": NS}, build, max_age_days=14)
    cutoff = TODAY - dt.timedelta(days=120)
    data["items"] = merge(data.get("items", []), new, "name", None,
                          lambda x: (as_date(x.get("date")) or TODAY) >= cutoff,
                          lambda x: x.get("date") or "", 15, reverse=True)
    return data


def refresh_planahead(data, sources):
    kinds = ["Tickets", "Book", "Buy", "Deadline", "Permit"]
    ok = future_ok("by", "starts", days=120)

    def build(r, src, links):
        if not ok(r) or not clean(r.get("title")):
            return None
        return {"title": clean(r["title"], 160), "kind": r["kind"] if r.get("kind") in kinds else "Tickets",
                "action": clean(r.get("action"), 240), "starts": r.get("starts"), "by": r.get("by"),
                "why": clean(r.get("why"), 240),
                "sources": [{"name": src["name"], "url": pick_url(r.get("url"), links, src["url"])}]}

    new = extract(sources, "List things a Portland, Oregon family must ACT ON AHEAD of time: ticket presales or on-sale dates for "
                           "Portland shows, reservations that open, registration or permit deadlines. Skip anything not in Oregon "
                           "or SW Washington. action says what to do and when. starts is when sales or booking open, by is the "
                           f"deadline (YYYY-MM-DD or null), and both must be dates the item itself states: the date in parentheses "
                           f"after a headline is when the news ran, not a sale date. kind is one of {kinds}.",
                  {"title": S, "kind": {"type": "string", "enum": kinds}, "action": S, "starts": DATE, "by": DATE, "why": S, "url": S},
                  build, max_age_days=7)
    data["items"] = merge(data.get("items", []), new, "title", "starts", lambda x: still_current(x, ["by", "starts"]),
                          by_date("by", "starts"), 25)
    return data


def refresh_skioutlook(data, sources):
    season_src = [s for s in sources if s.get("use") == "season"]
    for src in season_src:
        try:
            text, _ = page_text(src)
        except Exception as e:  # noqa: BLE001
            log(f"  {src['name']}: fetch failed ({e})")
            continue
        log(f"  {src['name']}: asking the model")
        r = ask_checked("Summarize this ENSO discussion for a skier in Oregon in 3 or 4 plain sentences: the current El Niño or "
                      "La Niña status and strength, the odds for this winter, the date of the next update, and what it usually "
                      "means for Pacific Northwest snowpack.",
                      text[:LLM.get("max_chars_per_page", 9000)],
                      {"type": "object", "properties": {"summary": S}, "required": ["summary"], "additionalProperties": False})
        summary = clean((r or {}).get("summary"), 900)
        if len(summary) > 120:
            data.setdefault("season", {})["summary"] = summary
    openings = data.get("openings", [])
    resorts = [o["resort"] for o in openings]
    statuses = ["Open", "Planned", "Depends on snow"]

    def build(r, src, links):
        o = next((o for o in openings if o["resort"].lower() == (r.get("resort") or "").lower()), None)
        if not o or r.get("status") not in statuses:
            return None
        if r.get("date") and not as_date(r["date"]):
            return None
        return {"resort": o["resort"], "date": r.get("date"), "status": r["status"], "note": clean(r.get("note"), 240),
                "source": {"name": src["name"], "url": src["url"]}}

    found = extract([s for s in sources if s.get("use") == "openings"],
                    f"For each of these ski areas, if the page mentions it: {resorts}. status is 'Open' if open now, 'Planned' "
                    "if the area itself has announced an opening date, else 'Depends on snow'. date is that opening date or null. "
                    "note is one sentence; say clearly when a date is only a projection. Use the resort names exactly as given.",
                    {"resort": {"type": "string", "enum": resorts or ["none"]}, "status": {"type": "string", "enum": statuses},
                     "date": DATE, "note": S}, build)
    for f in found:
        o = next(o for o in openings if o["resort"] == f["resort"])
        # A resort's own "Planned" date beats a projection; never downgrade Open or Planned from a guess page.
        rank = {"Depends on snow": 0, "Planned": 1, "Open": 2}
        if rank[f["status"]] >= rank.get(o.get("status"), 0):
            o.update({k: f[k] for k in ("date", "status", "note")})
            if f["source"]["url"] not in [s["url"] for s in o.get("sources", [])]:
                o.setdefault("sources", []).insert(0, f["source"])
    return data


def refresh_teams(data, team_sources):
    schema = {"type": "object", "properties": {
        "mood": {"type": "string", "description": "two to four words"},
        "pulse": {"type": "string", "description": "two sentences"},
        "storylines": {"type": "array", "items": S},
        "source_urls": {"type": "array", "items": S}},
        "required": ["mood", "pulse", "storylines", "source_urls"], "additionalProperties": False}
    names = {"blazers": "Portland Trail Blazers (NBA)", "timbers": "Portland Timbers (MLS)", "f1": "Formula 1",
             "ducks": "Oregon Ducks football (college, Big Ten)", "niners": "San Francisco 49ers (NFL)"}
    changed = False
    for team, sources in team_sources.items():
        texts, links, names_by_url = [], set(), {}
        for src in sources:
            try:
                text, l = page_text(src, max_age_days=3)
            except Exception as e:  # noqa: BLE001
                log(f"  {src['name']}: fetch failed ({e})")
                continue
            texts.append(f"### {src['name']}\n{text[:LLM.get('max_chars_per_page', 9000) // max(1, len(sources))]}")
            links |= l
            names_by_url.update({u: src["name"] for u in l})
        if not texts:
            continue
        log(f"  {team}: asking the model")
        r = ask_checked(f"These are the last few days of news and fan posts about the {names.get(team, team)}. Describe the fan mood. "
                      "mood: two to four words. pulse: two sentences on how fans feel right now and why. storylines: 3 to 5 "
                      "short factual lines (results, injuries, debates, next game). source_urls: up to 6 links from the list "
                      "that back this up.", "\n\n".join(texts), schema)
        if not r or len(clean(r.get("pulse"))) < 60 or len(r.get("storylines") or []) < 2:
            log(f"  {team}: model reply did not pass checks, keeping yesterday's")
            continue
        urls = [u for u in r.get("source_urls", []) if u in links][:6]
        data["teams"][team] = {"mood": clean(r["mood"], 40), "pulse": clean(r["pulse"], 500),
                               "storylines": [clean(s, 220) for s in r["storylines"][:5] if clean(s)],
                               "sources": [{"name": names_by_url[u], "url": u} for u in urls] or data["teams"].get(team, {}).get("sources", [])}
        changed = True
    if changed:
        data["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return data


def _market_session(as_of):
    """The NYSE session a quote belongs to: its New York date, or the weekday before when taken pre-open."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    try:
        t = dt.datetime.fromisoformat(str(as_of).replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
    except (TypeError, ValueError):
        return None
    d = t.date() - dt.timedelta(days=1 if (t.hour, t.minute) < (9, 30) else 0)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def refresh_marketbrief(data, sources):
    """The morning market brief from news feeds and last night's closing prices. The cloud run only fills
    gaps (real estate figures) when this one succeeded."""
    sys.path.insert(0, REPO)
    from solar import markets  # standard library only, shared with the dashboard's own update
    try:
        quotes = markets.snapshot()
        # A yield is a rate, not a price: say "the yield fell", or the model writes "bonds rose 20% this year".
        def move(q):
            if q.get("kind") == "yield":
                return (f"{q['name']} yield {q['price']}% (the yield {'rose' if q['day_pct'] > 0 else 'fell'} on the day; "
                        f"it is {'higher' if q['ytd_pct'] > 0 else 'lower'} than at the start of the year)")
            return f"{q['name']} {q['price']:,} ({q['day_pct']:+.2f}% on the day, {q['ytd_pct']:+.1f}% this year)"
        closes = "; ".join(move(q) for q in quotes if q.get("day_pct") is not None and q.get("ytd_pct") is not None)
        session = _market_session(quotes[0].get("as_of")) if quotes else None
    except Exception as e:  # noqa: BLE001
        log(f"  quotes failed ({e}); writing from the news alone")
        closes, session = "", None
    schema = {"type": "object", "properties": {
        "headline": {"type": "string", "description": "one sentence"},
        "summary": {"type": "string", "description": "three or four sentences"},
        "drivers": {"type": "array", "items": S},
        "watch": {"type": "array", "items": S},
        "source_urls": {"type": "array", "items": S}},
        "required": ["headline", "summary", "drivers", "watch", "source_urls"], "additionalProperties": False}
    tasks = {
        "analysis": "These are today's market news headlines" + (f" and last close moves: {closes}" if closes else "") +
                    ". Write a short market analysis. headline: one sentence on what markets did and why. summary: three or "
                    "four plain sentences on why stocks, bonds, oil, gold and Bitcoin moved and the bigger trend, using only "
                    "these headlines and numbers. drivers: 2 to 4 short lines naming the news that moved things. watch: up to "
                    "4 scheduled events coming up that the headlines mention (or none). source_urls: up to 6 link numbers that back it up.",
        "helium": "These are recent news items about North American Helium, a private helium producer in Saskatchewan, "
                  "and the helium market. headline: one sentence on how the company is doing. summary: two to four sentences "
                  "on production, plants, financing and the market, from these items only. drivers and watch: leave empty "
                  "unless the items name something. source_urls: up to 6 link numbers that back it up.",
        "realestate": "These are recent news items about the Portland, Oregon housing market. headline: one sentence on "
                      "how the market is doing. summary: two to four sentences on prices, sales, inventory, rents and mortgage "
                      "rates, from these items only. drivers and watch: leave empty unless the items name something. "
                      "source_urls: up to 6 link numbers that back it up.",
    }
    done = 0
    for key, feeds in sources.items():
        texts, links, entries = [], set(), []
        for src in [f for f in feeds if due(f)]:
            try:
                # North American Helium is private and in the news every month or two.
                text, l = page_text(src, max_age_days={"analysis": 2, "helium": 90}.get(key, 30))
            except Exception as e:  # noqa: BLE001
                log(f"  {src['name']}: fetch failed ({e})")
                continue
            texts.append(f"### {src['name']}\n{text[:LLM.get('max_chars_per_page', 9000) // max(1, len(feeds))]}")
            links |= l
            for m in re.finditer(r"^- (.+?) \((\d{4}-\d{2}-\d{2}|date unknown)\) \[(\S+)\]", text, re.M):
                entries.append({"title": clean(re.sub(r" - [^-]{2,40}$", "", m.group(1)), 200), "date": m.group(2) if m.group(2)[0].isdigit() else None,
                                "url": m.group(3), "source": src["name"]})
        if not texts:
            continue
        log(f"  {key}: asking the model")
        # Google News links are 200-character redirects the model can't copy exactly, so it gets numbers.
        text, table = number_links("\n\n".join(texts))
        r = ask_checked(tasks[key], text, schema)
        if not r or len(clean(r.get("summary"), 900)) < 80 or len(clean(r.get("headline"))) < 20:
            log(f"  {key}: model reply did not pass checks, keeping the last one")
            continue
        urls = list(dict.fromkeys(u for u in (unnumber(x, table) for x in r.get("source_urls", [])) if u in links))[:6]
        if not urls:
            log(f"  {key}: no real links in the reply, keeping the last one")
            continue
        by_url = {e["url"]: e for e in entries}
        section = {"headline": clean(r["headline"], 240), "summary": clean(r["summary"], 900),
                   "sources": [{"name": by_url.get(u, {}).get("source") or urllib.parse.urlsplit(u).hostname, "url": u} for u in urls],
                   "by": "local model"}
        if key == "analysis":
            # The trading day these numbers describe; the dashboard prints the wrap only beside a board of the same day.
            if session:
                section["session"] = session
            section["drivers"] = [clean(x, 200) for x in r.get("drivers", [])[:4] if clean(x)]
            section["watch"] = [clean(x, 200) for x in r.get("watch", [])[:4] if clean(x)]
        else:
            section["items"] = sorted(entries, key=lambda e: e["date"] or "", reverse=True)[:5]
            old = (data.get(key) or {}).get("stats")
            stats = housing_stats(text, table, links) if key == "realestate" else None
            if stats:
                section["stats"] = stats
            elif old:
                section["stats"] = old  # last figures found; they change monthly
        data[key] = section
        done += 1
    if done:
        data["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return data


def housing_stats(text, table, links):
    """Portland housing figures (median price, inventory, days on market, rents) from the real estate
    sources, each with the link it came from. A figure is kept only if its value appears in the text."""
    schema = items_schema({"label": S, "value": S, "change": NS, "source": S, "url": S})
    r = ask_checked("List up to 5 headline figures for the Portland, Oregon housing market from these items: median sale "
                  "price, homes for sale, days on market, closed sales, rent, mortgage rate. label names the figure, the area "
                  "and the month, e.g. 'Median sale price (Portland metro, September)'. value is the figure as written, "
                  "change is the stated change (e.g. '-1.2% vs a year ago') or null. url is the item's link number.",
                  text, schema) or {}
    stats = []
    for x in r.get("items") or []:
        url, value = unnumber(x.get("url"), table), clean(x.get("value"), 40)
        if url in links and re.search(r"\d", value) and value in text and clean(x.get("label")):
            stats.append({"label": clean(x["label"], 120), "value": value, "change": clean(x.get("change"), 60) or None,
                          "source": clean(x.get("source"), 80) or urllib.parse.urlsplit(url).hostname, "url": url})
    return stats[:5]


def refresh_coast(data, sources):
    """North coast events (Astoria, Seaside, Cannon Beach and towns between) for the next two months."""
    ok = future_ok("date", "end", days=60)

    def build(r, src, links):
        if not ok(r) or not clean(r.get("name")):
            return None
        return {"name": clean(r["name"], 140), "date": r["date"], "end": r.get("end"), "town": clean(r.get("town"), 40) or src.get("place"),
                "summary": clean(r.get("summary"), 300), "url": pick_url(r.get("url"), links, src["url"])}

    new = extract(sources, "List upcoming public events on the NORTH OREGON COAST (Astoria, Warrenton, Gearhart, Seaside, "
                           "Cannon Beach, Manzanita, Tillamook, Long Beach WA) on this page: festivals, concerts, markets, talks, "
                           "races, holiday events. Skip anything elsewhere. end is the last day or null. town is the town. "
                           "summary is one plain sentence with the time and price if given. url is the event link number.",
                  {"name": S, "date": DATE, "end": DATE, "town": S, "summary": S, "url": S}, build, max_age_days=21)
    before = len(data.get("events", []))
    data["events"] = merge(data.get("events", []), new, "name", "date", lambda x: still_current(x, ["date", "end"]),
                           by_date("date", "end"), 20)
    if new or len(data["events"]) != before:
        data["updated"] = TODAY.isoformat()
    return data


def refresh_restaurants(data, sources):
    """New Portland restaurants and fresh reviews. A review of a place already listed is added to its reviews."""
    def build(r, src, links):
        d = as_date(r.get("date"))
        url = pick_url(r.get("url"), links, None)
        if not clean(r.get("name")) or not url or (d and (TODAY - d).days > 30):
            return None
        return {"name": clean(r["name"], 80), "neighborhood": clean(r.get("neighborhood"), 60), "cuisine": clean(r.get("cuisine"), 60),
                "price": "", "opened": clean(r.get("opened"), 30), "summary": clean(r.get("summary"), 320),
                "reviews": [{"outlet": clean(r.get("outlet"), 60) or src["name"], "critic": clean(r.get("critic"), 60),
                             "verdict": clean(r.get("verdict"), 160), "date": r.get("date") or "", "url": url}]}

    new = extract(sources, "From these items, list RESTAURANTS, cafes or bars in Portland, Oregon that just opened, are about to "
                           "open, or got a new critic review. Skip closures, chains, recipes and places outside the Portland area. "
                           "opened like 'Oct 2026' or empty. summary is one plain sentence on the food and the room. outlet is "
                           "the publication, critic the writer if named, verdict a short phrase from the item. date is the item's "
                           "date. url is the article link number.",
                  {"name": S, "neighborhood": S, "cuisine": S, "opened": S, "summary": S, "outlet": S, "critic": S,
                   "verdict": S, "date": DATE, "url": S}, build, max_age_days=14)
    places = list(data.get("restaurants", []))
    added = 0
    for n in new:
        url = n["reviews"][0]["url"]
        # A rename ("Good Neighbor Cà Phê, becoming Portland Cà Phê") read from the same article is the same place.
        renamed = lambda o: (url in [v.get("url") for v in o.get("reviews", [])]
                             and len(words(o["name"]) & words(n["name"])) / max(1, min(len(words(o["name"])), len(words(n["name"])))) >= 0.5)
        old = next((o for o in places if same_thing(o["name"], None, n["name"], None) or renamed(o)), None)
        if old:
            if n["reviews"][0]["url"] not in [v.get("url") for v in old.get("reviews", [])]:
                old.setdefault("reviews", []).insert(0, n["reviews"][0])
                added += 1
        else:
            places.insert(0, n)
            added += 1
    if added:
        data["restaurants"] = places[:24]
        data["updated"] = TODAY.isoformat()
    return data


def refresh_localmusic(data, sources):
    """New records by Portland and Oregon artists, with the review or story that mentions them."""
    kinds = ["Album", "EP", "Single"]

    def build(r, src, links):
        d = as_date(r.get("date"))
        url = pick_url(r.get("url"), links, None)
        if not clean(r.get("artist")) or not clean(r.get("title")) or not url or (d and (TODAY - d).days > 45):
            return None
        return {"artist": clean(r["artist"], 100), "title": clean(r["title"], 120),
                "type": r["type"] if r.get("type") in kinds else "Album", "local": True, "genre": clean(r.get("genre"), 40),
                "label": clean(r.get("label"), 60), "date": r.get("date") or "", "why": clean(r.get("why"), 320),
                "links": [{"name": src["name"], "url": url}]}

    new = extract(sources, "From these items, list NEW releases (albums, EPs, singles) by musicians from PORTLAND or elsewhere in "
                           "OREGON. Skip artists from other places, tours without a new record, and reissues. "
                           f"type is one of {kinds}. date is the release date if given, else null. why is one plain sentence "
                           "on what the item says about the record. url is the article link number.",
                  {"artist": S, "title": S, "type": {"type": "string", "enum": kinds}, "genre": S, "label": S,
                   "date": DATE, "why": S, "url": S}, build, max_age_days=21)
    old = data.get("releases", [])
    fresh = [n for n in new if not any(same_thing(f"{o['artist']} {o['title']}", None, f"{n['artist']} {n['title']}", None) for o in old)]
    if fresh:
        data["releases"] = (fresh + old)[:24]
        data["updated"] = TODAY.isoformat()
    return data


def olcc_price_list(url):
    """OLCC's statewide price list CSV as {item code: row}. It is latin-1, and the header
    "Bottles Per Case" has a line break in it, quoted or not."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        rows = csv.reader(io.StringIO(resp.read().decode("latin-1")))
    header = next(rows)
    while "unit price" not in " ".join(header).lower():
        more = next(rows)
        header = header[:-1] + [header[-1] + " " + more[0]] + more[1:]
    header = [re.sub(r"\s+", " ", h).strip().lower() for h in header]
    out = {}
    for row in rows:
        r = dict(zip(header, (c.strip() for c in row)))
        if r.get("item code"):
            out[r["item code"]] = r
    return out


def _price(s):
    try:
        return round(float(re.sub(r"[$,\s]", "", s or "")), 2)
    except ValueError:
        return None


def refresh_liquor(data, sources):
    """New bottles in Oregon: item codes in next month's OLCC price list that aren't in this month's.
    Python finds them and reads size and price; the model only names the category and writes a
    plain description from the item name. Critic ratings are left empty for the cloud run to find."""
    url = {s.get("use"): s["url"] for s in sources}
    current = olcc_price_list(url["current"])
    try:
        nxt = olcc_price_list(url["next"])
    except urllib.error.HTTPError as e:
        log(f"  next month's price list isn't up ({e.code}); OLCC posts it late in the month")
        return data
    if nxt.keys() == current.keys():
        log("  next month's list has no new item codes yet")
        return data
    # A new code for a new size of something OLCC already sells ("DI SARONNO AMARETTO" in 700 ml) isn't a new bottle.
    sold = {" ".join(r.get("description", "").split()) for r in current.values()}
    new = [r for code, r in nxt.items() if code not in current and _price(r.get("unit price"))
           and " ".join(r.get("description", "").split()) not in sold]
    log(f"  {len(new)} new item codes in next month's price list")
    items = data.get("items", [])
    have = {x.get("olcc_code") for x in items}
    new = [r for r in new if r["item code"] not in have
           and not any(same_thing(r.get("description"), None, x["name"], None) for x in items)]
    if not new:
        return data
    cats = sorted({x["category"] for x in items if x.get("category")} |
                  {"Bourbon", "Whiskey", "Scotch", "Tequila", "Mezcal", "Rum", "Gin", "Vodka", "Brandy", "Liqueur", "Cordial", "Other"})
    lines = "\n".join(f"{r['item code']}: {r.get('description')} {r.get('size')}" + (f" {r['age']}" if r.get("age") else "")
                      + (f" {r['proof']} proof" if r.get("proof") else "") for r in new[:40])
    result = ask_checked("These are bottles newly listed by the Oregon liquor stores, one per line as code: description size. "
                       "For each, give code (exactly as written), name (the description in normal capitalization with abbreviations "
                       f"spelled out, e.g. YO or YR as Year, without the size), category (one of {cats}) and what: a short plain phrase on what it is, using "
                       "only what the description says. Don't add ratings, awards or tasting notes.",
                       lines, items_schema({"code": S, "name": S, "category": {"type": "string", "enum": cats}, "what": S}))
    by_code = {r["item code"]: r for r in new}
    try:
        month = dt.datetime.strptime(new[0].get("effective date", ""), "%m/%d/%Y").strftime("%B %Y")
    except ValueError:
        month = "upcoming"
    added = []
    for m in (result or {}).get("items") or []:
        r = by_code.pop(clean(m.get("code")), None)
        if not r or not clean(m.get("name")):
            continue
        what = clean(m.get("what"), 160).rstrip(".")
        added.append({"name": clean(m["name"], 100), "category": m["category"] if m.get("category") in cats else "Other",
                      "size": re.sub(r"(\d)\s*(ML|L)$", lambda g: f"{g[1]} {g[2].lower() if g[2] == 'ML' else 'L'}", clean(r.get("size"), 20)), "price": _price(r.get("unit price")), "rating": None,
                      "rating_source": None, "why": (f"{what[:1].upper()}{what[1:]}. " if what else "") +
                      f"New on OLCC's {month} price list.", "url": None, "olcc_url": None,
                      "olcc_code": r["item code"], "added": TODAY.isoformat()})
    log(f"  added {len(added)} bottles")
    if added:
        # Bottles OLCC has dropped from the price list are gone from the shelves too.
        kept = [x for x in items if not x.get("olcc_code") or x["olcc_code"] in nxt]
        data["items"] = (added + kept)[:20]
        data["note"] = (f"New on OLCC's {month} price list, found by comparing it with this month's. Critic ratings are "
                        "added when a source has one. OLCC doesn't publish what each store stocks, so check St. Johns first.")
    return data


# Alfred's lines for the morning brief: the page fills in the facts, these are his asides around them.
# key: (kind, when it's used, an example of the old fixed line). "lead" lines go before a colon.
ALFRED_LINES = {
    "hello_late": ("sentence", "greeting when Parker is up between midnight and 5 am", "Burning the midnight oil, sir?"),
    "hello_morning": ("sentence", "morning greeting", "Good morning, sir. The coffee is on."),
    "hello_afternoon": ("sentence", "afternoon greeting", "Good afternoon, Master Parker."),
    "hello_evening": ("sentence", "evening greeting", "Evening, Master Parker. A quiet one, I hope."),
    "intro_urgent": ("sentence", "opening line when something urgent leads the list", "I've put the urgent matters first."),
    "intro_some": ("sentence", "opening line on an ordinary day with a few things worth knowing", "The overnight post, sir."),
    "intro_calm": ("sentence", "opening line when nothing is pressing", "All quiet at the manor. A few diversions below."),
    "sign": ("signoff", "sign-off at the bottom; must end with the name Alfred", "Do try to eat something. Alfred"),
    "fresh_heading": ("lead", "heading over the new reading for the morning", "Hot off the press"),
    "nws_alert": ("sentence", "after an official weather warning", "I would take it seriously, sir."),
    "forecast_alert": ("sentence", "after a rough-weather forecast", "Batten down accordingly."),
    "rain": ("sentence", "after a rainy day's forecast", "The umbrella is by the door."),
    "air_bad": ("sentence", "after unhealthy air quality", "I would keep the windows shut and the exertion indoors."),
    "air_ok": ("sentence", "after moderate, harmless air quality", "Nothing to trouble yourself over."),
    "commute": ("sentence", "after a slow drive warning", "Allow for it."),
    "pdx": ("sentence", "after airport delays", "Should you be collecting anyone, check before you leave."),
    "sick": ("sentence", "after flu or RSV running high", "Wash your hands, sir."),
    "kids_last_day": ("sentence", "after a family event's last day is today", "Your little one may never forgive you otherwise."),
    "jazz_lead": ("lead", "introduces a jazz show", "For something civilized"),
    "iss": ("sentence", "after a space station pass tonight", "Bright enough to wave at."),
    "full_moon": ("sentence", "after the full moon", "Gotham's criminals are fond of it."),
    "rare_bird": ("sentence", "after a rare bird sighting nearby", "Binoculars are in the hall closet."),
    "ski": ("sentence", "after fresh snow on Mt. Hood", "Shall I wax the skis?"),
    "coast_wild": ("sentence", "after huge waves at the coast", "Admire it from the window."),
    "bluray": ("sentence", "after a 4K Blu-ray sale ending soon", "The collection could use reinforcement."),
    "mushrooms": ("sentence", "after good mushroom foraging conditions", "A basket in the boot would not go amiss."),
    "sunset": ("sentence", "after a promising sunset", "I'd step outside, sir."),
    "solar_best": ("sentence", "after the solar panels' best day in a while", "Splendid."),
    "apod": ("sentence", "after NASA's picture of the day", "Worth a look on a big screen."),
    "science_lead": ("lead", "introduces a science finding", "A finding worth your coffee"),
    "news_lead": ("lead", "introduces the top news story, which may be grim, serious or political; keep it calm and neutral, never urgent, excited, cheerful or gossipy", "In the news this morning"),
    "read_lead": ("lead", "introduces a long read", "For a long sit with your tea"),
    "larder_lead": ("lead", "introduces a new local food product", "For the larder"),
    "markets_lead": ("lead", "introduces the market summary", "On the markets"),
    "property_lead": ("lead", "introduces the Portland housing summary", "Property, sir"),
    "win_lead": ("lead", "introduces a Blazers or Timbers win", "Good news"),
    "loss_lead": ("lead", "introduces a Blazers or Timbers loss", "I regret to report"),
}


# The news line introduces whatever the top story is, often grim: no cheer, alarm or gossip in front of it.
NEWS_LEAD_TONE = re.compile(r"\b(urgent\w*|alarm\w*|stirr\w*|excit\w*|thrill\w*|delight\w*|good|glad|happy|cheer\w*|"
                            r"splendid|wonderful|juicy|scandal\w*|gossip\w*|whisper\w*|intrigu\w*|curious|fascinat\w*)\b", re.I)


def refresh_alfred(data, sources):
    """Fresh asides for Alfred, the butler who writes the brief at the top of the page, so he doesn't
    say the same thing every morning. The page falls back to its own fixed lines for any key missing here."""
    recent = {k: v for k, v in (data.get("recent") or {}).items() if v >= (TODAY - dt.timedelta(days=21)).isoformat()}
    lines = {}
    keys = list(ALFRED_LINES)
    for start in range(0, len(keys), 10):
        batch = keys[start:start + 10]
        spec = "\n".join(f'- {k} ({ALFRED_LINES[k][0]}): {ALFRED_LINES[k][1]}. Old line: "{ALFRED_LINES[k][2]}"' for k in batch)
        used = list(recent)[-60:]
        schema = {"type": "object", "properties": {k: {"type": "array", "items": S, "minItems": 3, "maxItems": 5} for k in batch},
                  "required": batch, "additionalProperties": False}
        r = ask_model("You write lines for Alfred, a dry, warm, very British butler (in the manner of Batman's Alfred) who "
                      "writes Parker a short morning note about his day in Portland, Oregon. For each key below, write 4 "
                      "fresh, different lines in his voice. Keep each under 14 words. Never state facts, numbers, names, "
                      "places or dates: the page adds those around your line. A sentence ends with . ? or !. A lead is a "
                      "short phrase with no ending punctuation, since a colon follows it. A signoff ends with ', Alfred' or "
                      "'. Alfred'. Address him as sir or Master Parker now and then, not every line. Be witty but kind, and "
                      "vary the jokes. Don't reuse any of these recent lines: " + json.dumps(used, ensure_ascii=False),
                      spec, schema, temperature=0.9)  # a little invention is the point here
        for k in batch:
            kind = ALFRED_LINES[k][0]
            good = []
            for line in (r or {}).get(k) or []:
                line = clean(line, 120).replace("’", "'").strip('"')
                if kind == "lead":
                    line = line.rstrip(".:!?;, ")  # the page adds the colon
                if (not line or len(line.split()) > 16 or re.search(r"[\d<>{}\[\]]", line) or line in recent or line in good
                        or (kind == "lead" and re.search(r"[.:!?]$", line))
                        or (kind == "sentence" and not re.search(r"[.!?]$", line))
                        or (kind == "signoff" and not re.search(r"[,.]\s*Alfred$", line))
                        or (k == "news_lead" and NEWS_LEAD_TONE.search(line))):
                    continue
                good.append(line)
            if len(good) >= 2:
                lines[k] = good
        log(f"  lines {start + 1}-{start + len(batch)}: {sum(len(lines.get(k, [])) for k in batch)} kept")
    if not lines:
        return data  # keep yesterday's
    for v in lines.values():
        for line in v:
            recent[line] = TODAY.isoformat()
    return {"note": "Alfred's asides for the morning brief, written nightly by the local model.", "date": TODAY.isoformat(),
            "lines": lines, "recent": recent}


# ---------------------------------------------------------------- the evening edition

EVENING_BANNED = re.compile(r"\b(breaking|urgent|shocking|slams?|chaos|deadly|crisis|developing story|"
                            r"live (updates|coverage|blog)|exclusive|horrific|massive|experts? warn\w*)\b", re.I)
# Graphic words the model's draft may not use unless it's the day's major story.
EVENING_GRAPHIC = re.compile(r"\b(kill(s|ed|ing)?|dead|deaths?|dies|died|murder\w*|shoot\w*|shot|stab\w*|buried alive|"
                             r"rape\w*|abuse\w*|massacre|bodies|body|corpse|hit-and-run|gunman|assault\w*|torture\w*|"
                             r"molest\w*|overdose\w*|suicide|injur\w*|wounded|trapped|bomb\w*|attack\w*)\b", re.I)
EVENING_PREFER = ["NPR", "PBS NewsHour", "AP", "Associated Press", "BBC", "The Guardian", "Al Jazeera", "CBS News",
                  "ABC News", "NBC News", "Axios", "Politico", "OPB", "KGW", "KOIN", "KATU", "KPTV", "The Oregonian"]
EVENING_NO_NEXT = "No date is set yet."
EVENING_RETIRED = True  # the Kindle editions are no longer built
EVENING_STOP = {"about", "after", "again", "against", "amid", "before", "being", "between", "could", "during", "from",
                "have", "into", "just", "more", "most", "news", "over", "said", "says", "their", "there", "these",
                "they", "this", "those", "through", "under", "until", "what", "when", "where", "which", "while",
                "with", "would", "will", "your", "year", "years", "today", "week", "were", "than", "that", "then",
                "them", "been", "also", "some", "other", "first", "after", "make", "makes", "made", "back", "here"}
EVENING_TASK = """You are editing a calm evening news summary that Parker reads in bed, just before sleep. Using only the facts
in the articles below, fill the JSON fields.
- "unsuitable": true if the story is mainly graphic crime, violence or casualty detail, celebrity gossip or personal
  scandal, or if nothing new happened today. {major}
- "happened": what happened today, past tense, 2 to 3 plain sentences.
- "tonight": where things stand as of this evening, 1 to 2 sentences.
- "next": the next scheduled step with its day ("The House votes on Tuesday."), 8 to 15 words. If none is reported,
  "No date is set yet."
- "headline": 6 to 12 words, sentence case, present tense like a newspaper ("Colom wins Mississippi Senate seat"),
  declarative, subject first. Say what changed, not how anyone felt. No question marks, exclamation marks, colons or
  quotation marks.
- "happened" and "tonight" together: 70 to 100 words.
Rules: never use the words breaking, urgent, shocking, slams, chaos, deadly, crisis, exclusive, horrific, massive, or the
phrases "developing story", "live updates", "live coverage" or "experts warn". No exclamation marks, no questions, no
quotes of insults. Round numbers ("about 40", "nearly half") and use no more than two numbers. No casualty counts, injury
detail or descriptions of violence. No speculation. Never add a fact the articles don't state."""
EVENING_SCHEMA = {"type": "object", "additionalProperties": False,
                  "required": ["unsuitable", "headline", "happened", "tonight", "next"],
                  "properties": {"unsuitable": {"type": "boolean"}, "headline": S, "happened": S, "tonight": S, "next": S}}


def _sentence_case(head):
    """False when more than half the headline's words after the first are capitalised (Title Case)."""
    rest = [w for w in head.split()[1:] if w[:1].isalpha()]
    return not rest or sum(w[0].isupper() for w in rest) * 2 <= len(rest)


def _evening_ok(r, major=False):
    if not isinstance(r, dict) or r.get("unsuitable"):
        return False
    head, nxt = r.get("headline") or "", r.get("next") or ""
    every = " ".join([head, r.get("happened") or "", r.get("tonight") or "", nxt])
    n = len(" ".join([r.get("happened") or "", r.get("tonight") or "", nxt]).split())
    # The brief is 80-120 words across happened, tonight and next; 75-125 gives the small local model a little slack.
    return (5 <= len(head.split()) <= 14 and 75 <= n <= 125 and not re.search(r"[?!]", every)
            and ":" not in head and _sentence_case(head) and not EVENING_BANNED.search(every)
            and len(nxt.split()) <= 18 and (major or not EVENING_GRAPHIC.search(every)))


def _content_words(title):
    return {w for w in re.findall(r"[a-z][a-z'-]+", (title or "").lower()) if len(w) > 3 and w not in EVENING_STOP}


def _same_story(st, picked):
    """True when this candidate's title shares 3+ content words with a story already chosen."""
    words = _content_words(st.get("title"))
    return any(len(words & _content_words(p.get("title"))) >= 3 for p in picked)


def _evening_story(st, major):
    """The local model rewrites one story for bedtime from its articles. None when it isn't right for tonight."""
    outlets = [{"source": st.get("source"), "url": st.get("url")}] + list(st.get("also") or [])
    outlets.sort(key=lambda o: EVENING_PREFER.index(o.get("source")) if o.get("source") in EVENING_PREFER else 99)
    texts = []
    for o in outlets[:5]:
        if len(texts) >= 2:
            break
        try:
            text, _ = page_text({"url": o["url"]})
        except Exception as e:  # noqa: BLE001 - paywalls and blocks are common; the feed summary still counts
            log(f"    {o.get('source')}: {e}")
            continue
        if len(text) > 800:
            texts.append(f"[{o.get('source')}]\n{text[:5000]}")
    source = (f"Headline: {st.get('title')}\nSummary: {st.get('summary')}\n\n" + "\n\n".join(texts))[:LLM.get("max_chars_per_page", 12000)]
    task = EVENING_TASK.format(major="This is the day's biggest story, so never set unsuitable. Name the event in one "
                                     "plain sentence with no casualty detail, then the response." if major else "")
    for attempt in range(2):
        r = ask_checked(task, source, EVENING_SCHEMA)  # a second look against the articles catches made-up details
        if isinstance(r, dict) and r.get("unsuitable") and not major:
            log(f"    left out: {st.get('title')}")
            return None
        if isinstance(r, dict) and major:
            r["unsuitable"] = False
        if _evening_ok(r, major):
            r = {k: clean(v, 700) if isinstance(v, str) else v for k, v in r.items()}
            nxt = r["next"].strip()
            return {"url": st.get("url"), "title": st.get("title"), "source": st.get("source"), "utc": st.get("utc"),
                    "coverage": st.get("coverage"), "also": [a.get("source") for a in st.get("also") or []],
                    "headline": r["headline"].rstrip(". "), "happened": r["happened"], "tonight": r["tonight"],
                    "next": EVENING_NO_NEXT if not nxt or nxt.lower().startswith("no date") else nxt, "major": major}
        log(f"    draft didn't pass the checks{', trying again' if attempt == 0 else ''}")
    return None


def refresh_evening(data, sources):
    """The Evening Edition's stories: the day's three biggest, plus one from Portland, each rewritten by the
    model into a calm what-happened, where-it-stands, what's-next. Runs in the early evening (local\\setup.ps1);
    the overnight runs leave it alone.

    Retired with the Kindle editions: it now leaves the stories as they are, so a leftover 7 pm task does nothing."""
    if EVENING_RETIRED:
        log("  the Evening Edition is retired; skipping")
        return data
    if dt.datetime.now().hour < 15:
        log("  only runs in the evening")
        return data
    now = dt.datetime.now(dt.timezone.utc)
    if data.get("stories"):
        try:
            written = dt.datetime.fromisoformat(str(data.get("written_at")).replace("Z", "+00:00"))
        except ValueError:
            written = None
        if written and now - written <= dt.timedelta(hours=3):
            log("  already written tonight")
            return data
    git("fetch", "--quiet", "origin", "data")
    dash = json.loads(git("show", "FETCH_HEAD:dashboard.json"))
    news = dash.get("news") or {}

    def recent(items, hours):
        keep = []
        for it in items or []:
            try:
                if now - dt.datetime.fromisoformat(it["utc"].replace("Z", "+00:00")) <= dt.timedelta(hours=hours):
                    keep.append(it)
            except (KeyError, ValueError):
                keep.append(it)
        return sorted(keep, key=lambda x: -(x.get("coverage") or 0))

    big = recent(news.get("big"), 18)
    picked = []
    for k, st in enumerate(big[:8]):
        nxt = big[k + 1].get("coverage", 0) if k + 1 < len(big) else 0
        major = k == 0 and (st.get("coverage") or 0) >= max(6, 2 * nxt)
        if _same_story(st, picked):
            log(f"  same story as one already picked: {st.get('title')}")
            continue
        log(f"  {st.get('title')}")
        done = _evening_story(st, major)
        if done:
            picked.append(done)
        if len(picked) >= 3:
            break
    local_story = None
    for st in recent(news.get("local"), 24)[:8]:
        if _same_story(st, picked):
            log(f"  local, same story as a national one: {st.get('title')}")
            continue
        log(f"  local: {st.get('title')}")
        local_story = _evening_story(st, False)
        if local_story:
            break
    if not picked:
        return data  # the page falls back to the feed summaries
    return {"note": "The Evening Edition's stories, rewritten for bedtime by the local model.", "date": TODAY.isoformat(),
            "written_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "stories": picked, "local": local_story}


REFRESHERS = {
    "jazz": refresh_jazz, "concerts": refresh_concerts, "events": refresh_events, "kids": refresh_kids,
    "bluray": refresh_bluray, "foodfinds": refresh_foodfinds, "planahead": refresh_planahead,
    "skioutlook": refresh_skioutlook, "teams": refresh_teams, "marketbrief": refresh_marketbrief,
    "coast": refresh_coast, "restaurants": refresh_restaurants, "localmusic": refresh_localmusic,
    "liquor": refresh_liquor,
    "alfred": refresh_alfred, "evening": refresh_evening,
}


# ---------------------------------------------------------------- git

def git(*args, env=None, stdin=None):
    # Bytes in and out, so Windows never turns the JSON's line endings into CRLF.
    out = subprocess.run(["git", "-C", REPO, *args], check=True, capture_output=True, env=env,
                         input=stdin.encode("utf-8") if stdin is not None else None).stdout
    return out.decode("utf-8").strip()


def current_lists(names):
    """Reads each list from origin/main, so local edits in this folder never get pushed."""
    git("fetch", "--quiet", "origin", "main")
    base = git("rev-parse", "origin/main")
    lists = {}
    for n in names:
        try:
            lists[n] = json.loads(git("show", f"{base}:web/{n}.json"))
        except subprocess.CalledProcessError:  # a list this script starts before the cloud ever wrote it
            lists[n] = {}
    return base, lists


def push(base, files, branch):
    """Commits the files on top of origin/main without touching the working folder, then pushes."""
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
        git("read-tree", base, env=env)
        for path, text in files.items():
            blob = git("hash-object", "-w", "--stdin", stdin=text)
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        tree = git("write-tree", env=env)
    names = ", ".join(os.path.splitext(os.path.basename(p))[0] for p in files)
    commit = git("commit-tree", tree, "-p", base, "-m", f"Local model refresh: {names}")
    # A night's work shouldn't be lost to a short GitHub outage, so try a few times and log why it failed.
    for wait in (30, 120, 300, None):
        try:
            git("push", "--force", "origin", f"{commit}:refs/heads/{branch}")
            return commit
        except subprocess.CalledProcessError as e:
            log(f"git push failed: {(e.stderr or b'').decode('utf-8', 'replace').strip() or 'no message from git'}")
            if wait is None:
                raise
            log(f"  trying again in {wait}s")
            time.sleep(wait)


# ---------------------------------------------------------------- main

def dump(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def check_sources():
    for name, sources in CONFIG["lists"].items():
        flat = [s for group in sources.values() for s in group] if isinstance(sources, dict) else sources
        for src in flat:
            try:
                text, links = page_text(src, max_age_days=7)
                verdict = "OK" if len(text) >= 200 else "almost no text (needs JavaScript?)"
                print(f"{name:11} {src['name']:38} {verdict}: {len(text)} chars, {len(links)} links")
            except Exception as e:  # noqa: BLE001
                print(f"{name:11} {src['name']:38} FAILED: {e}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated list names, e.g. jazz,kids")
    ap.add_argument("--dry-run", action="store_true", help="write results to local/out/ instead of pushing")
    ap.add_argument("--check-sources", action="store_true", help="fetch every source and report, then stop")
    ap.add_argument("--search", metavar="QUERY", help="run one web search through Open WebUI, print the results, then stop")
    args = ap.parse_args()
    watch_parent()
    if args.search:
        try:
            print(json.dumps(web_search(args.search), indent=2, ensure_ascii=False))
        except RuntimeError as e:
            sys.exit(str(e))
        return 0
    if args.check_sources:
        check_sources()
        return 0

    names = [n.strip() for n in args.only.split(",")] if args.only else list(REFRESHERS)
    unknown = [n for n in names if n not in REFRESHERS]
    if unknown:
        sys.exit(f"Unknown list(s): {', '.join(unknown)}. Choose from {', '.join(REFRESHERS)}.")
    try:
        ids = [m["id"] for m in json.load(urllib.request.urlopen(LLM["url"] + "/v1/models", timeout=60))["data"]]
    except Exception as e:  # noqa: BLE001
        sys.exit(f"LM Studio is not answering at {LLM['url']}: {e}")
    if LLM["model"] not in ids:
        # LM Studio sometimes lists a model without its publisher prefix.
        short = LLM["model"].split("/")[-1]
        match = [i for i in ids if i.split("/")[-1].startswith(short)] or ids
        if not match:
            sys.exit("LM Studio has no model loaded.")
        log(f"Model {LLM['model']} not listed by LM Studio ({', '.join(ids)}); using {match[0]}")
        LLM["model"] = match[0]
    try:
        reply = _post("/v1/chat/completions", {
            "model": LLM["model"], "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 20,
            "chat_template_kwargs": {"enable_thinking": False}, "reasoning_effort": "none"})
    except Exception as e:  # noqa: BLE001
        sys.exit(f"LM Studio is not answering at {LLM['url']} with model {LLM['model']}: {e}")
    message = reply["choices"][0]["message"]
    if message.get("reasoning_content") and not (message.get("content") or "").strip():
        # With thinking on, one page takes 5+ minutes and usually runs out of tokens.
        sys.exit(f"{LLM['model']} is still thinking before it answers. Turn thinking off for it in LM Studio "
                 "(My Models, the gear next to the model), then run again.")

    if "teams" in names:
        prefetch_reddit([s["url"] for team in CONFIG["lists"]["teams"].values() for s in team if "reddit.com" in s["url"]])
    base, lists = current_lists(names)
    changed, failed = {}, []
    for name in names:
        log(f"{name}:")
        before = dump(lists[name])
        errors_before = MODEL_ERRORS[0]
        try:
            data = REFRESHERS[name](json.loads(before), CONFIG["lists"][name])
        except Exception as e:  # noqa: BLE001 - keep going with the other lists
            log(f"  failed: {e!r}")
            failed.append(name)
            continue
        if MODEL_ERRORS[0] > errors_before:
            # The model crashed or refused for some of this list's pages (GPU faults, say), so the list
            # may be missing things. Report it as failed so the cloud runs redo it instead of skipping it.
            log(f"  {MODEL_ERRORS[0] - errors_before} model error(s), so this list counts as failed tonight")
            failed.append(name)
        data = portland.scrub(data)  # Portland, Oregon only: drop anything about Portland, Maine
        data = season.scrub(data, dt.date.today())  # no Christmas picks after Dec 25 (until November)
        if dump(data) != before:
            data["updated"] = TODAY.isoformat()
            changed[f"web/{name}.json"] = dump(data)
            log(f"  changed")
        else:
            log(f"  no change")

    # Tell the cloud runs what was done tonight, so they only step in when this PC didn't.
    status = {"date": TODAY.isoformat(), "ran_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "lists": {n: "failed" if n in failed else "changed" if f"web/{n}.json" in changed else "unchanged" for n in names},
              "web_search": "ok" if SEARCHES["ok"] and not SEARCHES["failed"] else "partly failed" if SEARCHES["ok"]
                            else "failed" if SEARCHES["failed"] else "none due"}
    if args.only:  # a partial run keeps tonight's earlier results for the other lists
        try:
            before = json.loads(git("show", f"{base}:web/localstatus.json"))
            if before.get("date") == TODAY.isoformat():
                status["lists"] = {**before.get("lists", {}), **status["lists"]}
        except subprocess.CalledProcessError:
            pass
    if not changed:
        log("Nothing changed.")
    changed["web/localstatus.json"] = dump(status)
    if args.dry_run:
        out = os.path.join(HERE, "out")
        os.makedirs(out, exist_ok=True)
        for path, text in changed.items():
            with open(os.path.join(out, os.path.basename(path)), "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        log(f"Dry run: wrote {len(changed)} file(s) to {out}")
    else:
        commit = push(base, changed, CONFIG.get("push_branch", "claude/local-lists"))
        log(f"Pushed {commit[:8]} with {len(changed) - 1} list(s) and the run report; the publish workflow copies them to main.")
    if failed:
        log(f"Failed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
