"""
Food Sector Narrative Risk Index — Data Collector
===================================================
Runs every 15 minutes. Pulls from:
  - RSS feeds (food-safety outlets, FDA recalls, Google News searches in
    US / UK / Ireland / Australia, BBC + Guardian business)
  - openFDA enforcement API (recent recalls, Class I weighted)
  - GDELT (geographic spread + source diversity, last 24h)

Pipeline:
  1. Pull articles (last 72h only), keep the food-safety relevant ones.
  2. Group copies of the same story (syndicated across outlets) into one
     "story", so one recall covered by 30 TV stations counts once.
  3. Compute eight components (0-100), each scored against its own rolling
     7-day median (normal ≈ 20, 2× normal ≈ 60, 4× normal = 100), combine
     into two axes, then the index. Raw counts are stored in meta.raw so
     future runs can build the baseline.
  4. Store one tick in index_ticks. The `headlines` column holds a JSON
     payload: {"v": 2, "stories": [...], "components": {...}, "meta": {...}}.
     Delivery Pulse ticks share the table and leave `headlines` NULL.

Index formula:
  Intensity = 0.25·Volume + 0.25·Severity + 0.15·Negativity + 0.35·Regulatory
  Diffusion = 0.30·Sources + 0.25·Geography + 0.25·Sector breadth + 0.20·Persistence
  Final     = 0.45·Intensity + 0.55·Diffusion
"""

import sys
import re
import json
import math
import time
import calendar
from datetime import datetime, timedelta, timezone

import requests
import feedparser
from db.database import SessionLocal
from db.models import IndexTick

# Make print() reach Render's log immediately (stdout is buffered in containers)
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass


# ─────────────────────────────────────────────
# SETTINGS
# ─────────────────────────────────────────────

COLLECT_EVERY_SECS = 15 * 60
ARTICLE_WINDOW_H   = 72        # ignore articles older than this
FEED_TIMEOUT       = 12        # seconds per feed
MAX_PER_FEED       = 40        # articles per feed
MAX_STORIES        = 8         # stories shown on the page
UA = {"User-Agent": "Mozilla/5.0 (compatible; QuantaraBot/1.0; +https://quantara-tech.me)"}


# ─────────────────────────────────────────────
# FEEDS — (url, region reported from)
# ─────────────────────────────────────────────

def _gn(q, region):
    """Google News search feed for a query in a given edition."""
    ed = {"US": ("en-US", "US", "US:en"), "UK": ("en-GB", "GB", "GB:en"),
          "IE": ("en-IE", "IE", "IE:en"), "AU": ("en-AU", "AU", "AU:en"),
          "DE": ("de", "DE", "DE:de"), "AT": ("de-AT", "AT", "AT:de")}[region]
    return (f"https://news.google.com/rss/search?q={q}+when:3d"
            f"&hl={ed[0]}&gl={ed[1]}&ceid={ed[2]}")

RSS_FEEDS = [
    # US only (6 Dec 2026): Quantara covers the US market; the UK, Irish, Australian, EU and German-language feeds are gone
    # Food-safety specialists
    ("https://www.foodsafetynews.com/feed/", "US"),
    ("https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/recalls/rss.xml", "US"),
    # Google News searches (US edition) — several angles
    (_gn("food+recall+contamination", "US"), "US"),
    (_gn("salmonella+OR+listeria+OR+%22e.+coli%22+outbreak", "US"), "US"),
    (_gn("food+allergy+alert+recall", "US"), "US"),
    (_gn("FDA+OR+USDA+food+safety+warning", "US"), "US"),
]
US_ONLY_SINCE = 1796572800      # 6 Dec 2026 16:00 UTC: the safety index's normal level is measured from US-only readings


# ─────────────────────────────────────────────
# VOCABULARY
# ─────────────────────────────────────────────

# A hazard term makes an article relevant on its own
HAZARD_TERMS = [
    "salmonella", "listeria", "e. coli", "e.coli", "ecoli", "botulism", "botulinum",
    "norovirus", "hepatitis a", "cyclospora", "campylobacter", "cronobacter",
    "shigella", "vibrio", "foodborne", "food poisoning", "food-borne",
    "contamination", "contaminated", "undeclared", "allergen", "allergy alert",
    "food fraud", "adulterat", "aflatoxin", "melamine", "foreign matter",
    "metal fragments", "plastic pieces", "glass fragments", "lead levels",
    # German
    "salmonellen", "listerien", "ehec", "noroviren", "kolibakterien", "keime",
    "lebensmittelvergiftung", "verunreinigt", "verunreinigung", "schimmel", "schimmelpilz",
    "glassplitter", "metallteile", "metallsplitter", "kunststoffteile", "plastikteile",
    "fremdkörper", "allergene", "nicht deklariert", "aflatoxine", "ethylenoxid", "mineralöl",
]

# A recall/outbreak term needs a food term to count (so car recalls don't)
EVENT_TERMS = ["recall", "outbreak", "withdrawn", "withdrawal", "safety alert",
               "public health alert", "do not eat", "sickened",
               # German
               "rückruf", "rückrufaktion", "ruft zurück", "rufen zurück", "zurückgerufen",
               "lebensmittelwarnung", "produktwarnung", "warnung", "ausbruch", "erkrankt"]

# Severity amplifiers
SEVERITY_TERMS = {
    "death": 3, "deaths": 3, "died": 3, "dies": 3, "fatal": 3, "killed": 3,
    "hospitali": 2, "intensive care": 2, "kidney failure": 2, "miscarriage": 2,
    "children": 1, "infant": 1, "baby": 1, "class i": 2, "nationwide": 1,
    "multistate": 1, "multi-state": 1, "criminal": 2, "investigation": 1,
    "cover-up": 2, "negligence": 1, "class action": 1, "lawsuit": 1,
    "public health emergency": 3, "outbreak": 1,
    # German
    "tote": 3, "todesfall": 3, "todesfälle": 3, "gestorben": 3, "verstorben": 3,
    "krankenhaus": 2, "klinik": 2, "intensivstation": 2, "nierenversagen": 2,
    "kinder": 1, "kleinkinder": 1, "säugling": 1, "säuglinge": 1, "baby": 1,
    "bundesweit": 1, "europaweit": 1, "staatsanwaltschaft": 2, "ermittlungen": 1,
    "ausbruch": 1, "klage": 1,
}

# Industry-wide language (diffusion signal)
SPREAD_TERMS = ["sector-wide", "industry-wide", "multiple brands", "several brands",
                "widespread", "across the industry", "nationwide", "europe-wide",
                "international recall", "global recall", "multiple countries",
                "other companies", "competitors", "precautionary recall",
                "supply chain", "multistate", "multi-state", "expanded recall",
                "recall expanded", "expands recall",
                "bundesweit", "europaweit", "mehrere hersteller", "mehrere marken",
                "mehrere länder", "rückruf ausgeweitet", "weitet rückruf aus", "lieferkette"]

# Food categories — for sector breadth and relevance
CATEGORIES = {
    "produce":      ["lettuce", "spinach", "greens", "salad", "cucumber", "tomato", "onion",
                     "sprouts", "jalape", "pepper", "cantaloupe", "melon", "fruit",
                     "vegetable", "berries", "strawberr", "produce", "herbs", "cilantro",
                     "salat", "spinat", "gurke", "tomate", "zwiebel", "sprossen", "gemüse",
                     "obst", "beeren", "erdbeer", "himbeer", "kräuter", "melone", "paprika"],
    "meat":         ["beef", "pork", "chicken", "poultry", "turkey", "meat", "sausage",
                     "ham", "deli", "bacon", "jerky", "hot dog",
                     "fleisch", "wurst", "schinken", "hähnchen", "geflügel", "salami",
                     "hackfleisch", "rindfleisch", "schweinefleisch", "leberwurst", "aufschnitt"],
    "seafood":      ["fish", "seafood", "salmon", "tuna", "oyster", "shrimp", "shellfish",
                     "clam", "mussel", "crab",
                     "fisch", "lachs", "thunfisch", "garnelen", "muscheln", "räucherlachs"],
    "dairy":        ["cheese", "milk", "dairy", "yogurt", "yoghurt", "ice cream",
                     "butter", "cream",
                     "käse", "milch", "joghurt", "sahne", "quark", "frischkäse", "mozzarella"],
    "eggs":         ["egg", "eier"],
    "infant":       ["infant formula", "baby food", "formula",
                     "babynahrung", "säuglingsnahrung", "babybrei"],
    "pet food":     ["pet food", "dog food", "cat food", "pet treat", "dog treat",
                     "kibble", "raw pet",
                     "tierfutter", "hundefutter", "katzenfutter"],
    "bakery/grain": ["bread", "flour", "cereal", "bakery", "pasta", "rice", "granola",
                     "cookie", "cake", "cracker",
                     "brot", "mehl", "nudeln", "backwaren", "kekse", "müsli", "brötchen"],
    "snacks":       ["chocolate", "candy", "snack", "chips", "nuts", "peanut", "almond",
                     "pistachio", "confection", "cookies",
                     "schokolade", "nüsse", "erdnüsse", "süßigkeiten", "pistazien"],
    "beverages":    ["juice", "drink", "beverage", "water", "tea", "coffee", "smoothie",
                     "saft", "getränk", "mineralwasser", "kaffee", "tee"],
    "spices":       ["spice", "cinnamon", "seasoning", "sauce", "dressing", "condiment",
                     "gewürz", "soße", "gewürzmischung"],
    "prepared":     ["ready-to-eat", "ready meal", "frozen", "sandwich", "meal kit",
                     "soup", "dip", "hummus", "salsa",
                     "fertiggericht", "tiefkühl", "suppe", "pizza"],
    "supplements":  ["supplement", "protein powder", "vitamin",
                     "nahrungsergänzungsmittel"],
}
FOOD_TERMS = ["food", "foods", "meal", "eat", "restaurant", "grocery", "supermarket",
              "fda", "usda", "fsis", "food standards agency", "fsai", "efsa", "rasff",
              "lebensmittel", "supermarkt", "discounter", "bvl", "verbraucherschutz",
              "aldi", "lidl", "rewe", "edeka", "kaufland", "penny", "netto"] + \
             [kw for kws in CATEGORIES.values() for kw in kws]

NEG_WORDS = {
    "death", "deaths", "fatal", "fatality", "fatalities", "killed", "kill", "died",
    "serious", "severe", "dangerous", "emergency", "crisis", "outbreak", "outbreaks",
    "contaminated", "contamination", "poisoning", "sickened", "sick", "hospitalized",
    "hospitalised", "illness", "illnesses", "ill", "harm", "harmful", "recall",
    "recalled", "recalls", "warning", "alert", "ban", "banned", "unsafe", "risk",
    "threat", "toxic", "deadly", "widespread", "massive", "critical", "urgent",
    "fears", "scare", "lawsuit", "failure", "failed",
    # German
    "tod", "tote", "gestorben", "erkrankt", "erkrankungen", "krankenhaus", "gefahr",
    "gefährlich", "gesundheitsgefahr", "warnung", "warnt", "rückruf", "verunreinigt",
    "giftig", "dringend", "achtung", "ausbruch", "infektion", "infektionen",
}

# Words that carry no "which story is this" information — ignored for grouping
GENERIC = set("""
a an the and or of for to in on at by with from over due because after amid as is are
was were be been being its it this that these those their his her new more than about
into up out says said say report reports reported issues issued issue announces
announced warns warned urges urged amid possible potential concerns concern risk risks
food foods product products recall recalls recalled recalling voluntary voluntarily
nationwide salmonella listeria monocytogenes coli e outbreak outbreaks contamination
contaminated fda usda fsis cdc health public alert alerts safety news update latest
illness illnesses sick sickened linked tied pounds lbs nearly over under some sold
stores store us uk across states state company companies brand brands
dead death deaths died dies two three four five dozen dozens people hospitalized
hospitalised hospitalizes hospitalization investigation investigating underway sickens
sicken cases case confirmed officials authorities warning warnings
may might could prompt prompts prompted roundup week weekly today
der die das den dem des und oder von vom für zu zum zur im in am an auf mit aus bei
nach über wegen ist sind wird werden wurde wurden ein eine einen einem einer eines nicht
auch noch neue neuer neues jetzt sofort aktuell dringend achtung wichtig mehrere
rückruf rückrufe rückrufaktion ruft rufen zurück zurückgerufen warnung warnt produktwarnung
lebensmittelwarnung lebensmittel produkt produkte hersteller firma marke marken
salmonellen listerien keime gefahr gesundheitsgefahr verbraucher kunden betroffen
betroffene betroffenen deutschland österreich bundesweit verkauft sollten essen verzehr
verzehren supermarkt supermärkten discounter aldi lidl rewe edeka kaufland penny netto
""".split())

SYNONYMS = {"cat": "pet", "cats": "pet", "dog": "pet", "dogs": "pet", "pets": "pet",
            "kibble": "pet", "eggs": "egg", "cucumbers": "cucumber",
            "tomatoes": "tomato", "onions": "onion", "cheeses": "cheese",
            "eier": "egg", "käse": "cheese", "gurke": "cucumber", "gurken": "cucumber",
            "hähnchen": "chicken", "lachs": "salmon", "hundefutter": "pet",
            "katzenfutter": "pet", "tierfutter": "pet"}


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

# Terms matched as word prefixes (everything else must be a whole word, plural ok)
_PREFIX_TERMS = {"jalape", "strawberr", "confection", "hospitali", "adulterat", "botul",
                 "erdbeer", "himbeer", "tiefkühl"}
_RX_CACHE = {}


def _rx(terms):
    # keyed by the words themselves (an id() key breaks for lists built on the fly:
    # a new list can reuse an old list's address and get the wrong pattern)
    key = tuple(terms)
    if key not in _RX_CACHE:
        parts = []
        for t in sorted(set(terms), key=len, reverse=True):
            esc = re.escape(t)
            parts.append(r"\b" + esc + ("" if t in _PREFIX_TERMS else r"(?:s|es)?\b"))
        _RX_CACHE[key] = re.compile("|".join(parts))
    return _RX_CACHE[key]


def _has_any(text, terms):
    return _rx(terms).search(text) is not None


def _clean_title(title, source):
    """Google News titles end in ' - Outlet'; strip it."""
    title = re.sub(r"\s+", " ", title or "").strip()
    if source and title.endswith(" - " + source):
        title = title[: -len(" - " + source)].strip()
    return title


def _story_tokens(title, generic=None):
    words = re.findall(r"[a-z0-9äöüß]+", title.lower())
    out = set()
    gen = GENERIC if generic is None else generic
    for w in words:
        w = SYNONYMS.get(w, w)
        if w in gen or len(w) < 3 or w.isdigit():
            continue
        if len(w) > 4 and w.endswith("s"):
            w = w[:-1]
        out.add(w)
    return out


def _hazards(text):
    keys = {"salmonella": "salmonella", "listeria": "listeria", "e. coli": "ecoli",
            "e.coli": "ecoli", "ecoli": "ecoli", "botul": "botulism",
            "norovirus": "norovirus", "hepatitis a": "hepa", "cyclospora": "cyclospora",
            "undeclared": "allergen", "allergen": "allergen", "allergy": "allergen",
            "campylobacter": "campylobacter", "cronobacter": "cronobacter",
            "salmonell": "salmonella", "listeri": "listeria", "ehec": "ecoli",
            "kolibakterien": "ecoli", "noroviren": "norovirus", "nicht deklariert": "allergen",
            # foreign bodies (glass, metal, plastic) — a hazard of their own
            "glass fragment": "foreign", "glass pieces": "foreign", "metal fragment": "foreign",
            "metal pieces": "foreign", "plastic pieces": "foreign", "foreign matter": "foreign",
            "foreign object": "foreign", "glassplitter": "foreign", "metallteil": "foreign",
            "metallsplitter": "foreign", "kunststoffteil": "foreign", "plastikteil": "foreign",
            "fremdkörper": "foreign"}
    return {v for k, v in keys.items() if k in text}


def _same_story(a, b):
    """Two articles are the same story if hazards agree and their distinctive
    words overlap strongly (or one's distinctive words are contained in the other's)."""
    if a["hazards"] and b["hazards"] and not (a["hazards"] & b["hazards"]):
        return False
    ta, tb = a["tokens"], b["tokens"]
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    if inter == 0:
        return False
    jacc = inter / len(ta | tb)
    contained = inter == min(len(ta), len(tb))
    return (jacc >= 0.34
            or (inter >= 2 and jacc >= 0.2)
            or (contained and min(len(ta), len(tb)) <= 3 and max(len(ta), len(tb)) <= 6))


def _negativity(text):
    words = re.findall(r"[a-zäöüß]+", text)
    hits = sum(1 for w in words if w in NEG_WORDS)
    return min(1.0, hits * 0.12)


_SEV_RX = {k: re.compile(r"\b" + re.escape(k) + ("" if k in _PREFIX_TERMS else r"\b"))
           for k in SEVERITY_TERMS}


def _severity(text):
    pts = sum(w for k, w in SEVERITY_TERMS.items() if _SEV_RX[k].search(text))
    return min(1.0, pts / 6.0)


def _categories(text):
    return {cat for cat, kws in CATEGORIES.items() if _has_any(text, kws)}


# Where an outlet is based, from its web address. The Google News edition that
# found an article says nothing about the outlet (a Florida station shows up in
# the UK edition), so the edition is only a fallback.
_TLD_REGION = [(".co.uk", "UK"), (".org.uk", "UK"), (".gov.uk", "UK"), (".uk", "UK"),
               (".com.au", "AU"), (".net.au", "AU"), (".gov.au", "AU"), (".au", "AU"),
               (".ie", "EU"), (".de", "EU"), (".at", "EU"), (".ch", "EU"), (".fr", "EU"),
               (".nl", "EU"), (".be", "EU"), (".es", "EU"), (".it", "EU"), (".eu", "EU"),
               (".dk", "EU"), (".se", "EU"), (".pl", "EU"), (".pt", "EU"), (".fi", "EU"),
               (".lu", "EU"), (".cz", "EU"), (".gr", "EU"), (".us", "US"), (".gov", "US")]
_KNOWN_OUTLETS = {"bbc.com": "UK", "theguardian.com": "UK", "ft.com": "UK", "economist.com": "UK",
                  "just-food.com": "UK", "thegrocer.co.uk": "UK", "irishtimes.com": "EU",
                  "irishexaminer.com": "EU", "euronews.com": "EU", "politico.eu": "EU",
                  "foodnavigator.com": "EU", "dw.com": "EU", "thelocal.com": "EU"}


def _outlet_region(href, fallback):
    host = re.sub(r"^https?://", "", (href or "").lower()).split("/")[0].split(":")[0]
    if not host or "news.google" in host:
        return fallback
    host = host[4:] if host.startswith("www.") else host
    for dom, reg in _KNOWN_OUTLETS.items():
        if host == dom or host.endswith("." + dom):
            return reg
    for tld, reg in _TLD_REGION:
        if host.endswith(tld):
            return reg
    if host.endswith((".com", ".org", ".net", ".news", ".tv", ".info", ".co")):
        # generic address: German-language results are European, others mostly US
        return "EU" if fallback == "EU" and _GERMAN_FEED.get("on") else "US"
    if host.endswith(".ca"):
        return "US"        # North America — counted with US (four regions: US/UK/EU/AU)
    return fallback


_GERMAN_FEED = {"on": False}

# Copy-paste sites far from our four regions (an Indonesian or Arabic site re-posting a US article) are
# not separate outlets: they say nothing about how far a story spreads where it matters (28 Nov 2026).
_COUNTED_CC = {"uk", "au", "ie", "de", "at", "ch", "fr", "nl", "be", "es", "it", "eu", "dk", "se", "pl", "pt", "fi",
               "lu", "cz", "gr", "us", "ca", "nz"}
_FAR_NAMES = re.compile(r"\b(singapore|india|indonesia|philippines|malaysia|pakistan|nigeria|kenya|ghana|bangladesh|"
                        r"sri lanka|vietnam|thailand|uae|dubai|saudi|egypt|qatar)\b", re.I)


def outlet_name(src):
    """One name per outlet: "Mashed - Fast Food, Celebrity Chefs, Grocery, Reviews" and "Mashed" are the same
    outlet (Google News sometimes adds the site's tagline), so they count once (28 Nov 2026)."""
    s = (src or "").strip()
    for sep in (" - ", " | ", " – ", " — "):
        if sep in s:
            head = s.split(sep)[0].strip()
            if len(head) >= 3:
                s = head
    return s


def far_outlet(source, href):
    """True for an outlet outside the US/UK/EU/AU regions (or written in another script)."""
    if any(ord(ch) > 0x24F and ch.isalpha() for ch in (source or "")):
        return True
    if _FAR_NAMES.search(source or ""):
        return True
    host = re.sub(r"^https?://", "", (href or "").lower()).split("/")[0].split(":")[0]
    if host and "news.google" not in host:
        last = host.rsplit(".", 1)[-1]
        if len(last) == 2 and last not in _COUNTED_CC:
            return True
    return False


def _entry_ts(entry):
    for k in ("published_parsed", "updated_parsed"):
        t = entry.get(k)
        if t:
            try:
                return float(calendar.timegm(t))
            except Exception:
                pass
    return None


# ─────────────────────────────────────────────
# RSS PULL
# ─────────────────────────────────────────────

# Medicines, devices and cosmetics come through the FDA's recall feed too: not food (28 Nov 2026)
NON_FOOD_RX = re.compile(
    r"\b(ibuprofen|acetaminophen|aspirin|naproxen|tablets?|capsules?|pills?|\d+ ?mg\b|medications?|medicines?|drugs?|"
    r"prescriptions?|pharma\w*|ointment|eye ?drops|inhalers?|syringes?|catheters?|medical devices?|detectors?|"
    r"cosmetics?|toothpaste|sunscreen|shampoo|lotion|vapes?|e-cig\w*|ivermectin|insulin)\b", re.I)
PATHOGEN_RX = re.compile(r"\b(salmonella|listeria|e\.? ?coli|botulism|norovirus|hepatitis a|cyclospora|campylobacter|"
                         r"cronobacter|shigella|vibrio|food poisoning|foodborne)\b", re.I)


def _food_relevant(text, title):
    if NON_FOOD_RX.search(title or "") and not PATHOGEN_RX.search(title or "") and not _has_any((title or "").lower(), FOOD_TERMS):
        return False
    return _has_any(text, HAZARD_TERMS) or (_has_any(text, EVENT_TERMS) and _has_any(text, FOOD_TERMS))


FOOD_PROFILE = {
    "name": "food",
    "feeds": RSS_FEEDS,
    "relevant": _food_relevant,
    "tokens": _story_tokens,
    "kinds": _hazards,
    "categories": _categories,
    "severity": _severity,
}


_FEED_LAST = {}          # feed url → (ts, content) of the last good fetch
FEED_REUSE_H = 3


def _english_title(title):
    try:
        from engine.everyday import english_only
        return english_only(title)
    except Exception:
        return True


def pull_rss_articles(profile=None):
    """Returns (relevant_articles, stats). `profile`: an arena's feeds and word lists
    (engine/arenas.py); default = food, which feeds the FSNI."""
    pr = profile or FOOD_PROFILE
    feeds = pr["feeds"]
    meaning = False
    if pr.get("meaning"):                        # 6 Dec 2026: the news classifier decides (engine/news_feed), once trained
        try:
            from engine.news_feed import ready
            meaning = ready()
        except Exception:
            meaning = False
    now = time.time()
    cutoff = now - ARTICLE_WINDOW_H * 3600
    articles, seen_titles = [], set()
    total, ok_feeds = 0, 0

    for feed_url, region in feeds:
        short = feed_url.split("?")[0][:70]
        try:
            try:
                resp = requests.get(feed_url, timeout=FEED_TIMEOUT, headers=UA)
                code, content = resp.status_code, resp.content
            except Exception as e:
                code, content = f"error {type(e).__name__}", None
            if code == 200:
                _FEED_LAST[feed_url] = (now, content)
            else:
                last = _FEED_LAST.get(feed_url)
                if last and now - last[0] < FEED_REUSE_H * 3600:
                    print(f"⚠️ Feed {short} → HTTP {code} — reusing last good copy")
                    content = last[1]            # articles keep their own dates, so the window still applies
                else:
                    print(f"⚠️ Feed {short} → HTTP {code}")
                    continue
            feed = feedparser.parse(content)
            entries = feed.entries[:MAX_PER_FEED]
            if not entries:
                print(f"⚠️ Feed {short} → 0 entries")
                continue
            ok_feeds += 1
            feed_name = (feed.feed.get("title") or "").strip()

            _GERMAN_FEED["on"] = "ceid=DE" in feed_url or "ceid=AT" in feed_url
            for e in entries:
                src, src_href = "", ""
                if e.get("source") and hasattr(e.source, "get"):
                    src = (e.source.get("title") or "").strip()
                    src_href = e.source.get("href") or e.source.get("url") or ""
                src = outlet_name(src) or feed_name or "Unknown"
                if "reddit.com/r/" in feed_url:              # "Reddit r/fastfood" instead of "top scoring links"
                    sub = ((e.get("tags") or [{}])[0].get("term") or "") if e.get("tags") else ""
                    if not sub:
                        m_ = re.search(r"reddit\.com/r/([^/]+)/", e.get("link", "") or "")
                        sub = m_.group(1) if m_ else feed_url.split("reddit.com/r/")[1].split("/")[0].split("+")[0]
                    src = "Reddit r/" + sub
                title = _clean_title(e.get("title", ""), src)
                if not title:
                    continue
                total += 1
                ts = _entry_ts(e)
                if ts and ts < cutoff:
                    continue
                key = (title.lower(), src.lower())
                if key in seen_titles:          # same article from two feeds
                    continue
                seen_titles.add(key)

                summary = re.sub(r"<[^>]+>", " ", e.get("summary", "") or "")
                text = (title + " " + summary).lower()
                if not (meaning and _english_title(title)) and not pr["relevant"](text, title):
                    continue                    # 6 Dec 2026: with meaning on, English headlines are judged by meaning below
                if far_outlet(src, src_href):
                    continue

                articles.append({
                    "title":      title,
                    "source":     src,
                    "url":        e.get("link", ""),
                    "ts":         ts or now,
                    "region":     _outlet_region(src_href, region),
                    "tokens":     pr["tokens"](title),
                    "hazards":    pr["kinds"](text),
                    "categories": pr["categories"](text),
                    "severity":   pr["severity"](text),
                    "negativity": _negativity(text),
                    "spread":     _has_any(text, SPREAD_TERMS),
                    "raw_title":  title,
                })
        except requests.exceptions.Timeout:
            print(f"⚠️ Feed timeout: {short}")
        except Exception as ex:
            print(f"⚠️ Feed error {short}: {ex}")

    if meaning:
        from engine.news_feed import meaning_gate
        articles = meaning_gate(articles)
    print(f"📰 [{pr['name']}] {ok_feeds}/{len(feeds)} feeds OK | {len(articles)} relevant / {total} total articles"
          + (" (by meaning)" if meaning else ""))
    return articles, {"feeds_ok": ok_feeds, "feeds_total": len(feeds),
                      "articles_total": total, "articles_relevant": len(articles)}


# ─────────────────────────────────────────────
# STORY GROUPING
# ─────────────────────────────────────────────

MERGE_MAX_HAZARDS = 2     # roundups ("Botulism, Salmonella, E. coli, Listeria…") are never merged


def _toks(st):
    return set().union(*(x["tokens"] for x in st["members"]))


def _haz(st):
    return set().union(*(x["hazards"] for x in st["members"]))


def same_event(tok_a, haz_a, tok_b, haz_b, rare=None):
    """Two stories are one event if they name the same hazard and share at least two
    distinctive words (e.g. 'whole' + 'amazon' for one ashwagandha recall headlined two
    ways). `rare`: words seen in few stories this run — when given, only those count."""
    common_h = haz_a & haz_b
    if not common_h or len(haz_a) > MERGE_MAX_HAZARDS or len(haz_b) > MERGE_MAX_HAZARDS:
        return False
    shared = tok_a & tok_b
    if rare is not None:
        shared &= rare
    return len(shared) >= 2


def _merge_same_event(stories):
    """Second pass: article-by-article grouping misses the same event told with
    different words. Merge stories that share a hazard and two rare words."""
    from collections import Counter
    changed = True
    while changed:
        changed = False
        sets = [(_toks(s), _haz(s)) for s in stories]
        df = Counter(t for ts, _ in sets for t in ts)
        rare = {t for t, n in df.items() if n <= 2}
        for i in range(len(stories)):
            for j in range(i + 1, len(stories)):
                if same_event(sets[i][0], sets[i][1], sets[j][0], sets[j][1], rare):
                    stories[i]["members"] += stories[j]["members"]
                    del stories[j]
                    changed = True
                    break
            if changed:
                break
    return stories


# Sources that publish about stories for their own business (injury-law firms, their blogs)
# count for a quarter of an outlet and never supply the headline shown.
LOW_WEIGHT_RX = re.compile(r"marler|food poison journal|\blaw\b|law firm|law group|lawyers?\b|attorneys?\b|"
                           r"\bllp\b|\bpllc\b|injury|solomon's words", re.I)
LOW_WEIGHT = 0.25


REDDIT_WEIGHT = 0.5          # a subreddit counts as half a news outlet


def outlet_weight(source):
    if LOW_WEIGHT_RX.search(source or ""):
        return LOW_WEIGHT
    if "reddit" in (source or "").lower():
        return REDDIT_WEIGHT
    return 1.0


def _company(brand):
    """One key per company: however the brand is written, and a product brand with its owner (same listed share:
    Uncrustables and Smucker's → SJM)."""
    k = (brand or "").lower().replace("’", "'").replace("‘", "'").strip()
    if not k:
        return ""
    try:
        from engine.reality import brand_key, BRANDS
        rk = brand_key(k)
        if rk:
            return "$" + BRANDS[rk][1] if BRANDS[rk][1] else rk
    except Exception:
        pass
    return k


def _brand_clash(a, b):
    """Both name a brand and they are different companies → never the same story. (Two brands of one company can be one
    story; the matching rule decides.)"""
    ca, cb = _company(a.get("brand")), _company(b.get("brand"))
    return bool(ca and cb and ca != cb)


JOIN_SAMPLE = 30          # an article is compared with the story's latest members, at most this many
JOIN_MIN    = 2           # …and joins when it matches at least two of them (one, while the story has one article)
JOIN_SHARE  = 0.5         # …or at least half of them


def _fit(a, members, same):
    """(joins?, how well) — an article joins a story when it matches at least JOIN_MIN of its latest members or half of
    them; one match is not enough (that is how a chain starts). 0 when a brand clashes."""
    if any(_brand_clash(a, m) for m in members):
        return False, 0.0
    sample = members[-JOIN_SAMPLE:]
    hits = sum(1 for m in sample if same(a, m))
    share = hits / len(sample)
    return (hits >= min(JOIN_MIN, len(sample)) or share >= JOIN_SHARE) and hits > 0, share + hits / 1000


def _typical(m, same):
    """The article that matches the most of the others — the story's own headline, never an outlier (12 Dec 2026: the
    lead could be an article that joined through one other, and the senator's outbreak letter led a cereal recall)."""
    if len(m) <= 2:
        return {id(x): 0 for x in m}
    sample = m[-30:]
    return {id(x): sum(1 for y in sample if y is not x and same(x, y)) for x in m}


def _keys(a):
    return {"w:" + t for t in (a.get("tokens") or ())} | {"n:" + str(n).lower() for n in (a.get("names") or ())} | \
           ({"b:" + str(a["brand"]).lower()} if a.get("brand") else set())


def _meaning_line():
    """The same-event line for headlines with a meaning vector (engine/news_feed), or None — then every story is compared."""
    try:
        from engine import news_feed as nf
        if nf._line["v"] is None or time.time() - nf._line["ts"] > 600:
            nf.same_story({"vec": [1.0]}, {"vec": [1.0]})          # refreshes the line
        return float(nf._line["v"]) if nf._line["v"] is not None else None
    except Exception:
        return None


def group_stories(articles, same=None):
    """Clustering: each article joins the story it fits best, and only when it matches at least two of that story's latest
    members (or half of them). 12 Dec 2026: before, matching ANY one member was enough, so stories grew in chains — "Post's recall
    shows how a food recall works" pulled in "How the UFC actually works", which pulled in "How does debt relief work?".
    `same`: an arena's own matching rule (default: food rule)."""
    same = same or _same_story
    stories = []
    # 12 Dec 2026: an article is compared only with stories it COULD match — one that shares a word or a brand with it,
    # or holds a headline close to it in meaning (one vector product). Comparing with every story's 30 latest members
    # grew with the day's articles until one pass took longer than the 15-minute cycle and the collector stalled.
    # Both matching rules need a shared word/brand or a meaning match, so the result is the same, only faster.
    line = _meaning_line()
    by_word = {}                                           # word / brand → stories holding it
    vecs, vec_story = [], []                               # every placed article with a meaning vector
    for a in sorted(articles, key=lambda x: x["ts"]):      # oldest first
        if line is None:
            cand = range(len(stories))
        else:
            keys = _keys(a)
            cand = set()
            for k in keys:
                cand |= by_word.get(k, set())
            if a.get("vec") is not None and vecs:
                import numpy as np
                sims = np.asarray(vecs) @ np.asarray(a["vec"])
                cand |= {vec_story[i] for i in np.nonzero(sims >= line - 0.02)[0]}
        best, bf = None, 0.0
        for i in sorted(cand):
            ok, f = _fit(a, stories[i]["members"], same)
            if ok and f > bf:
                best, bf = i, f
        if best is None:
            stories.append({"members": []})
            best = len(stories) - 1
        stories[best]["members"].append(a)
        if line is not None:
            for k in _keys(a):
                by_word.setdefault(k, set()).add(best)
            if a.get("vec") is not None:
                vecs.append(a["vec"])
                vec_story.append(best)
    if not any(a.get("brand") for a in articles):      # brand arenas match by brand instead
        stories = _merge_same_event(stories)
    return sort_stories([build_story(s["members"], same) for s in stories])


def build_story(m, same=None):
    """One story from its articles (also used again after the AI took articles out, engine/story_articles)."""
    same = same or _same_story
    from engine.network import independent_outlets
    raw_outlets = sorted({x["source"] for x in m})
    outlets = independent_outlets(m) or raw_outlets      # 1 Dec 2026: reprints / aggregator copies count once
    regions = sorted({x["region"] for x in m})
    severity = max(x["severity"] for x in m)
    negativity = sum(x["negativity"] for x in m) / len(m)
    cats = set().union(*(x["categories"] for x in m))
    spread = any(x["spread"] for x in m)
    # headline to show: from a real news outlet if possible, the most typical one (matches most of the others),
    # then the most widely worded, the most recent
    typ = _typical(m, same)
    lead = max(m, key=lambda x: (outlet_weight(x["source"]) == 1.0, typ.get(id(x), 0), not x.get("reach"),
                                 len(x["tokens"]), x["ts"]))
    n_out = len(outlets)
    n_eff = round(sum(outlet_weight(o) for o in outlets), 2)
    score = severity * 0.5 + negativity * 0.2 + min(1.0, math.log2(1 + n_out) / 4) * 0.6
    impact = max(1, min(5, round(1 + severity * 2 + math.log2(1 + n_out))))
    # CRISIS needs real harm (deaths, hospitalisations, Class I) AND pickup
    if severity >= 0.5 and n_out >= 3:
        tier, tier_label = "t1", "CRISIS"
    elif n_out >= 5 or severity >= 0.5:
        tier, tier_label = "t2", "STRESS"
    else:
        tier, tier_label = "t3", "WATCH"
    recent_12h = sum(1 for x in m if x["ts"] >= time.time() - 12 * 3600)
    try:                                       # 6 Dec 2026: the story's meaning (mean of its headlines), if read
        from engine.news_feed import story_vec
        svec = story_vec(m)
    except Exception:
        svec = None
    return {
        "vec":        svec,
        "tokens":     sorted(set().union(*(x["tokens"] for x in m))),
        "hazards":    sorted(set().union(*(x["hazards"] for x in m))),
        "recent_12h": recent_12h,
        "title":      lead["title"],
        "source":     lead["source"],
        "url":        lead["url"],
        "ts":         max(x["ts"] for x in m),
        "first_ts":   min(x["ts"] for x in m),
        "outlets":    n_out,
        "outlets_raw": len(raw_outlets),
        "outlets_eff": n_eff,
        "articles":   len(m),
        "regions":    regions,
        "categories": sorted(cats),
        "severity":   round(severity, 3),
        "negativity": round(negativity, 3),
        "spread":     spread,
        "spread_r":   spread_rate(m),
        "score":      round(score, 4),
        "impact":     impact,
        "tier":       tier,
        "tier_label": tier_label,
        "all_outlets": outlets,
        "raw_titles": [x.get("raw_title") or x["title"] for x in m],
        # article list (newest first) — kept for listed stories' pages, not stored per reading
        "members":    [{"title": x["title"], "source": x["source"], "url": x["url"],
                        "ts": x["ts"], "region": x["region"]}
                       for x in sorted(m, key=lambda x: x["ts"], reverse=True)[:40]],
        "_articles":  list(m),
    }


def sort_stories(out):
    out.sort(key=lambda s: (s["score"], s["ts"]), reverse=True)
    return out


# ─────────────────────────────────────────────
# STORY SCORES — 0–100 attention score per story, with a stable ID
# ─────────────────────────────────────────────
# What users will trade later. Published method:
#   reach      = log2(1+outlets) / log2(41)            40 outlets → full marks   (45 %)
#   geography  = regions reporting / 4 (US/UK/EU/AU)                            (15 %)
#   severity   = story severity 0–1 (deaths, hospitalisations, Class I…)        (20 %)
#   momentum   = new articles in the last 12 h / 8  (8+ new articles → full)  (20 %)
#   freshness  = 1.0 if the newest article is < 12 h old, falling to 0.3 at 98 h
#   score      = 100 × (weighted sum) × freshness
# A story keeps its ID across collector runs by matching it to the previous run's
# stories (same rule used to group articles), so its score can be followed over time.

STORY_INDEX_MAX = 40     # stories kept per reading for matching / trends
TREND_HOURS     = 3      # trend arrow compares with the score this many hours ago


def story_score(s, now=None):
    now = now or time.time()
    eff = s.get("outlets_eff")
    reach = min(1.0, math.log2(1 + (s["outlets"] if eff is None else eff)) / math.log2(41))
    geo = min(1.0, len(s.get("regions") or []) / 4)
    sev = float(s.get("severity") or 0)
    mom = min(1.0, s.get("recent_12h", 0) / 8)
    age_h = max(0.0, (now - s["ts"]) / 3600)
    fresh = 1.0 if age_h <= 12 else max(0.3, 1 - (age_h - 12) / 86)
    return round(100 * (0.45 * reach + 0.15 * geo + 0.20 * sev + 0.20 * mom) * fresh, 1)


def story_score_parts(s, now=None):
    """The story score split into its parts (for the story page). Same formula as story_score."""
    now = now or time.time()
    outlets = int(s.get("outlets") or 0)
    eff = s.get("outlets_eff")
    eff = outlets if eff is None else float(eff)
    regions = list(s.get("regions") or [])
    sev = float(s.get("severity") or 0)
    recent = int(s.get("recent_12h") or 0)
    reach = min(1.0, math.log2(1 + eff) / math.log2(41))
    geo = min(1.0, len(regions) / 4)
    mom = min(1.0, recent / 8)
    age_h = max(0.0, (now - float(s.get("ts") or now)) / 3600)
    fresh = 1.0 if age_h <= 12 else max(0.3, 1 - (age_h - 12) / 86)
    parts = [
        {"key": "reach", "label": "Reach", "weight": 45, "share": round(reach, 3),
         "points": round(45 * reach, 1),
         "detail": f"{outlets} outlet{'s' if outlets != 1 else ''} in the current news"
                   + (f" ({eff:g} counted — law-firm blogs count ¼)" if abs(eff - outlets) > 0.01 else "")
                   + " — full marks at 40"},
        {"key": "regions", "label": "Regions", "weight": 15, "share": round(geo, 3),
         "points": round(15 * geo, 1), "detail": f"{len(regions)} of 4 ({', '.join(regions) or 'none'})"},
        {"key": "severity", "label": "Severity", "weight": 20, "share": round(sev, 3),
         "points": round(20 * sev, 1),
         "detail": ("none mentioned" if sev == 0 else "low" if sev < 0.34 else "medium" if sev < 0.67 else "high")
                   + " — deaths, hospitalisations, children, Class I, nationwide…"},
        {"key": "momentum", "label": "Momentum", "weight": 20, "share": round(mom, 3),
         "points": round(20 * mom, 1), "detail": f"{recent} new article{'s' if recent != 1 else ''} in the last 12 h — full marks at 8"},
    ]
    base = sum(p["points"] for p in parts)
    return {"parts": parts, "subtotal": round(base, 1), "freshness": round(fresh, 3),
            "newest_age_h": round(age_h, 1), "score": round(base * fresh, 1)}


def score_if_quiet(s, at_ts, articles_ts=None):
    """Score at `at_ts` if no new coverage arrives: momentum drops out as articles age
    past 12 h, freshness fades. `articles_ts`: article times (else recent_12h is assumed
    to age out by then)."""
    q = dict(s)
    if articles_ts is not None:
        q["recent_12h"] = sum(1 for t in articles_ts if t >= at_ts - 12 * 3600)
    elif at_ts - float(s.get("ts") or at_ts) > 12 * 3600:
        q["recent_12h"] = 0
    return story_score_parts(q, at_ts)["score"]


def _load_story_index(session, before_ts=None, arena="food"):
    """story_index list from the latest reading of an arena (optionally at or before a time).
    Food readings live in index_ticks (FSNI rows); other arenas in arena_readings."""
    import sqlalchemy as sa
    if arena != "food":
        q = ("SELECT story_index FROM arena_readings WHERE arena = :a"
             + (" AND ts <= :b" if before_ts else "") + " ORDER BY ts DESC LIMIT 1")
        params = {"a": arena}
        if before_ts:
            params["b"] = before_ts
        try:
            row = session.execute(sa.text(q), params).fetchone()
            return json.loads(row[0]) if row else []
        except Exception as e:
            print(f"⚠️ story_index load error ({arena}): {e}")
            return []
    q = ("SELECT headlines FROM index_ticks WHERE headlines LIKE :pat"
         + (" AND ts <= :b" if before_ts else "") + " ORDER BY ts DESC LIMIT 1")
    params = {"pat": '%"story_index"%'}
    if before_ts:
        params["b"] = before_ts
    try:
        row = session.execute(sa.text(q), params).fetchone()
        if not row:
            return []
        return (json.loads(row[0]) or {}).get("story_index") or []
    except Exception as e:
        print(f"⚠️ story_index load error: {e}")
        return []


def _same_story_over_time(new, old):
    """Is `new` (this run) the continuation of `old` (previous run)?
    Stories pick up vocabulary as they grow, so we ask whether most of the OLD story's
    key words are still present, rather than requiring the two to look alike overall."""
    if new["hazards"] and old["hazards"] and not (new["hazards"] & old["hazards"]):
        return False
    a, b = new["tokens"], old["tokens"]
    inter = len(a & b)
    if inter == 0:
        return False
    if inter / len(a | b) >= 0.34:
        return True
    if inter >= 2 and inter / len(b) >= 0.6:          # most of the old story is still there
        return True
    return len(b) == 1 and len(a) <= 3                 # tiny one-word stories, only if still tiny


def _headline_brand(title):
    try:
        from engine.everyday import brand_in
        b = brand_in([title or ""])
        return b.lower().replace("’", "'") if b else None
    except Exception:
        return None


def assign_story_ids(stories, session, now=None, arena="food"):
    """Give each story a stable sid, first_seen, score, and the score change over TREND_HOURS."""
    import hashlib
    now = now or time.time()
    prev = _load_story_index(session, arena=arena)
    try:   # listed stories that fell out of the last reading can still be picked up again
        from engine.story_listing import listed_for_matching
        have = {p.get("sid") for p in prev}
        prev = prev + [x for x in listed_for_matching(session, arena) if x["sid"] not in have]
    except Exception as e:
        print(f"⚠️ listed-story matching skipped: {e}")
    prev_t = _load_story_index(session, before_ts=now - TREND_HOURS * 3600, arena=arena)
    prev_sets = [{**p, "tokens": set(p.get("tokens") or []), "hazards": set(p.get("hazards") or [])} for p in prev]
    try:                                           # 6 Dec 2026: the same story over time by meaning, when both were read
        import numpy as _np
        from engine.stream import unpack as _unpack
        from engine.news_feed import same_line as _same_line
        for p in prev_sets:
            p["_v"] = _unpack(p["vec"]) if p.get("vec") else None
        _line_t = _same_line(session)[0] - 0.05     # a story's headlines drift a little as it grows
    except Exception:
        _np, _line_t = None, None
    then = {p["sid"]: p.get("score") for p in prev_t if p.get("sid")}
    used = set()
    for s in stories:
        s["story_score"] = story_score(s, now)
    for s in sorted(stories, key=lambda x: x["story_score"], reverse=True):
        me = {"tokens": set(s["tokens"]), "hazards": set(s["hazards"])}
        best, best_j = None, 0.0
        sv = s.get("vec")
        for p in prev_sets:
            if p["sid"] in used:
                continue
            msim = None
            if _np is not None and sv is not None and p.get("_v") is not None:
                msim = float(_np.dot(_np.asarray(sv), p["_v"]))
                if msim < _line_t:
                    continue                          # both read by meaning: meaning decides, words do not
            elif not _same_story_over_time(me, p):
                continue
            pc, mc = (p.get("company") or "").lower(), (s.get("company") or "").lower()
            if pc and mc and pc != mc:                    # a story never changes brand
                continue
            pb, mb = _headline_brand(p.get("title")), _headline_brand(s.get("title"))
            if pb and mb and pb != mb:                    # …judged by the brand in each main headline too
                continue
            shared = len(me["tokens"] & p["tokens"])
            # most shared words wins (so when two stories merge, the bigger one keeps its
            # id); ties go to the one whose words are most fully covered. By meaning: the closest wins.
            j = (100 + msim) if msim is not None else shared + shared / max(1, len(p["tokens"]))
            if j > best_j:
                best, best_j = p, j
        if best:
            s["sid"], s["first_seen"] = best["sid"], best.get("first_seen") or s["first_ts"]
            used.add(best["sid"])
        else:
            s["sid"] = hashlib.sha1(f"{arena}|{s['title']}|{now}".encode()).hexdigest()[:10]
            s["first_seen"] = now
        old = then.get(s["sid"])
        s["score_then"] = old
        s["score_delta"] = round(s["story_score"] - old, 1) if old is not None else None
        s["is_new"] = s["first_seen"] >= now - TREND_HOURS * 3600
    return stories


# ─────────────────────────────────────────────
# SPREAD RATE (R) — narrative economics: stories spread like epidemics
# R = new coverage in the last 24 h ÷ new coverage in the 24 h before (each +1 to tame small numbers).
# R > 1: each wave is bigger than the last → spreading. R < 1: fading. Recorded only for now:
# it is checked against what really follows (forward log) before it may influence anything.
# ─────────────────────────────────────────────
SPREAD_UP, SPREAD_DOWN, SPREAD_MIN = 1.3, 0.7, 3


def spread_rate(articles, now=None):
    """articles: [{'ts', 'source', 'title'}…] → {r, new_24h, prev_24h, label}. Counts distinct (outlet, headline)."""
    now = now or time.time()
    seen, a24, p24 = set(), 0, 0
    for a in articles or []:
        k = ((a.get("source") or "").lower(), (a.get("title") or "").lower()[:80])
        if k in seen:
            continue
        seen.add(k)
        age = now - float(a.get("ts") or 0)
        if 0 <= age < DAY_S:
            a24 += 1
        elif DAY_S <= age < 2 * DAY_S:
            p24 += 1
    r = round((a24 + 1) / (p24 + 1), 2)
    if a24 + p24 < SPREAD_MIN:
        label = "too little data"
    elif r >= SPREAD_UP and a24 >= SPREAD_MIN:
        label = "spreading"
    elif r <= SPREAD_DOWN:
        label = "fading"
    else:
        label = "steady"
    return {"r": r, "new_24h": a24, "prev_24h": p24, "label": label}


DAY_S = 86400


def compact_story_index(stories, first=None):
    """What is stored per reading (top STORY_INDEX_MAX by score) for matching and trends. `first(story)` → True puts a
    story ahead of those for which it is False (then by score)."""
    flag = {id(x): (first(x) if first else True) for x in stories}
    top = sorted(stories, key=lambda x: (not flag[id(x)], -x["story_score"]))[:STORY_INDEX_MAX]
    return [{"sid": s["sid"], "title": s["title"], "score": s["story_score"], "delta": s["score_delta"],
             "outlets": s["outlets"], "articles": s["articles"], "regions": s["regions"],
             "categories": s["categories"], "first_seen": s["first_seen"], "ts": s["ts"],
             "url": s["url"], "source": s["source"], "listed": s.get("listed", False),
             "severity": s["severity"], "recent_12h": s["recent_12h"], "outlets_eff": s.get("outlets_eff"),
             "company": s.get("company"), "arena": s.get("arena", "food"),
             "sector": s.get("sector"), "trending": s.get("trending"),
             "closes_at": s.get("closes_at"),
             "spread_r": s.get("spread_r"),
             "tokens": s["tokens"][:40], "hazards": s["hazards"], "tags_by": s.get("tags_by"),
             "vec": _pack_vec(s.get("vec"))} for s in top]


def _pack_vec(v):
    if v is None:
        return None
    try:
        from engine.stream import pack
        return pack(v)
    except Exception:
        return None


# ─────────────────────────────────────────────
# FDA — recent enforcement reports (openFDA)
# ─────────────────────────────────────────────

_FDA_LAST = {"ts": 0.0, "val": None}
FDA_REUSE_H = 6


def _fda_fallback(why):
    """The FDA server failed: reuse the last good reading (up to FDA_REUSE_H hours old) so a server error
    doesn't look like 'no recalls' and make the index jump (seen 23 Nov 2026: HTTP 500 → 0 events)."""
    if _FDA_LAST["val"] and time.time() - _FDA_LAST["ts"] <= FDA_REUSE_H * 3600:
        print(f"⚠️ FDA API {why} — reusing the reading from {int((time.time() - _FDA_LAST['ts']) / 60)} min ago")
        return dict(_FDA_LAST["val"])
    print(f"⚠️ FDA API {why}")
    return {"events": 0, "class1_events": 0}


def fetch_fda_signal():
    """Food enforcement reports in the last 30 days. Returns dict; on a server error the last good reading
    (up to 6 h old), else zeros."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=30)
    url = ("https://api.fda.gov/food/enforcement.json?search=report_date:["
           f"{start:%Y%m%d}+TO+{end:%Y%m%d}]&limit=1000")
    try:
        r = requests.get(url, timeout=15, headers=UA)
        if r.status_code == 404:               # openFDA: no matches
            return {"events": 0, "class1_events": 0}
        if r.status_code != 200:
            return _fda_fallback(f"returned {r.status_code}")
        results = r.json().get("results", [])
        events = {x.get("event_id") or x.get("recall_number") for x in results}
        class1 = {x.get("event_id") or x.get("recall_number") for x in results
                  if (x.get("classification") or "").strip() == "Class I"}
        val = {"events": len(events), "class1_events": len(class1)}
        _FDA_LAST.update(ts=time.time(), val=val)
        return val
    except Exception as e:
        return _fda_fallback(f"error: {e}")


# ─────────────────────────────────────────────
# GDELT — geographic spread + source diversity (last 24h)
# ─────────────────────────────────────────────

GDELT_API = (
    "https://api.gdeltproject.org/api/v2/doc/doc"
    "?query=(%22food%20recall%22%20OR%20%22food%20contamination%22%20OR%20%22food%20poisoning%22"
    "%20OR%20salmonella%20OR%20listeria)"
    "&mode=artlist&maxrecords=250&format=json&timespan=24h"
)


_GDELT_LAST = {"ts": 0.0, "res": None}
GDELT_REUSE_H = 6


def _gdelt_fallback(why):
    """GDELT refuses often (429). Dropping it made the safety half jump ~10 points between readings,
    so the last good answer (≤ GDELT_REUSE_H old) is reused instead — the index moves with news, not with rate limits."""
    last = _GDELT_LAST["res"]
    if last and time.time() - _GDELT_LAST["ts"] < GDELT_REUSE_H * 3600:
        print(f"⚠️ GDELT {why} — reusing last good reading ({(time.time() - _GDELT_LAST['ts']) / 60:.0f} min old)")
        return {**last, "cached": True}
    print(f"⚠️ GDELT {why}")
    return {"country_count": 0, "source_count": 0, "ok": False}


def fetch_gdelt_signal():
    try:
        r = requests.get(GDELT_API, timeout=20, headers=UA)
        if r.status_code != 200:
            return _gdelt_fallback(f"returned {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            return _gdelt_fallback(f"non-JSON reply: {r.text[:60]!r}")
        arts = data.get("articles", [])
        countries = {a["sourcecountry"] for a in arts if a.get("sourcecountry")}
        sources = {a["domain"] for a in arts if a.get("domain")}
        print(f"🌍 GDELT: {len(countries)} countries, {len(sources)} sources, {len(arts)} articles")
        res = {"country_count": len(countries), "source_count": len(sources), "ok": True}
        _GDELT_LAST["ts"], _GDELT_LAST["res"] = time.time(), res
        return res
    except Exception as e:
        return _gdelt_fallback(f"error: {e}")


# ─────────────────────────────────────────────
# BASELINE — rolling 7-day median of each raw metric
# ─────────────────────────────────────────────
# Every component is scored against what is NORMAL for that metric,
# not against a fixed limit. A typical day scores ~20; double the usual
# level ~60; four times the usual level 100.

BASELINE_DAYS        = 7
BASELINE_MIN_SAMPLES = 4      # fewer than this → today's level is "normal"
BASELINE_MAX_ROWS    = 400    # ~4 days at 15-min ticks; enough for a stable median

# Floors stop tiny baselines (e.g. 0 Class I recalls) from exploding the ratio
RAW_FLOORS = {
    "stories": 5, "articles": 10, "severity": 0.1, "negativity": 0.1,
    "fda_class1": 2, "fda_events": 5, "outlets": 5, "top_story_outlets": 3,
    "gdelt_sources": 10, "gdelt_countries": 3, "regions": 2,
    "categories": 3, "spread_share": 0.05, "story_span_h": 6,
}


def get_baselines(session) -> dict:
    """Median of each raw metric over previous FSNI ticks (last 7 days)."""
    import sqlalchemy as sa
    cutoff_ts = max(time.time() - BASELINE_DAYS * 24 * 3600, US_ONLY_SINCE)   # readings with the old feeds are not "normal"
    samples = {k: [] for k in RAW_FLOORS}
    try:
        rows = session.execute(
            sa.text("SELECT headlines FROM index_ticks "
                    "WHERE ts >= :cutoff AND headlines IS NOT NULL "
                    "ORDER BY ts DESC LIMIT :lim"),
            {"cutoff": cutoff_ts, "lim": BASELINE_MAX_ROWS}
        ).fetchall()
        for (h,) in rows:
            try:
                raw = (json.loads(h) or {}).get("meta", {}).get("raw")
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            for k in samples:
                v = raw.get(k)
                if isinstance(v, (int, float)):
                    samples[k].append(float(v))
    except Exception as e:
        print(f"⚠️ Baseline query error: {e}")

    out = {}
    for k, vals in samples.items():
        if len(vals) >= BASELINE_MIN_SAMPLES:
            vals.sort()
            n = len(vals)
            out[k] = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
    out["_samples"] = max((len(v) for v in samples.values()), default=0)
    return out


def _rel(raw, base, key):
    """Score 0-1 for a raw metric relative to its baseline.
    ratio 1 (normal) → 0.20, 1.5 → 0.43, 2 → 0.60, 3 → 0.83, 4+ → 1.0"""
    cur = raw.get(key)
    if cur is None:
        return None
    b = base.get(key, cur)                       # no history yet → today is normal
    b = max(b, RAW_FLOORS[key])
    r = max(0.0, cur) / b
    if r <= 1:
        return 0.2 * r
    return min(1.0, 0.2 + 0.4 * math.log2(r))


def _mean(*xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else 0.0


# ─────────────────────────────────────────────
# MAIN INDEX CALCULATION
# ─────────────────────────────────────────────

def _pct(x):
    return round(max(0.0, min(1.0, x)) * 100, 1)


def calculate_narrative_index() -> dict:
    session = SessionLocal()
    try:
        articles, stats = pull_rss_articles()
        stories = group_stories(articles)
        try:                                     # 12 Dec 2026: the biggest stories' articles read by the AI
            from engine.story_articles import check_groups
            check_groups(stories, None, session)
        except Exception as e:
            print(f"⚠️ [food] story articles: {e}")
            for s_ in stories:
                s_.pop("_articles", None)
        print(f"🧩 {len(articles)} articles grouped into {len(stories)} distinct stories")
        try:                                     # 6 Dec 2026: tags read by the AI, not word lists (engine/tags)
            from engine.tags import tag_stories
            tag_stories(stories, "food", session)
        except Exception as e:
            print(f"⚠️ [food] tags: {e}")

        fda = fetch_fda_signal()
        print(f"🏛️ FDA last 30d: {fda['events']} recall events, {fda['class1_events']} Class I")
        gdelt = fetch_gdelt_signal()

        # ── Raw metrics for this run (stored, and used for future baselines) ──
        n_st = len(stories)
        top_sev = sorted((s["severity"] for s in stories), reverse=True)[:5]
        by_reach = sorted(stories, key=lambda s: s["outlets"], reverse=True)[:5]
        cats = set().union(*(s["categories"] for s in stories)) if stories else set()
        raw = {
            "stories":           n_st,
            "articles":          len(articles),
            "severity":          round(sum(top_sev) / 5, 4) if top_sev else 0.0,
            # each story's negativity weighted by its articles (6 Dec 2026: read per story by the AI, engine/tags)
            "negativity":        round(sum(s["negativity"] * s["articles"] for s in stories) / max(1, sum(s["articles"] for s in stories)), 4)
                                 if stories else 0.0,
            "fda_class1":        fda["class1_events"],
            "fda_events":        fda["events"],
            "outlets":           len({a["source"] for a in articles}),
            "top_story_outlets": by_reach[0]["outlets"] if by_reach else 0,
            "regions":           len({a["region"] for a in articles}),
            "categories":        len(cats),
            "spread_share":      round(sum(1 for s in stories if s["spread"]) / n_st, 4) if n_st else 0.0,
            # how long the most-covered stories have been running (hours)
            "story_span_h":      round(_mean(*[(s["ts"] - s["first_ts"]) / 3600 for s in by_reach]), 2),
        }
        if gdelt["ok"]:
            raw["gdelt_sources"]   = gdelt["source_count"]
            raw["gdelt_countries"] = gdelt["country_count"]

        base = get_baselines(session)
        n_base = base.get("_samples", 0)
        warm = n_base >= BASELINE_MIN_SAMPLES
        print(f"📐 Baseline: {n_base} previous runs" + ("" if warm else " (warming up — today = normal)"))

        # ── Components (0-1), each relative to its own normal ──
        R = lambda k: _rel(raw, base, k)
        volume      = _mean(R("stories"), R("articles"))
        severity    = R("severity")
        negativity  = R("negativity")
        regulatory  = 0.7 * R("fda_class1") + 0.3 * R("fda_events")
        sources     = _mean(R("outlets"), R("gdelt_sources"), R("top_story_outlets"))
        geography   = R("gdelt_countries") if gdelt["ok"] else R("regions")
        breadth     = _mean(R("categories"), R("spread_share"))
        persistence = R("story_span_h")

        intensity_axis = (0.25 * volume + 0.25 * severity + 0.15 * negativity
                          + 0.35 * regulatory) * 100
        diffusion_axis = (0.30 * sources + 0.25 * geography + 0.25 * breadth
                          + 0.20 * persistence) * 100
        final_index = round(min(100.0, max(0.0,
                            intensity_axis * 0.45 + diffusion_axis * 0.55)), 2)

        def vs(k, fmt="{:.0f}"):
            if k not in raw:
                return "n/a"
            b = base.get(k)
            return fmt.format(raw[k]) + (f" vs normal {fmt.format(b)}" if b is not None else " (baseline building)")

        components = {
            "volume":      {"value": _pct(volume),      "detail": f"stories {vs('stories')} · articles {vs('articles')}"},
            "severity":    {"value": _pct(severity),    "detail": f"top-5 severity {vs('severity', '{:.2f}')}"},
            "negativity":  {"value": _pct(negativity),  "detail": f"tone {vs('negativity', '{:.2f}')}"},
            "regulatory":  {"value": _pct(regulatory),  "detail": f"FDA 30d Class I {vs('fda_class1')} · all {vs('fda_events')}"},
            "sources":     {"value": _pct(sources),     "detail": f"outlets {vs('outlets')} · top story {vs('top_story_outlets')} · GDELT {vs('gdelt_sources')}"},
            "geography":   {"value": _pct(geography),   "detail": f"countries {vs('gdelt_countries')}" if gdelt["ok"] else f"feed regions {vs('regions')}"},
            "breadth":     {"value": _pct(breadth),     "detail": f"categories {vs('categories')}: " + (", ".join(sorted(cats)) or "none")},
            "persistence": {"value": _pct(persistence), "detail": f"top stories running {vs('story_span_h', '{:.1f}')} h"},
        }
        rss_outlets = raw["outlets"]

        assign_story_ids(stories, session)
        by_score = sorted(stories, key=lambda x: x["story_score"], reverse=True)
        try:
            from engine.story_listing import update_listings
            update_listings(stories, session, arena="food")
        except Exception as e:
            print(f"⚠️ Story listing error: {e}")
        story_index = compact_story_index(stories)
        top = [{k: v for k, v in s.items() if k not in ("all_outlets", "tokens", "hazards", "members", "raw_titles")}
               | {"outlet_names": s["all_outlets"][:6]}
               for s in by_score[:MAX_STORIES]]

        print(f"📊 Intensity: {intensity_axis:.1f} | Diffusion: {diffusion_axis:.1f} | Final: {final_index}")
        for s in top[:3]:
            d = s.get("score_delta")
            print(f"   • score {s['story_score']:.1f}{'' if d is None else f' ({d:+.1f}/{TREND_HOURS}h)'} "
                  f"[{s['outlets']} outlets] {s['title'][:80]}")

        return {
            "value":           final_index,
            "intensity_score": round(intensity_axis, 2),
            "diffusion_score": round(diffusion_axis, 2),
            "payload": {
                "v": 2,
                "stories": top,
                "story_index": story_index,
                "components": components,
                "meta": {**stats, "stories_total": n_st, "outlets": rss_outlets,
                         "gdelt_ok": gdelt["ok"], "baseline_runs": n_base, "raw": raw},
            },
        }
    finally:
        session.close()


# ─────────────────────────────────────────────
# STORE TICK
# ─────────────────────────────────────────────

def store_index_tick(scores: dict):
    session = SessionLocal()
    try:
        tick = IndexTick(
            value           = scores["value"],
            volatility      = 0.0,
            ts              = time.time(),
            intensity_score = scores["intensity_score"],
            diffusion_score = scores["diffusion_score"],
            headlines       = json.dumps(scores["payload"]),
        )
        session.add(tick)
        session.commit()
        print(f"✅ Tick stored: {scores['value']} (I:{scores['intensity_score']} "
              f"D:{scores['diffusion_score']}) [{len(scores['payload']['stories'])} stories]")
    except Exception as e:
        session.rollback()
        print(f"❌ Tick store error: {e}")
    finally:
        session.close()


# ─────────────────────────────────────────────
# SCHEDULER
# ─────────────────────────────────────────────

# 12 Dec 2026: the collector stalled for hours with nothing in the logs. Every step now says where it is; a watchdog
# writes the collector's exact line to the log (and the audit) when one step takes longer than STUCK_S.
STUCK_S = 300
_beat = {"step": "starting", "since": time.time(), "thread": None, "runs": 0, "last_run_s": None, "stuck": None}


def beat(step):
    _beat["step"], _beat["since"] = step, time.time()


def collector_status():
    out = {k: _beat[k] for k in ("step", "runs", "last_run_s", "stuck")}
    out["in_step_s"] = round(time.time() - _beat["since"])
    return out


def check_stuck(told=None):
    """→ the (step, since) it reported, or `told` when nothing new is stuck."""
    import traceback
    t = _beat.get("thread")
    if t is None or time.time() - _beat["since"] < STUCK_S or told == (_beat["step"], _beat["since"]):
        return told
    frame = sys._current_frames().get(t)
    full = traceback.format_stack(frame) if frame else []
    # our own lines say WHICH step and query; the library lines only say "waiting" — keep ours, plus the innermost two
    own = [l for l in full if "site-packages" not in l and "/lib/python" not in l]
    stack = own[-8:] + [l for l in full[-2:] if l not in own]
    _beat["stuck"] = {"step": _beat["step"], "for_s": round(time.time() - _beat["since"]), "at": time.time(),
                      "where": [l.strip().replace("\n", " | ")[:300] for l in stack]}
    print(f"🐢 Collector stuck {round(time.time() - _beat['since'])} s in step '{_beat['step']}':\n" + "".join(stack))
    return (_beat["step"], _beat["since"])


def _watchdog():
    told = None
    while True:
        time.sleep(60)
        try:
            told = check_stuck(told)
        except Exception as e:
            print(f"⚠️ watchdog: {e}")


def run_collector_loop():
    """Start the collector in a background thread. Call from app startup."""
    import threading

    def _loop():
        print("🚀 Narrative Index Collector started")
        _beat["thread"] = threading.get_ident()
        while True:
            t_run = time.time()
            try:
                beat("food index")
                scores = calculate_narrative_index()
                meta = scores["payload"]["meta"]
                # No news data at all (every feed failed) → don't record a reading.
                # Contracts settle on the average of readings; a fake near-zero
                # reading during an outage would distort settlement.
                if meta.get("feeds_ok", 0) == 0:
                    print("⏭️ No feeds reachable — reading skipped (not stored)")
                else:
                    store_index_tick(scores)
            except Exception as e:
                print(f"❌ Collector error: {e}")
            try:   # other arenas (brand scandals …) — separate from the FSNI
                from engine.arenas import collect_all_arenas
                collect_all_arenas()
            except Exception as e:
                print(f"❌ Arena collector error: {e}")
            _beat["runs"] += 1
            _beat["last_run_s"] = round(time.time() - t_run)
            print(f"⏱️ Collector run {_beat['runs']} took {_beat['last_run_s']} s")
            beat("sleeping")
            time.sleep(COLLECT_EVERY_SECS)

    threading.Thread(target=_loop, daemon=True).start()
    threading.Thread(target=_watchdog, name="collector-watchdog", daemon=True).start()


# ─────────────────────────────────────────────
# COMPATIBILITY SHIM — used by exchange pricing / P&L. Do not change.
# ─────────────────────────────────────────────

def get_risk_index() -> float:
    import sqlalchemy as sa
    session = SessionLocal()
    try:
        row = session.execute(
            # Delivery Pulse rows only (FSNI rows have `headlines` set)
            sa.text("SELECT value FROM index_ticks WHERE headlines IS NULL "
                    "ORDER BY ts DESC LIMIT 1")
        ).fetchone()
        return float(row[0]) if row else 10.0
    except Exception:
        return 10.0
    finally:
        session.close()
