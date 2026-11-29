"""
Daily digest -> Notion page.

Sections: last night's scores, upcoming games, market snapshot, random dish.

Outputs (each is optional; set the env vars for the ones you want):
  Notion page   - NOTION_TOKEN + NOTION_PAGE_ID
  Website JSON  - DIGEST_JSON_PATH (e.g. digest.json); rendered by digest.html on the site.
                  Contains the same content as the Notion page.

Other env vars:
  FINNHUB_API_KEY     - free key from finnhub.io
  SERPAPI_API_KEY     - optional; web search (JSTOR + wider web) for the reading section
  GOOGLE_ACCOUNT      - Gmail address of the dedicated newsletter inbox
  GOOGLE_ACCOUNT_KEY  - Gmail App Password for that account (keep secret)
  PODCAST_PRIVATE_FEEDS - optional; Patreon/private feeds, one per line as 'Name | URL' (keep secret)
  ARENA_ACCESS_TOKEN  - optional; Are.na personal access token (only needed for private channels)
"""
import html
import imaplib
import json
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from urllib.parse import quote, urlparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

# ----------------------------- CONFIG ---------------------------------
TZ = ZoneInfo("America/New_York")
UPCOMING_DAYS = 7
ARCHIVE_RETENTION_DAYS = 30  # archived digests older than this get moved to Notion trash

# league key -> (ESPN sport, ESPN league, [team names as ESPN displays them])
TEAMS = {
    "NBA": ("basketball", "nba", ["Sacramento Kings"]),
    "MLB": ("baseball", "mlb", ["Cleveland Guardians"]),
    "NFL": ("football", "nfl", ["San Francisco 49ers"]),
    "NHL": ("hockey", "nhl", ["San Jose Sharks"]),
}

# Weather location (Open-Meteo uses lat/lon). Change to your own.
WEATHER_LOCATION = {"name": "Cleveland Heights, OH", "lat": 41.52, "lon": -81.56}

# Weekly reminders: 0=Monday ... 6=Sunday. Edit freely.
REMINDERS = {
    0: ["Set Fantasy Basketball Lineup"],
    1: ["Fantasy Football Waivers Day"],
    3: ["Set Fantasy Football Lineup","Rec League Basketball"],
    6: ["Set Fantasy Football Lineup"],
}

# Days of the Month Reminder
DOM_REMINDERS= {
  1: ["Pay Rent"],
  2: ["Pay Rent"],
  3: ["Pay Rent"],
}

ON_THIS_DAY_COUNT = 3

# Podcasts. Public feeds go here. Patreon/private feeds go in the PODCAST_PRIVATE_FEEDS
# secret instead (see the PODCASTS section), because those links are personal passwords.
PODCAST_FEEDS = [
    {"name": "The Zach Lowe Show", "url": "https://podcasts.apple.com/us/podcast/the-zach-lowe-show/id1805478723"},
    {"name": "Pablo Torre Finds Out", "url": "https://podcasts.apple.com/us/podcast/pablo-torre-finds-out/id1685093486"},
    {"name": "Doomscroll", "url": "https://podcasts.apple.com/us/podcast/doomscroll-with-joshua-citarella/id1513817688"},
    {"name": "Ones and Tooze", "url": "https://podcasts.apple.com/us/podcast/ones-and-tooze/id1584397047"}
    # {"name": "Show name", "url": "https://example.com/feed.xml"},
    # An Apple Podcasts page link also works (name is optional then):
    # {"url": "https://podcasts.apple.com/us/podcast/some-show/id1234567890"},
]
PODCAST_LOOKBACK_DAYS = 3        # show each podcast's newest episode if it was published in the last N days
PODCAST_MAX_SHOWN = 15           # max number of podcasts listed
PODCASTS_PRIVATE_ON_WEBSITE = True   # True: Patreon/private episodes also appear on the website JSON

# Newsletters: every email that arrived in the dedicated Gmail inbox in the last N days is listed.
# Needs the GOOGLE_ACCOUNT (address) and GOOGLE_ACCOUNT_KEY (Gmail App Password) secrets.
NEWSLETTER_LOOKBACK_DAYS = 3         # show emails received in the last N days
NEWSLETTER_MAX_SHOWN = 30            # cap on how many are listed
NEWSLETTER_SKIP_SENDERS = ()         # optional: skip senders containing any of these, e.g. ("accounts.google.com",)
NEWSLETTERS_PRIVATE_ON_WEBSITE = False  # True: inbox emails also appear on the website JSON (False keeps them Notion-only)

# New music from artists you scrobble on Last.fm (needs LASTFM_API_KEY + LASTFM_USER secrets)
LASTFM_LOOKBACK_DAYS = 730     # build your artist list from the last N days of listening (730 = 2 years)
LASTFM_TOP_ARTISTS = 250       # ...and watch your top N artists from that window
LASTFM_FALLBACK_PERIOD = "12month"  # used only if the date-range lookup fails
NEW_MUSIC_LOOKBACK_DAYS = 14   # show releases from the last N days...
NEW_MUSIC_AHEAD_DAYS = 14      # ...and announced ones coming in the next N days
NEW_MUSIC_NOTIFY_DAYS = 2      # phone alert for releases this recent
NEW_MUSIC_MAX_NAME_LOOKUPS = 60  # cap on slow by-name artist lookups (1 per ~second each)

# Book you're currently reading -> used to find a related scholarly article.
# Update these when you start a new book. extra_keywords are optional topics.
CURRENT_BOOK = {
    "title": "The Shame Of The Cities",
    "author": "Lincoln Steffens",
    "extra_keywords": "muckraking journalism corruption",
}

# Random links from an Are.na channel (public channels need no token).
ARENA_CHANNEL = "daily-digest-links"   # channel slug (from are.na/mich-halv/daily-digest-links) or numeric id
ARENA_LINK_COUNT = 5                   # how many random links to show each day
ARENA_MAX_PAGE_FETCHES = 6             # safety cap on API calls per run (Are.na asks clients not to crawl)

INDEXES = {"S&P 500 (SPY)": "SPY", "Nasdaq 100 (QQQ)": "QQQ", "Dow (DIA)": "DIA"}
WATCHLIST = ["AAPL", "VOO", "NVDA"]

# Wikimedia asks API users to identify themselves with contact info in the User-Agent.
WIKI_CONTACT = "mikehalverson916@gmail.com"

DISH_CATEGORIES = [
    "Category:Soups", "Category:Stews", "Category:Salads",
    "Category:Street_food", "Category:Casseroles", "Category:Sandwiches",
    "Category:Pasta_dishes", "Category:Rice_dishes", "Category:Noodle_dishes",
    "Category:Dumplings", "Category:Curries", "Category:Main_courses",
]

HEADERS = {"User-Agent": "daily-digest/0.1 (personal project)"}


def _require(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(
            f"Missing secret/env var {name}. In GitHub: Settings > Secrets and variables > "
            f"Actions > New repository secret (the name must match exactly)."
        )
    return value


def _clean_page_id(raw):
    """Accept a bare ID, a dashed ID, or a full Notion URL; return the 32-char ID."""
    raw = raw.split("?")[0]
    match = re.search(r"([0-9a-fA-F]{32})(?!.*[0-9a-fA-F]{32})", raw.replace("-", ""))
    if not match:
        raise SystemExit("NOTION_PAGE_ID doesn't contain a valid 32-character page ID.")
    return match.group(1)


NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "").strip()          # optional: Notion output
_raw_page_id = os.environ.get("NOTION_PAGE_ID", "").strip()
NOTION_PAGE_ID = _clean_page_id(_raw_page_id) if _raw_page_id else ""
DIGEST_JSON_PATH = os.environ.get("DIGEST_JSON_PATH", "").strip()  # optional: website output
FINNHUB_KEY = os.environ.get("FINNHUB_API_KEY", "")
LASTFM_KEY = os.environ.get("LASTFM_API_KEY", "")      # optional: new-music section
LASTFM_USER = os.environ.get("LASTFM_USER", "")
MUSICBRAINZ_CONTACT = os.environ.get("MUSICBRAINZ_CONTACT", "personal project")  # an email is polite
SERPAPI_KEY = os.environ.get("SERPAPI_API_KEY", "")    # optional: web search for the reading section
ARENA_TOKEN = os.environ.get("ARENA_ACCESS_TOKEN", "").strip()  # optional: only for private channels
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")        # optional: phone push via ntfy.sh
NOTION_USER_ID = os.environ.get("NOTION_USER_ID", "")  # optional: @-mention yourself on the page
GOOGLE_ACCOUNT = os.environ.get("GOOGLE_ACCOUNT", "").strip()                      # Gmail address for newsletters
GOOGLE_ACCOUNT_KEY = os.environ.get("GOOGLE_ACCOUNT_KEY", "").replace(" ", "")      # Gmail App Password


# ------------------------- NOTION BLOCK HELPERS -----------------------
def _rich(text):
    return [{"type": "text", "text": {"content": text[:2000]}}]


def heading(text):
    return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": _rich(text)}}


def paragraph(text):
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": _rich(text)}}


def bullet(text):
    return {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": _rich(text)},
    }


def divider():
    return {"object": "block", "type": "divider", "divider": {}}


def image(url):
    return {
        "object": "block",
        "type": "image",
        "image": {"type": "external", "external": {"url": url}},
    }


def linked_paragraph(label, url):
    return {
        "object": "block",
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "text": {"content": label[:2000], "link": {"url": url}}}]},
    }


def link_bullet(label, url, tail=""):
    parts = [{"type": "text", "text": {"content": label[:300], "link": {"url": url}}}]
    if tail:
        parts.append({"type": "text", "text": {"content": tail[:1500]}})
    return {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": parts}}


def todo(text):
    return {"object": "block", "type": "to_do", "to_do": {"rich_text": _rich(text), "checked": False}}


# ------------------------------ SPORTS --------------------------------
def espn_events(sport, league, dates):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
    r = requests.get(url, params={"dates": dates, "limit": 300}, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json().get("events", [])


def involves_team(event, names):
    comp = event["competitions"][0]["competitors"]
    return any(c["team"]["displayName"] in names for c in comp)


def sports_blocks():
    now = datetime.now(TZ)
    yesterday = (now - timedelta(days=1)).strftime("%Y%m%d")

    results, notes = [], []
    upcoming, seen = [], set()
    for label, (sport, league, names) in TEAMS.items():
        # Last night's finals
        try:
            for e in espn_events(sport, league, yesterday):
                if involves_team(e, names) and e["status"]["type"]["state"] == "post":
                    comps = e["competitions"][0]["competitors"]
                    away = next(c for c in comps if c["homeAway"] == "away")
                    home = next(c for c in comps if c["homeAway"] == "home")
                    results.append(
                        f"[{label}] {away['team']['displayName']} {away['score']} @ "
                        f"{home['team']['displayName']} {home['score']}  ({e['status']['type']['shortDetail']})"
                    )
        except Exception as exc:
            notes.append(f"[{label}] results unavailable ({exc})")

        # Upcoming games: one request per day (ESPN rejected the multi-day range form)
        failures, last_exc = 0, None
        for offset in range(UPCOMING_DAYS + 1):
            day = (now + timedelta(days=offset)).strftime("%Y%m%d")
            try:
                events = espn_events(sport, league, day)
            except Exception as exc:
                failures, last_exc = failures + 1, exc
                continue
            for e in events:
                if (
                    involves_team(e, names)
                    and e["status"]["type"]["state"] == "pre"
                    and e["id"] not in seen
                ):
                    seen.add(e["id"])
                    when = datetime.fromisoformat(e["date"].replace("Z", "+00:00")).astimezone(TZ)
                    upcoming.append((when, f"[{label}] {e['name']}  - {when:%a %b %d, %I:%M %p}"))
        if failures == UPCOMING_DAYS + 1:
            notes.append(f"[{label}] schedule unavailable ({last_exc})")

    upcoming.sort(key=lambda x: x[0])
    blocks = [heading("Last night")]
    blocks += [bullet(r) for r in results] or [paragraph("No games for your teams last night.")]
    blocks += [heading("Coming up")]
    blocks += [bullet(t) for _, t in upcoming[:12]] or [paragraph("Nothing scheduled this week.")]
    blocks += [paragraph(n) for n in notes]
    return blocks


# ------------------------------ MARKETS -------------------------------
def finnhub(path, **params):
    params["token"] = FINNHUB_KEY
    r = requests.get(f"https://finnhub.io/api/v1/{path}", params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def quote_line(name, symbol):
    q = finnhub("quote", symbol=symbol)
    if not q.get("c"):
        return f"{name}: no data"
    arrow = "▲" if q["d"] >= 0 else "▼"
    return f"{name}: {q['c']:.2f}  {arrow} {q['d']:+.2f} ({q['dp']:+.2f}%)"


def market_blocks():
    blocks = [heading("Markets")]
    try:
        for name, sym in INDEXES.items():
            blocks.append(bullet(quote_line(name, sym)))
        blocks.append(paragraph("Watchlist"))
        for sym in WATCHLIST:
            blocks.append(bullet(quote_line(sym, sym)))

        today = datetime.now(TZ).date()
        cal = finnhub(
            "calendar/earnings",
            **{"from": today.isoformat(), "to": (today + timedelta(days=7)).isoformat()},
        )
        mine = [e for e in cal.get("earningsCalendar", []) if e.get("symbol") in WATCHLIST]
        if mine:
            blocks.append(paragraph("Upcoming earnings"))
            for e in sorted(mine, key=lambda x: x["date"]):
                blocks.append(bullet(f"{e['symbol']} reports {e['date']}"))
    except Exception as exc:
        blocks.append(paragraph(f"Market data unavailable ({exc})"))
    return blocks


# ------------------------------ WIKIPEDIA -----------------------------
_WIKI_API = "https://en.wikipedia.org/w/api.php"
_wiki_last_call = [0.0]


def _wiki_headers():
    # Format recommended by Wikimedia: tool name/version (contact) library/version
    return {"User-Agent": f"daily-digest/0.1 ({WIKI_CONTACT}) python-requests/{requests.__version__}"}


def _wiki_get(url, **params):
    """Polite Wikimedia GET.
    - identifies us with a contact email
    - keeps requests at least 1 second apart, one at a time
    - sends maxlag so MediaWiki can ask us to back off when its servers are busy
    - on 429/5xx or a maxlag reply, waits (honoring Retry-After) and retries a few times
    """
    is_action_api = url.endswith("api.php")
    if is_action_api:
        params.setdefault("maxlag", 5)
    last, why = None, ""
    for attempt in range(4):
        gap = time.monotonic() - _wiki_last_call[0]
        if gap < 1.0:
            time.sleep(1.0 - gap)
        r = requests.get(url, params=params, headers=_wiki_headers(), timeout=30)
        _wiki_last_call[0] = time.monotonic()

        busy = r.status_code in (429, 502, 503, 504)
        if not busy and is_action_api:
            try:
                body = r.json()
            except ValueError:
                body = {}
            busy = isinstance(body, dict) and body.get("error", {}).get("code") == "maxlag"
        if not busy:
            r.raise_for_status()
            return r

        last, why = r, f"HTTP {r.status_code}"
        try:
            wait = int(r.headers.get("Retry-After", 0))
        except (TypeError, ValueError):
            wait = 0
        time.sleep(min(wait or 5 * 2 ** attempt, 60))  # 5s, 10s, 20s, 40s unless the server says otherwise
    if last is not None and last.status_code >= 400:
        last.raise_for_status()
    raise RuntimeError(f"Wikipedia is busy ({why}); will try again tomorrow")


def wiki_members(category):
    """One request: the articles and subcategories directly inside a category."""
    r = _wiki_get(
        _WIKI_API, action="query", list="categorymembers", cmtitle=category,
        cmtype="page|subcat", cmnamespace="0|14", cmlimit=500, format="json",
    )
    titles = [m["title"] for m in r.json().get("query", {}).get("categorymembers", [])]
    pages = [t for t in titles if not t.startswith("Category:")]
    subcats = [t for t in titles if t.startswith("Category:")]
    return pages, subcats


# Wikipedia categories / summaries containing these words are not dishes
# (companies, brands, restaurants, people, media, etc.).
NOT_DISH = re.compile(
    r"compan|brand|restaurant|business|establishment|manufactur|chain|cookbook|festival|"
    r"museum|people|births|deaths|chefs?\b|films?\b|television|album|magazine|organi[sz]ation|"
    r"stores?\b|retail|caf[eé]s|bakeries|supermarket|cookware|utensil|appliance|equipment|"
    r"lists?\b|awards?|competition|surname|given name|disambiguation|"
    r"brewer|distiller|winer|\bwines?\b|beer|spirits|liqueur|cocktail",
    re.IGNORECASE,
)
NOT_DISH_SUMMARY = re.compile(
    r"\b(company|brand|manufacturer|corporation|restaurant chain|chain of|franchise|"
    r"headquartered|founded in|enterprise|retailer|supermarket|village|town|surname)\b",
    re.IGNORECASE,
)


def find_dish_title(max_depth=3, attempts=4):
    """Walk down a food category tree until we land on a page (one request per step)."""
    for _ in range(attempts):
        category = random.choice(DISH_CATEGORIES)
        for _depth in range(max_depth + 1):
            pages, subcats = wiki_members(category)
            pages = [t for t in pages if not NOT_DISH.search(t) and not t.startswith("Index of")]
            subcats = [c for c in subcats if not NOT_DISH.search(c)]
            if pages and (not subcats or random.random() < 0.6):
                return random.choice(pages)
            if not subcats:
                break
            category = random.choice(subcats)
    raise RuntimeError("no dish pages found after several tries")


def fetch_dish_page(title):
    """One request: summary, thumbnail, link, categories and disambiguation flag for a page."""
    r = _wiki_get(
        _WIKI_API, action="query", format="json", formatversion=2, redirects=1, titles=title,
        prop="categories|extracts|pageimages|info|description|pageprops",
        cllimit="max", clshow="!hidden", exintro=1, explaintext=1, exsentences=4,
        piprop="thumbnail", pithumbsize=640, inprop="url", ppprop="disambiguation",
    )
    pages = r.json().get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        return None
    pg = pages[0]
    return {
        "title": pg.get("title", title),
        "description": pg.get("description", ""),
        "extract": (pg.get("extract") or "").strip(),
        "thumb": pg.get("thumbnail", {}).get("source", ""),
        "url": pg.get("fullurl", ""),
        "categories": [c["title"] for c in pg.get("categories", [])],
        "disambiguation": "disambiguation" in pg.get("pageprops", {}),
    }


def looks_like_dish(page):
    """Reject companies, brands, people, etc. using the page's own categories and summary."""
    text = f"{page['description']} {page['extract'][:300]}"
    if NOT_DISH_SUMMARY.search(text):
        return False
    return not any(NOT_DISH.search(c) for c in page["categories"])


def dish_blocks():
    blocks = [heading("Random dish")]
    try:
        page = None
        for _ in range(5):  # keep trying until a candidate passes the dish check
            candidate = fetch_dish_page(find_dish_title())
            if candidate and not candidate["disambiguation"] and looks_like_dish(candidate):
                page = candidate
                break
        if page is None:
            raise RuntimeError("couldn't find a dish page that passed the filters")
        if page["thumb"]:
            blocks.append(image(page["thumb"]))
        blocks.append(paragraph(page["title"]))
        blocks.append(paragraph(page["extract"]))
        blocks.append(paragraph(f"{page['url']}  (Wikipedia, CC BY-SA)"))
    except Exception as exc:
        blocks.append(paragraph(f"Couldn't fetch a dish today ({exc})"))
    return blocks


# ------------------------------ REMINDERS -----------------------------
def todays_tasks(now):
    """Weekday + day-of-month reminders, as a fresh list (never mutates the config)."""
    return list(REMINDERS.get(now.weekday(), [])) + list(DOM_REMINDERS.get(now.day, []))


def reminder_blocks(now):
    tasks = todays_tasks(now)
    if not tasks:
        return []
    return [heading("Today's reminders")] + [todo(t) for t in tasks] + [divider()]


# ------------------------------ WEATHER -------------------------------
WMO = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Freezing fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light showers", 81: "Showers", 82: "Heavy showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Severe thunderstorm with hail",
}


def weather_blocks():
    blocks = [heading(f"Weather - {WEATHER_LOCATION['name']}")]
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": WEATHER_LOCATION["lat"],
                "longitude": WEATHER_LOCATION["lon"],
                "current": "temperature_2m,apparent_temperature,weather_code",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                         "precipitation_probability_max,wind_speed_10m_max",
                "temperature_unit": "fahrenheit",
                "wind_speed_unit": "mph",
                "timezone": str(TZ),
                "forecast_days": 1,
            },
            headers=HEADERS, timeout=20,
        )
        r.raise_for_status()
        d = r.json()
        cur, day = d["current"], d["daily"]
        blocks.append(paragraph(
            f"Now: {cur['temperature_2m']:.0f}F (feels {cur['apparent_temperature']:.0f}F), "
            f"{WMO.get(cur['weather_code'], 'n/a')}"
        ))
        blocks.append(paragraph(
            f"Today: {WMO.get(day['weather_code'][0], 'n/a')}, "
            f"high {day['temperature_2m_max'][0]:.0f}F / low {day['temperature_2m_min'][0]:.0f}F, "
            f"{day['precipitation_probability_max'][0]}% chance of precipitation, "
            f"wind up to {day['wind_speed_10m_max'][0]:.0f} mph"
        ))
    except Exception as exc:
        blocks.append(paragraph(f"Weather unavailable ({exc})"))
    return blocks


# ------------------------------ ON THIS DAY ---------------------------
def history_blocks(now):
    blocks = [heading("This day in history")]
    try:
        r = _wiki_get(f"https://en.wikipedia.org/api/rest_v1/feed/onthisday/events/{now:%m}/{now:%d}")
        events = r.json()["events"]
        for e in sorted(random.sample(events, min(ON_THIS_DAY_COUNT, len(events))), key=lambda x: x["year"]):
            blocks.append(bullet(f"{e['year']}: {e['text']}"))
    except Exception as exc:
        blocks.append(paragraph(f"History unavailable ({exc})"))
    return blocks


# ------------------------------ BOOK ARTICLE --------------------------
def _crossref(query, extra_filter=""):
    r = requests.get(
        "https://api.crossref.org/works",
        params={
            "query.bibliographic": query,
            "filter": "type:journal-article,has-abstract:true" + extra_filter,
            "rows": 10,
            "select": "title,author,container-title,issued,DOI,URL,abstract",
        },
        headers=HEADERS, timeout=25,
    )
    r.raise_for_status()
    return r.json()["message"]["items"]


def _crossref_article_blocks():
    blocks = [heading("Reading: related article")]
    book = CURRENT_BOOK
    if book["title"] == "Your Book Title":
        return blocks + [paragraph("Set CURRENT_BOOK in the script to get a related article.")]
    try:
        query = f"{book['title']} {book['author']} {book['extra_keywords']}".strip()
        # Prefer items with JSTOR DOIs (prefix 10.2307); fall back to any journal article.
        items = _crossref(query, ",prefix:10.2307") or _crossref(query)
        items = [i for i in items if i.get("title")]
        if not items:
            return blocks + [paragraph(f"No related article found for {book['title']}.")]
        item = random.choice(items[:5])

        title = item["title"][0]
        authors = ", ".join(
            f"{a.get('given', '')} {a.get('family', '')}".strip() for a in item.get("author", [])[:3]
        ) or "Unknown author"
        journal = (item.get("container-title") or [""])[0]
        year = (item.get("issued", {}).get("date-parts") or [[None]])[0][0]
        abstract = re.sub(r"<[^>]+>", "", item.get("abstract", "")).strip()
        doi = item["DOI"]
        url = (
            "https://www.jstor.org/stable/" + doi.split("/", 1)[1]
            if doi.startswith("10.2307/")
            else f"https://doi.org/{doi}"
        )

        blocks.append(paragraph(f"Because you're reading {book['title']} by {book['author']}:"))
        blocks.append(linked_paragraph(title, url))
        blocks.append(paragraph(f"{authors} - {journal} ({year})"))
        if abstract:
            blocks.append(paragraph(abstract[:600] + ("..." if len(abstract) > 600 else "")))
    except Exception as exc:
        blocks.append(paragraph(f"Article lookup unavailable ({exc})"))
    return blocks


# ------------------------------ NEW MUSIC -----------------------------
SKIP_SECONDARY = {"compilation", "live", "remix", "dj-mix", "demo", "interview", "spokenword"}
MB_BATCH = 15  # artists per MusicBrainz query


def _mb_get(path, **params):
    """MusicBrainz GET with ~1 req/sec pacing and retries on 429/502/503/504."""
    last = None
    for attempt in range(4):
        time.sleep(1.1)  # MusicBrainz allows ~1 request/second
        r = requests.get(
            f"https://musicbrainz.org/ws/2/{path}",
            params={**params, "fmt": "json"},
            headers={"User-Agent": f"daily-digest/0.1 ({MUSICBRAINZ_CONTACT})"},
            timeout=30,
        )
        if r.status_code in (429, 502, 503, 504):
            last = r
            try:
                wait = int(r.headers.get("Retry-After", 0))
            except (TypeError, ValueError):
                wait = 0
            time.sleep(min(wait or 4 * 2 ** attempt, 30))  # 4s, 8s, 16s, 32s (capped at 30)
            continue
        r.raise_for_status()
        return r.json()
    last.raise_for_status()


def _lastfm(method, **params):
    r = requests.get(
        "https://ws.audioscrobbler.com/2.0/",
        params={"method": method, "user": LASTFM_USER, "api_key": LASTFM_KEY, "format": "json", **params},
        headers=HEADERS, timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(data.get("message", "Last.fm error"))
    return data


def lastfm_top_artists():
    """Top artists by plays over the last LASTFM_LOOKBACK_DAYS, as [(name, mbid)]."""
    try:
        end = int(time.time())
        start = end - LASTFM_LOOKBACK_DAYS * 86400
        chart = _lastfm("user.getweeklyartistchart", **{"from": start, "to": end})
        artists = chart.get("weeklyartistchart", {}).get("artist", [])
        if isinstance(artists, dict):  # a single result comes back as an object, not a list
            artists = [artists]
        if artists:
            artists.sort(key=lambda a: int(a.get("playcount", 0)), reverse=True)
            return [(a["name"], a.get("mbid", "")) for a in artists[:LASTFM_TOP_ARTISTS]]
    except Exception as exc:
        print(f"Last.fm date-range lookup failed ({exc}); falling back to period={LASTFM_FALLBACK_PERIOD}")
    data = _lastfm("user.gettopartists", period=LASTFM_FALLBACK_PERIOD, limit=LASTFM_TOP_ARTISTS)
    return [(a["name"], a.get("mbid", "")) for a in data["topartists"]["artist"]]


def new_music_blocks(now):
    """Returns (blocks, fresh) where fresh = very recent releases worth a phone alert."""
    blocks = [heading("New music from your artists")]
    fresh = []
    if not (LASTFM_KEY and LASTFM_USER):
        return blocks + [paragraph("Add LASTFM_API_KEY and LASTFM_USER secrets to enable this section.")], fresh
    try:
        id_to_name, lookups, skipped, lookup_failures = {}, 0, 0, 0
        for name, mbid in lastfm_top_artists():  # already ordered most-played first
            if not mbid:  # Last.fm doesn't always know the MusicBrainz ID; look it up by name
                if lookups >= NEW_MUSIC_MAX_NAME_LOOKUPS:
                    skipped += 1
                    continue
                lookups += 1
                try:
                    hits = _mb_get("artist", query=f'artist:"{name}"', limit=1).get("artists", [])
                except Exception:
                    lookup_failures += 1
                    skipped += 1
                    if lookup_failures >= 3:  # MusicBrainz is struggling; stop making slow lookups
                        lookups = NEW_MUSIC_MAX_NAME_LOOKUPS
                    continue
                if hits and hits[0].get("score", 0) >= 95 and hits[0]["name"].lower() == name.lower():
                    mbid = hits[0]["id"]
            if mbid:
                id_to_name[mbid] = name

        today = now.date()
        start = (today - timedelta(days=NEW_MUSIC_LOOKBACK_DAYS)).isoformat()
        end = (today + timedelta(days=NEW_MUSIC_AHEAD_DAYS)).isoformat()
        notify_from = (today - timedelta(days=NEW_MUSIC_NOTIFY_DAYS)).isoformat()

        found = {}
        ids = list(id_to_name)
        batches = failed_batches = 0
        for i in range(0, len(ids), MB_BATCH):
            artist_clause = " OR ".join(f"arid:{m}" for m in ids[i:i + MB_BATCH])
            query = (
                f"({artist_clause}) AND firstreleasedate:[{start} TO {end}] "
                "AND (primarytype:album OR primarytype:ep OR primarytype:single)"
            )
            batches += 1
            try:
                groups = _mb_get("release-group", query=query, limit=100).get("release-groups", [])
            except Exception:
                failed_batches += 1
                continue
            for rg in groups:
                secondary = {t.lower() for t in rg.get("secondary-types", [])}
                date = rg.get("first-release-date", "")
                if secondary & SKIP_SECONDARY or len(date) != 10:
                    continue
                artist = "".join(c.get("name", "") + c.get("joinphrase", "") for c in rg.get("artist-credit", []))
                found[rg["id"]] = (date, artist, rg["title"], rg.get("primary-type", ""))

        releases = sorted(found.items(), key=lambda kv: kv[1][0], reverse=True)
        for rg_id, (date, artist, title, kind) in releases:
            upcoming = date > today.isoformat()
            label = f"{artist} - {title}"
            tag = f" ({kind}{', out ' + date if upcoming else ''})" if kind else ""
            blocks.append({
                "object": "block", "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": [
                    {"type": "text", "text": {"content": f"{date}  "}},
                    {"type": "text", "text": {"content": label[:1800], "link": {"url": f"https://musicbrainz.org/release-group/{rg_id}"}}},
                    {"type": "text", "text": {"content": tag}},
                ]},
            })
            if notify_from <= date <= today.isoformat():
                fresh.append(label)
        if not releases and not failed_batches:
            blocks.append(paragraph(f"Nothing new from the {len(id_to_name)} artists being watched lately."))
        if failed_batches:
            blocks.append(paragraph(
                f"(MusicBrainz was unavailable for {failed_batches} of {batches} checks, so some artists were not covered today.)"
            ))
        if skipped:
            blocks.append(paragraph(f"({skipped} lower-ranked artists skipped; couldn't be matched without a slow lookup.)"))
    except Exception as exc:
        blocks.append(paragraph(f"New music lookup unavailable ({exc})"))
    return blocks, fresh


# ------------------------------ WEB SEARCH (SerpApi) ------------------
# Skip shops, retailers and review-aggregator pages: we want readable articles.
SKIP_DOMAINS = (
    "amazon.", "goodreads.com", "ebay.", "abebooks.", "barnesandnoble.", "bookshop.org",
    "walmart.", "target.com", "etsy.", "pinterest.", "facebook.", "instagram.", "tiktok.",
    "thriftbooks.", "betterworldbooks.", "alibris.", "worldcat.org",
)


def serp_search(query):
    """One SerpApi Google search (counts as 1 of your 250 free searches/month)."""
    r = requests.get(
        "https://serpapi.com/search.json",
        params={"engine": "google", "q": query, "api_key": SERPAPI_KEY, "hl": "en", "gl": "us"},
        headers=HEADERS, timeout=40,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        if "hasn't returned any results" in data["error"].lower():
            return []
        raise RuntimeError(data["error"])
    return data.get("organic_results", [])


def pick_result(results, require_domain=None):
    """Choose one decent-looking result from the top few, skipping shops and social pages."""
    good = []
    for res in results:
        link = res.get("link", "")
        host = urlparse(link).netloc.lower()
        if not link or any(bad in host for bad in SKIP_DOMAINS):
            continue
        if require_domain and require_domain not in host:
            continue
        good.append(res)
    return random.choice(good[:5]) if good else None


def result_blocks(label, res):
    host = urlparse(res["link"]).netloc.removeprefix("www.")
    snippet = (res.get("snippet") or "").strip()
    blocks = [paragraph(label), linked_paragraph(res.get("title", res["link"]), res["link"])]
    blocks.append(paragraph(f"{host}" + (f" - {snippet[:300]}" if snippet else "")))
    return blocks


def article_blocks():
    """Preferred: JSTOR + wider-web picks via SerpApi. Falls back to the Crossref lookup."""
    book = CURRENT_BOOK
    if not SERPAPI_KEY or book["title"] == "Your Book Title":
        return _crossref_article_blocks()

    blocks = [heading("Reading: related articles")]
    blocks.append(paragraph(f"Because you're reading {book['title']} by {book['author']}:"))
    try:
        extra = book["extra_keywords"].strip()

        # 1) JSTOR, via a site-restricted Google search. If it comes up empty, retry on the author alone.
        jstor_query = f'site:jstor.org "{book["author"]}" ' + (extra or f'"{book["title"]}"')
        jstor = pick_result(serp_search(jstor_query), require_domain="jstor.org")
        if not jstor:
            jstor = pick_result(serp_search(f'site:jstor.org "{book["author"]}"'), require_domain="jstor.org")
        blocks += result_blocks("From JSTOR", jstor) if jstor else [paragraph("No JSTOR result found today.")]

        # 2) The wider web: essays, reviews, analysis
        web_query = f'"{book["title"]}" {book["author"]} (essay OR review OR analysis) {extra}'.strip()
        web = pick_result(serp_search(web_query))
        blocks += result_blocks("From around the web", web) if web else [paragraph("No web result found today.")]
        return blocks
    except Exception as exc:
        print(f"SerpApi lookup failed ({exc}); falling back to Crossref")
        return _crossref_article_blocks() + [paragraph(f"(Web search unavailable today: {exc})")]


# ------------------------------ PODCASTS ------------------------------
# Public feeds: edit PODCAST_FEEDS above.
# Private (Patreon etc.) feeds: add a repository secret PODCAST_PRIVATE_FEEDS, one feed per line:
#     Show name | https://the-private-feed-link
# NEVER put private links in this file or commit them; sharing them violates Patreon's terms.
_ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
PRIVATE_BLOCK_IDS = set()  # blocks that must stay off the public website


def _private_feeds():
    raw = os.environ.get("PODCAST_PRIVATE_FEEDS", "")
    feeds, bad = [], 0
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, url = line.partition("|")
        if sep and url.strip().startswith("http"):
            feeds.append({"name": name.strip(), "url": url.strip(), "private": True})
        elif line.startswith("http"):  # URL only: the show's name comes from the feed itself
            feeds.append({"name": "", "url": line, "private": True})
        else:
            bad += 1
    if not raw.strip():
        print("PODCAST_PRIVATE_FEEDS is empty or not passed to the script; skipping private podcast feeds.")
    elif bad or not feeds:
        print(f"PODCAST_PRIVATE_FEEDS: {bad} line(s) didn't look like 'Name | https://...'")
    return feeds


def _minutes(raw):
    """iTunes duration can be seconds, MM:SS or HH:MM:SS."""
    try:
        parts = [int(float(x)) for x in (raw or "").strip().split(":")]
    except ValueError:
        return None
    if not parts:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return round(seconds / 60) if seconds else None


def _resolve_feed(feed):
    """Turn an Apple Podcasts page link into the show's real RSS feed URL (free iTunes lookup API)."""
    url = feed["url"]
    if feed.get("private") or not re.search(r"(podcasts|itunes)\.apple\.com", url):
        return feed
    match = re.search(r"id(\d+)", url)
    if not match:
        raise RuntimeError("couldn't find a podcast id in the Apple link")
    r = requests.get(
        "https://itunes.apple.com/lookup",
        params={"id": match.group(1), "entity": "podcast"}, headers=HEADERS, timeout=20,
    )
    r.raise_for_status()
    results = r.json().get("results", [])
    if not results or not results[0].get("feedUrl"):
        raise RuntimeError("Apple lists no public RSS feed for this show (subscription or Apple-only?)")
    return {**feed, "url": results[0]["feedUrl"], "name": feed.get("name") or results[0].get("collectionName", "Podcast")}


def _fetch_feed(feed, cutoff):
    r = _get_feed(feed["url"])  # retries 403/429 with feed-reader style headers
    root = ET.fromstring(r.content)
    channel_title = (root.findtext("channel/title") or "").strip()
    show_name = feed.get("name") or channel_title or "Podcast"
    episodes = []
    stats = {"show": show_name, "total": 0, "unparsed": 0, "newest": None, "private": bool(feed.get("private"))}
    for item in root.iter("item"):
        stats["total"] += 1
        try:
            when = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            stats["unparsed"] += 1  # an item whose date we couldn't read is counted, not silently dropped
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=ZoneInfo("UTC"))
        if stats["newest"] is None or when > stats["newest"]:
            stats["newest"] = when
        if when < cutoff:
            continue
        link = (item.findtext("link") or "").strip()
        if not link and not feed.get("private"):  # never fall back to a tokenized audio URL
            link = (item.find("enclosure").get("url", "") if item.find("enclosure") is not None else "")
        episodes.append({
            "show": show_name,
            "title": (item.findtext("title") or "Untitled").strip(),
            "link": link if link.startswith("http") else "",
            "when": when,
            "minutes": _minutes(item.findtext(_ITUNES + "duration")),
            "private": bool(feed.get("private")),
        })
    return episodes, stats


def _episode_bullet(ep):
    text = f"{ep['show']}: "
    label = ep["title"][:300]
    tail = f"  ({ep['when'].astimezone(TZ):%a %b %d}" + (f", {ep['minutes']} min" if ep["minutes"] else "") + ")"
    title_part = {"type": "text", "text": {"content": label}}
    if ep["link"]:
        title_part["text"]["link"] = {"url": ep["link"]}
    block = {
        "object": "block", "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": [
            {"type": "text", "text": {"content": text}}, title_part, {"type": "text", "text": {"content": tail}},
        ]},
    }
    if ep["private"]:
        PRIVATE_BLOCK_IDS.add(id(block))
    return block


def podcast_blocks(now):
    feeds = [{**f, "private": False} for f in PODCAST_FEEDS] + _private_feeds()
    blocks = [heading("New podcast episodes")]
    if os.environ.get("PODCAST_PRIVATE_FEEDS", "").strip() and not any(f["private"] for f in feeds):
        blocks.append(paragraph("(PODCAST_PRIVATE_FEEDS is set, but no line matched 'Name | https://...')"))
    if not feeds:
        return blocks + [paragraph("Add feeds to PODCAST_FEEDS or the PODCAST_PRIVATE_FEEDS secret.")]
    cutoff = now.astimezone(ZoneInfo("UTC")) - timedelta(days=PODCAST_LOOKBACK_DAYS)
    episodes, notes, all_stats = [], [], []
    for feed in feeds:
        label = feed.get("name") or "A podcast"
        try:
            feed = _resolve_feed(feed)
            found, stat = _fetch_feed(feed, cutoff)
            episodes += found
            all_stats.append(stat)
            newest = f"{stat['newest'].astimezone(TZ):%Y-%m-%d %H:%M}" if stat["newest"] else "n/a"
            print(f"[podcasts] {stat['show']}: {stat['total']} items, newest {newest}, "
                  f"{len(found)} in window, {stat['unparsed']} with unreadable dates")
        except Exception as exc:
            # Don't echo str(exc) for HTTP errors: for private feeds it would contain the secret link.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"HTTP {status}" if status else (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)
            notes.append((f"{label}: feed unavailable ({reason})", feed["private"]))

    episodes.sort(key=lambda e: e["when"], reverse=True)
    newest_per_show, seen_shows = [], set()
    for e in episodes:  # sorted newest first, so the first one we see per show is its latest
        if e["show"] not in seen_shows:
            seen_shows.add(e["show"])
            newest_per_show.append(e)
    shown = newest_per_show[:PODCAST_MAX_SHOWN]
    public = [e for e in shown if not e["private"]]
    private = [e for e in shown if e["private"]]
    blocks += [_episode_bullet(e) for e in public]
    if private:
        label = paragraph("Members-only (Patreon / private feeds)")
        PRIVATE_BLOCK_IDS.add(id(label))
        blocks.append(label)
        blocks += [_episode_bullet(e) for e in private]
    if not episodes:
        blocks.append(paragraph(f"No new episodes in the last {PODCAST_LOOKBACK_DAYS} days."))
        # Show what each feed actually contained, so "nothing new" can be told apart from "broken".
        for want_private in (False, True):
            parts = []
            for st in (x for x in all_stats if x["private"] == want_private):
                if st["total"] == 0:
                    parts.append(f"{st['show']}: feed loaded but has no episodes")
                elif st["newest"] is None:
                    parts.append(f"{st['show']}: {st['total']} items but no readable dates")
                else:
                    parts.append(f"{st['show']}: latest {st['newest'].astimezone(TZ):%b %d}")
            if parts:
                line = paragraph("(Checked: " + "; ".join(parts) + ")")
                if want_private:
                    PRIVATE_BLOCK_IDS.add(id(line))
                blocks.append(line)
    for note, is_private in notes:
        b = paragraph(f"({note})")
        if is_private:
            PRIVATE_BLOCK_IDS.add(id(b))
        blocks.append(b)
    return blocks


def site_visible(blocks):
    """Blocks safe for the public website (private-feed items removed unless you opted in)."""
    hide = set()
    if not PODCASTS_PRIVATE_ON_WEBSITE:
        hide |= PRIVATE_BLOCK_IDS
    if not NEWSLETTERS_PRIVATE_ON_WEBSITE:
        hide |= NEWSLETTER_PRIVATE_IDS
    return [b for b in blocks if id(b) not in hide] if hide else blocks


# ------------------------------ NEWSLETTERS (Gmail) -------------------
# Reads every email that arrived in the last NEWSLETTER_LOOKBACK_DAYS days from the dedicated Gmail
# inbox (secrets GOOGLE_ACCOUNT = the address, GOOGLE_ACCOUNT_KEY = a Gmail App Password).
# The mailbox is opened read-only, so nothing is marked as read, moved or deleted.
NEWSLETTER_PRIVATE_IDS = set()

# Plain feed fetch (used by the podcast section). Some hosts reject unfamiliar scripts with 403,
# so retry once with a conventional feed-reader style identification before giving up.
_FEED_HEADERS = [
    {**HEADERS, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8"},
    {
        "User-Agent": "Mozilla/5.0 (compatible; daily-digest/0.1; personal RSS reader)",
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    },
]


def _get_feed(url):
    r = None
    for hdrs in _FEED_HEADERS:
        r = requests.get(url, headers=hdrs, timeout=30)
        if r.status_code not in (403, 429):
            break
        time.sleep(2)
    r.raise_for_status()
    if r.content[:500].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise RuntimeError("got a web page instead of a feed (probably a bot check)")
    return r


_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_INVISIBLE = re.compile("[\u200b-\u200f\u034f\u00ad\u2060\ufeff]")


def _decode_header_value(value):
    try:
        return str(make_header(decode_header(value or ""))).strip()
    except Exception:
        return (value or "").strip()


def _message_bodies(msg):
    """Return (plain_text, html) from an email message; either may be empty."""
    text, html_body = "", ""
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html") or part.get_filename():
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        decoded = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and not text:
            text = decoded
        elif ctype == "text/html" and not html_body:
            html_body = decoded
    return text, html_body


def _fetch_posts_gmail(cutoff):
    """Every email in the inbox newer than cutoff, as post dicts for _post_bullet."""
    since = cutoff - timedelta(days=1)  # IMAP SINCE is date-only and timezone-fuzzy; filter exactly below
    since_str = f"{since.day:02d}-{_IMAP_MONTHS[since.month - 1]}-{since.year}"
    posts = []
    with imaplib.IMAP4_SSL("imap.gmail.com") as mail:
        mail.login(GOOGLE_ACCOUNT, GOOGLE_ACCOUNT_KEY)
        mail.select("INBOX", readonly=True)
        _, data = mail.search(None, "SINCE", since_str)
        for num in data[0].split():
            _, msg_data = mail.fetch(num, "(BODY.PEEK[])")
            if not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = message_from_bytes(msg_data[0][1])
            try:
                when = parsedate_to_datetime(msg["Date"])
            except (TypeError, ValueError):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=ZoneInfo("UTC"))
            if when < cutoff:
                continue

            name, addr = parseaddr(_decode_header_value(msg["From"]))
            if any(skip in addr.lower() for skip in NEWSLETTER_SKIP_SENDERS):
                continue
            pub = name or addr or "Email"
            subject = _decode_header_value(msg["Subject"]) or "Untitled"

            text, html_body = _message_bodies(msg)
            if not text:
                text = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", html_body)
                text = html.unescape(re.sub(r"<[^>]+>", " ", text))
            text = _INVISIBLE.sub("", re.sub(r"https?://\S+", "", text))
            summary = re.sub(r"\s+", " ", text).strip()

            # Prefer the email's own "view in browser" link; otherwise open the message in Gmail.
            m = re.search(
                r'<a[^>]+href="(https?://[^"]+)"[^>]*>\s*(?:view|read|open)[^<]*(?:browser|online|web)[^<]*</a>',
                html_body, re.I)
            link = html.unescape(m.group(1)) if m else ""
            if not link and msg["Message-ID"]:
                msgid = quote(msg["Message-ID"].strip(), safe="")
                link = f"https://mail.google.com/mail/?authuser={quote(GOOGLE_ACCOUNT)}#search/rfc822msgid%3A{msgid}"

            posts.append({
                "pub": pub, "title": subject, "link": link, "when": when,
                "summary": summary[:160] + ("..." if len(summary) > 160 else ""),
            })
    return posts


def _post_bullet(post):
    title_part = {"type": "text", "text": {"content": post["title"][:300]}}
    if post["link"]:
        title_part["text"]["link"] = {"url": post["link"]}
    tail = f"  ({post['when'].astimezone(TZ):%a %b %d})" + (f" - {post['summary']}" if post["summary"] else "")
    return {
        "object": "block", "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": [
            {"type": "text", "text": {"content": f"{post['pub']}: "}}, title_part, {"type": "text", "text": {"content": tail}},
        ]},
    }


def newsletter_blocks(now):
    blocks = [heading("New newsletter posts")]
    if not (GOOGLE_ACCOUNT and GOOGLE_ACCOUNT_KEY):
        blocks.append(paragraph("Set the GOOGLE_ACCOUNT and GOOGLE_ACCOUNT_KEY secrets to read newsletters from Gmail."))
    else:
        cutoff = now.astimezone(ZoneInfo("UTC")) - timedelta(days=NEWSLETTER_LOOKBACK_DAYS)
        try:
            posts = _fetch_posts_gmail(cutoff)
        except Exception as exc:  # the password never appears in IMAP error text
            print(f"[newsletters] Gmail failed ({type(exc).__name__}: {str(exc)[:200]})")
            blocks.append(paragraph(
                f"(Couldn't read the Gmail inbox - {type(exc).__name__}. Check the GOOGLE_ACCOUNT / "
                "GOOGLE_ACCOUNT_KEY secrets and that IMAP is enabled in Gmail settings.)"))
        else:
            posts.sort(key=lambda x: x["when"], reverse=True)
            print(f"[newsletters] Gmail: {len(posts)} emails in the last {NEWSLETTER_LOOKBACK_DAYS} days")
            blocks += [_post_bullet(x) for x in posts[:NEWSLETTER_MAX_SHOWN]]
            if len(posts) > NEWSLETTER_MAX_SHOWN:
                blocks.append(paragraph(f"(+{len(posts) - NEWSLETTER_MAX_SHOWN} older emails not shown)"))
            if not posts:
                blocks.append(paragraph(f"No new emails in the last {NEWSLETTER_LOOKBACK_DAYS} days."))
    # Whole section is inbox content: hidden from the website JSON unless NEWSLETTERS_PRIVATE_ON_WEBSITE is True.
    NEWSLETTER_PRIVATE_IDS.update(id(b) for b in blocks)
    return blocks



# ------------------------------ ARE.NA LINKS --------------------------
def _arena_get(page, per=100):
    """One page of a channel's contents from the Are.na v3 API."""
    headers = {
        "User-Agent": f"daily-digest/0.1 (+{WIKI_CONTACT})",  # Are.na asks clients to identify themselves
        "Accept": "application/json",
    }
    if ARENA_TOKEN:
        headers["Authorization"] = f"Bearer {ARENA_TOKEN}"
    r = requests.get(
        f"https://api.are.na/v3/channels/{quote(str(ARENA_CHANNEL), safe='')}/contents",
        params={"page": page, "per": per}, headers=headers, timeout=20,
    )
    r.raise_for_status()
    return r.json()


def _arena_link(item):
    """(title, url) for a block that points at a web page, else None (images, text, channels...)."""
    if not isinstance(item, dict):
        return None
    src = item.get("source")
    url = (src.get("url") if isinstance(src, dict) else src) or item.get("url") or ""
    if not isinstance(url, str) or not url.startswith("http"):
        return None
    src_title = src.get("title") if isinstance(src, dict) else ""
    title = (item.get("title") or src_title or "").strip()
    return (title or urlparse(url).netloc.removeprefix("www.")), url


def arena_blocks():
    """ARENA_LINK_COUNT random links from the Are.na channel.

    Cheap on purpose: one request learns the channel size, then we draw random positions and only
    fetch the pages those positions fall on (usually 1-3 requests in total), never the whole channel.
    """
    blocks = [heading("From your Are.na")]
    try:
        first = _arena_get(1)
        first_items = first.get("data") or []
        meta = first.get("meta") or {}
        total = int(meta.get("total_count") or len(first_items))
        per = int(meta.get("per_page") or len(first_items) or 100)
        if not total or not per:
            return blocks + [paragraph("The Are.na channel looks empty.")]

        pages, fetches = {1: first_items}, 1
        picked, seen_urls = [], set()
        # Draw positions at random; skip blocks that aren't links (images, text) and duplicates.
        for idx in random.sample(range(total), min(total, ARENA_LINK_COUNT * 12)):
            page = idx // per + 1
            if page not in pages:
                if fetches >= ARENA_MAX_PAGE_FETCHES:
                    continue  # budget spent: only use positions on pages we already have
                time.sleep(0.3)
                pages[page] = _arena_get(page).get("data") or []
                fetches += 1
            offset = idx % per
            link = _arena_link(pages[page][offset]) if offset < len(pages[page]) else None
            if link and link[1] not in seen_urls:
                seen_urls.add(link[1])
                picked.append(link)
                if len(picked) == ARENA_LINK_COUNT:
                    break

        if not picked:
            return blocks + [paragraph("No links found in the Are.na channel today.")]
        for title, url in picked:
            blocks.append(link_bullet(title, url, f"  ({urlparse(url).netloc.removeprefix('www.')})"))
        print(f"[arena] {len(picked)} links from {total} blocks ({fetches} API calls)")
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        blocks.append(paragraph(f"Are.na links unavailable ({'HTTP ' + str(status) if status else type(exc).__name__})"))
    return blocks


# ------------------------------ WEBSITE JSON --------------------------
_KIND = {"heading_2": "heading", "paragraph": "paragraph", "bulleted_list_item": "bullet", "to_do": "todo"}


def blocks_to_json(blocks):
    """Flatten the Notion-style blocks into simple JSON the website can render."""
    out = []
    for b in blocks:
        t = b["type"]
        if t == "divider":
            out.append({"type": "divider"})
        elif t == "image":
            out.append({"type": "image", "url": b["image"]["external"]["url"]})
        elif t in _KIND:
            parts = []
            for rt in b[t]["rich_text"]:
                if rt.get("type") != "text":
                    continue
                part = {"text": rt["text"]["content"]}
                if rt["text"].get("link"):
                    part["url"] = rt["text"]["link"]["url"]
                parts.append(part)
            out.append({"type": _KIND[t], "parts": parts})
    return out


def write_site_json(path, blocks, now):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    payload = {"generated": now.isoformat(timespec="seconds"), "blocks": blocks_to_json(blocks)}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"Wrote {path}")


# ------------------------------ NOTION --------------------------------
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}


ARCHIVE_TITLE = "Digest Archive"


def list_children(block_id):
    out, cursor = [], None
    while True:
        params = {"page_size": 100}
        if cursor:
            params["start_cursor"] = cursor
        r = requests.get(
            f"https://api.notion.com/v1/blocks/{block_id}/children",
            headers=NOTION_HEADERS, params=params, timeout=20,
        )
        r.raise_for_status()
        data = r.json()
        out += data["results"]
        if not data.get("has_more"):
            return out
        cursor = data["next_cursor"]


def clear_page(page_id):
    """Delete the old digest blocks, but never child pages (that's your archive)."""
    for b in list_children(page_id):
        if b["type"] == "child_page":
            continue
        requests.delete(
            f"https://api.notion.com/v1/blocks/{b['id']}", headers=NOTION_HEADERS, timeout=20
        ).raise_for_status()


def write_page(page_id, blocks):
    for i in range(0, len(blocks), 100):  # Notion caps at 100 blocks per request
        r = requests.patch(
            f"https://api.notion.com/v1/blocks/{page_id}/children",
            headers=NOTION_HEADERS, json={"children": blocks[i:i + 100]}, timeout=30,
        )
        r.raise_for_status()


def create_subpage(parent_id, title, blocks=None):
    """Create a child page (first 100 blocks inline, the rest appended). Returns its id."""
    blocks = blocks or []
    r = requests.post(
        "https://api.notion.com/v1/pages",
        headers=NOTION_HEADERS, timeout=30,
        json={
            "parent": {"page_id": parent_id},
            "properties": {"title": {"title": _rich(title)}},
            "children": blocks[:100],
        },
    )
    r.raise_for_status()
    page_id = r.json()["id"]
    if len(blocks) > 100:
        write_page(page_id, blocks[100:])
    return page_id


def ensure_archive_page(page_id):
    """Find (or create) the 'Digest Archive' container page under the digest page."""
    for b in list_children(page_id):
        if b["type"] == "child_page" and b["child_page"]["title"] == ARCHIVE_TITLE:
            return b["id"]
    return create_subpage(page_id, ARCHIVE_TITLE)


def archive_digest(archive_id, blocks, date_label):
    """Save today's digest as a dated subpage; replace it if re-run the same day."""
    title = f"Digest - {date_label}"
    for b in list_children(archive_id):
        if b["type"] == "child_page" and b["child_page"]["title"] == title:
            requests.patch(
                f"https://api.notion.com/v1/pages/{b['id']}",
                headers=NOTION_HEADERS, json={"archived": True}, timeout=20,
            ).raise_for_status()
    create_subpage(archive_id, title, blocks)


def prune_archive(archive_id):
    """Move archived digests older than ARCHIVE_RETENTION_DAYS to Notion's trash."""
    cutoff = datetime.now(TZ) - timedelta(days=ARCHIVE_RETENTION_DAYS)
    removed = 0
    for b in list_children(archive_id):
        if b["type"] != "child_page":
            continue
        created = datetime.fromisoformat(b["created_time"].replace("Z", "+00:00"))
        if created < cutoff:
            requests.patch(
                f"https://api.notion.com/v1/pages/{b['id']}",
                headers=NOTION_HEADERS, json={"archived": True}, timeout=20,
            ).raise_for_status()
            removed += 1
    return removed


# ------------------------------ NOTIFICATIONS -------------------------
def notify(now, page_id, fresh=()):
    """Optional alerts. Each channel is skipped unless its env var is set."""
    tasks = todays_tasks(now)
    message = f"Your digest for {now:%a %b %d} is ready."
    if tasks:
        message += " Today: " + "; ".join(tasks)
    if fresh:
        message += " New music: " + "; ".join(list(fresh)[:5])
    page_url = "https://www.notion.so/" + page_id.replace("-", "")

    if NTFY_TOPIC:
        try:
            requests.post(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=message.encode("utf-8"),
                headers={"Title": "Daily digest updated", "Click": page_url},
                timeout=15,
            ).raise_for_status()
        except Exception as exc:
            print(f"ntfy notification failed: {exc}")

    if NOTION_USER_ID:
        try:
            requests.post(
                "https://api.notion.com/v1/comments",
                headers=NOTION_HEADERS, timeout=20,
                json={
                    "parent": {"page_id": page_id},
                    "rich_text": [
                        {"type": "mention", "mention": {"user": {"id": NOTION_USER_ID}}},
                        {"type": "text", "text": {"content": f" {message}"}},
                    ],
                },
            ).raise_for_status()
        except Exception as exc:
            print(f"Notion mention failed: {exc}")


def diagnose_access():
    """On a 404, print the pages this integration can actually see."""
    print("\nNotion returned 404 for NOTION_PAGE_ID.")
    print("Most likely the page isn't shared with your integration: open the page in Notion,")
    print("click the ... menu > Connections, and add your integration.\n")
    try:
        r = requests.post(
            "https://api.notion.com/v1/search",
            headers=NOTION_HEADERS, timeout=20,
            json={"filter": {"property": "object", "value": "page"}, "page_size": 20},
        )
        r.raise_for_status()
        pages = r.json()["results"]
        if not pages:
            print("The integration can't see ANY pages yet, so nothing has been shared with it.")
            return
        print("Pages this integration can access (id  |  title):")
        for pg in pages:
            title = "(untitled)"
            for prop in pg.get("properties", {}).values():
                if prop.get("type") == "title" and prop.get("title"):
                    title = prop["title"][0]["plain_text"]
            print(f"  {pg['id'].replace('-', '')}  |  {title}")
        print("\nUse the id of your digest page as NOTION_PAGE_ID.")
    except Exception as exc:
        print(f"(Could not list accessible pages: {exc})")


def main():
    if not DIGEST_JSON_PATH and not (NOTION_TOKEN and NOTION_PAGE_ID):
        raise SystemExit(
            "Nothing to write to. Set DIGEST_JSON_PATH (website) and/or NOTION_TOKEN + NOTION_PAGE_ID (Notion)."
        )

    now = datetime.now(TZ)
    header = [paragraph(f"Daily digest for {now:%A, %B %d, %Y}"), divider()]
    reminders = reminder_blocks(now)
    body = weather_blocks() + [divider()]
    body += sports_blocks() + [divider()]
    body += market_blocks() + [divider()]
    body += history_blocks(now) + [divider()]
    music_blocks, fresh_music = new_music_blocks(now)
    body += music_blocks + [divider()]
    body += podcast_blocks(now) + [divider()]
    body += newsletter_blocks(now) + [divider()]
    body += article_blocks() + [divider()]
    body += arena_blocks() + [divider()]
    body += dish_blocks()

    blocks = header + reminders + body  # identical content for Notion and the website

    if DIGEST_JSON_PATH:
        write_site_json(DIGEST_JSON_PATH, site_visible(blocks), now)

    if NOTION_TOKEN and NOTION_PAGE_ID:
        # Create the archive container first so it stays at the top of the page
        # (new content is appended below it).
        try:
            archive_id = ensure_archive_page(NOTION_PAGE_ID)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                diagnose_access()
                raise SystemExit(1)
            raise

        clear_page(NOTION_PAGE_ID)
        write_page(NOTION_PAGE_ID, blocks)
        archive_digest(archive_id, blocks, now.strftime("%Y-%m-%d"))
        try:
            removed = prune_archive(archive_id)
        except Exception as exc:  # pruning is housekeeping; don't fail the run
            removed = f"failed ({exc})"
        print(f"Digest updated and archived. Pruned: {removed}")
        notify(now, NOTION_PAGE_ID, fresh_music)


if __name__ == "__main__":
    main()
