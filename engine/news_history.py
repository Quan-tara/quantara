"""
News history test (29 Nov 2026) — hundreds of past cases instead of waiting a year — RESEARCH ONLY
=====================================================================================================
Live, fewer than one US food trouble story a week starts spreading, so the tip rule would need until 2027 to be
tested. The past has hundreds. For every tracked brand (engine/reality.BRANDS) and YEARS, from free sources:

  Source: Media Cloud's US national news collection since Jan 2023 when MEDIACLOUD_API_KEY is set (29 Nov 2026);
  otherwise GDELT, whose free search only reaches ~3 months back. Same steps either way:
  1. GDELT / Media Cloud: trouble articles about the brand per day — "<brand>" with boycott, lawsuit, recall,
     outrage, backlash, scandal, outbreak, shrinkflation… (US, English).
  2. Episodes: a day when trouble coverage jumps (≥ START_MIN articles and ≥ START_X × the brand's normal level of the
     60 days before), at most one per COOLDOWN_D days. Picked mechanically — not remembered crises — so the blow-ups
     AND the many that fizzled are both in (no survivorship bias).
  3. For each episode, GDELT's article list from the day before to TIP_DAYS after: DISTINCT OUTLETS per day — the same
     unit as the live tip rule (outlets at the start, outlets by day 5).
  4. "Beyond the news": English Wikipedia pageviews of the brand ≥ 2× normal within TIP_DAYS (the live rule needs talk
     beyond the news; pageviews are the free daily public-attention series that goes back to 2015).
  5. What followed: the share's abnormal return (beta-adjusted, the event-study measure) after 5 and 20 trading days.

Then: tip rates for several tip definitions, and — the real question — do stories that tip by a definition hurt the
share more than those that don't? Note: GDELT sees thousands of outlets, our live feeds a few dozen, so absolute
outlet numbers are not comparable; relative growth (×1.5, ×2, ×3 in 5 days) is. Nothing here changes the live rule,
the index or the game; it runs slowly in the background (GDELT limits requests) and resumes after a restart.
(Related studies: engine/backtest.py rebuilds ~38 famous past cases from Google Trends; engine/history_test.py
replays our own stored readings since October. This one is the large, mechanically sampled set.)
"""
import json
import statistics
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests
from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

YEARS = (0, 2023, 2024, 2025, 2026)   # 0 = the rolling window GDELT's free search covers (about the last 3 months)
WINDOW_D = 85                     # GDELT DOC 2.0 only searches ~3 months back (29 Nov 2026) — the fallback without a key.
MC_YEARS = (2023, 2024, 2025, 2026)   # Media Cloud (MEDIACLOUD_API_KEY set): Jan 2023 up to yesterday, replaces GDELT.
MC = "https://search.mediacloud.org/api/"
MC_US_NATIONAL = 34412234         # Media Cloud collection: United States – National
MC_PAUSE_S = 7                    # Media Cloud allows ~10 requests a minute
MC_PAGE = 1000
START_MIN = 5
START_X = 3.0
COOLDOWN_D = 30
TIP_DAYS = 5
BEYOND_X = 2.0
PAUSE_S = 8                       # between GDELT requests
MAX_EPISODES_PER_YEAR = 10
TROUBLE = ("boycott OR lawsuit OR sued OR recall OR outrage OR backlash OR scandal OR outbreak OR contamination "
           "OR protest OR shrinkflation OR \"price gouging\" OR \"class action\" OR fined OR investigation")
GDELT = "https://api.gdeltproject.org/api/v2/doc/doc"
UA = {"User-Agent": "QuantaraBot/1.0 (food reputation research; https://quantara-7fdc.onrender.com)"}
GROWTH_DEFS = (1.5, 2.0, 3.0)    # tipped = outlets by day 5 ≥ factor × outlets at the start (+ beyond the news)


class HistSeries(Base):
    __tablename__ = "news_hist_series"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    brand  = Column(String(40), nullable=False, index=True)
    year   = Column(Integer, nullable=False)
    status = Column(String(10), nullable=False)          # OK | ERROR | EMPTY
    series = Column(Text, nullable=True)                 # JSON {day: trouble articles}
    error  = Column(String(200), nullable=True)
    ts     = Column(Float, nullable=False)


class HistEpisode(Base):
    __tablename__ = "news_hist_episodes"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    brand       = Column(String(40), nullable=False, index=True)
    day         = Column(String(10), nullable=False, index=True)
    articles    = Column(Integer, nullable=True)          # trouble articles on the start day
    normal      = Column(Float, nullable=True)            # the brand's normal level before
    status      = Column(String(10), nullable=False)      # NEW | OK | ERROR
    start       = Column(Integer, nullable=True)          # distinct outlets up to the end of the start day
    by_day      = Column(String(200), nullable=True)      # JSON: distinct outlets so far, days 0..TIP_DAYS
    truncated   = Column(Integer, nullable=True)          # 1 = article list capped at 250 (a big story)
    titles      = Column(Text, nullable=True)             # JSON: first headlines (what it was about)
    attention_x = Column(Float, nullable=True)            # max Wikipedia views days 0..5 / normal
    ab5         = Column(Float, nullable=True)            # abnormal share return, 5 trading days, %
    ab20        = Column(Float, nullable=True)
    error       = Column(String(200), nullable=True)
    ts          = Column(Float, nullable=False)


_state = {"running": False, "msg": "not started", "calls": 0, "started": None}


def _gdelt(params, tries=4):
    for i in range(tries):
        r = requests.get(GDELT, params=params, headers=UA, timeout=45)
        _state["calls"] += 1
        if r.status_code == 429:
            time.sleep(60 * (i + 1))
            continue
        if r.status_code != 200:
            raise RuntimeError(f"gdelt HTTP {r.status_code}")
        txt = r.text.strip()
        if not txt or txt == "{}":
            return {}                          # nothing found
        try:
            return r.json()
        except Exception:
            # GDELT explains a bad query in plain text — an error, never "nothing found" (29 Nov 2026)
            raise RuntimeError("gdelt said: " + txt[:150].replace("\n", " "))
    raise RuntimeError("gdelt HTTP 429 (rate limit)")


def _mc_key():
    import os
    return (os.environ.get("MEDIACLOUD_API_KEY") or "").strip()


def _mc(endpoint, params, tries=4):
    """Media Cloud search API (the same calls as their own python client, mediacloud 5.x)."""
    key = _mc_key()
    if not key:
        raise RuntimeError("no MEDIACLOUD_API_KEY")
    p = {"platform": "onlinenews-mediacloud", "cs": str(MC_US_NATIONAL), **params}
    for i in range(tries):
        r = requests.get(MC + endpoint, params=p, timeout=90,
                         headers={"Authorization": f"Token {key}", "Accept": "application/json", **UA})
        _state["mc_calls"] = _state.get("mc_calls", 0) + 1
        if r.status_code == 429:
            time.sleep(60 * (i + 1))
            continue
        if r.status_code // 100 != 2:
            raise RuntimeError(f"mediacloud HTTP {r.status_code}: " + r.text[:120].replace("\n", " "))
        try:
            return r.json()
        except Exception:
            raise RuntimeError("mediacloud said: " + r.text[:150].replace("\n", " "))
    raise RuntimeError("mediacloud HTTP 429 (rate limit)")


def _years():
    """Media Cloud's years once the key is set, else GDELT's rolling window."""
    return MC_YEARS if _mc_key() else (0,)


def _source(day=None):
    return "mediacloud" if _mc_key() else "gdelt"


def _window(now=None):
    end = datetime.fromtimestamp(now or time.time(), timezone.utc).date() - timedelta(days=1)
    return end - timedelta(days=WINDOW_D), end


# brand names that are also ordinary words: search a phrase that only means the company
AMBIGUOUS = {"target": ['"Target Corp"', '"Target stores"', '"Target store"'],
             "subway": ['"Subway restaurant"', '"Subway restaurants"', '"Subway sandwich"'],
             "sonic": ['"Sonic Drive-In"'], "corona": ['"Corona beer"', '"Corona Extra"'],
             "modelo": ['"Modelo beer"', '"Modelo Especial"'], "heinz": ['"Kraft Heinz"', '"Heinz ketchup"'],
             "kraft": ['"Kraft Heinz"', '"Kraft Foods"'], "oreo": ['"Oreo"'], "gatorade": ['"Gatorade"'],
             "celsius energy": ['"Celsius Holdings"', '"Celsius energy drink"'], "cava": ['"Cava Group"', '"Cava restaurant"'],
             "first watch": ['"First Watch restaurant"', '"First Watch Restaurant Group"'], "publix": ['"Publix"'],
             "h-e-b": ['"H-E-B"'], "hooters": ['"Hooters"'], "liquid death": ['"Liquid Death"'],
             "post holdings": ['"Post Holdings"'], "cheerios": ['"Cheerios"'], "doritos": ['"Doritos"'],
             "nestlé": ['"Nestle"', '"Nestlé"'], "dunkin": ['"Dunkin"'], "panera": ['"Panera"']}


def _name(key):
    return key.title().replace("'S", "'s")


def _query(key):
    names = AMBIGUOUS.get(key) or [f'"{key}"']
    who = names[0] if len(names) == 1 else "(" + " OR ".join(names) + ")"
    return f'{who} ({TROUBLE}) sourcelang:english sourcecountry:US'


MC_QUERY_V = 2                    # 2 = brand must be in the headline (30 Nov 2026: v1 matched any article that named the
                                  # brand anywhere — newsletters, roundups — so Walmart "trouble" was mostly unrelated news)
# brands whose name is also an ordinary word: the short name in the headline + the company phrase somewhere in the article
TITLE_WORD = {"target": "Target", "subway": "Subway", "sonic": "Sonic", "corona": "Corona", "modelo": "Modelo",
              "heinz": "Heinz", "kraft": "Kraft", "celsius energy": "Celsius", "cava": "Cava", "first watch": "First Watch"}


def _mc_query(key):
    names = AMBIGUOUS.get(key) or [f'"{key}"']
    if key in TITLE_WORD:
        anywhere = names[0] if len(names) == 1 else "(" + " OR ".join(names) + ")"
        return f'article_title:"{TITLE_WORD[key]}" AND {anywhere} AND ({TROUBLE})'
    head = " OR ".join(f"article_title:{n}" for n in names)
    return f"({head}) AND ({TROUBLE})"


def _mc_version(session):
    """Throw away Media Cloud results made with an older query, once (marker row: brand '__mc_query', year -1)."""
    m = session.query(HistSeries).filter(HistSeries.brand == "__mc_query").first()
    if m and m.series == str(MC_QUERY_V):
        return False
    session.query(HistSeries).filter(HistSeries.year.in_(MC_YEARS)).delete(synchronize_session=False)
    session.query(HistEpisode).delete(synchronize_session=False)
    session.query(HistSeries).filter(HistSeries.brand == "__mc_query").delete(synchronize_session=False)
    session.add(HistSeries(brand="__mc_query", year=-1, status="OK", series=str(MC_QUERY_V), ts=time.time()))
    session.commit()
    return True


def _mc_range(year):
    """Media Cloud year: from 2 months before (so January has a normal level to compare with) to the year end —
    or, for the current year, to yesterday."""
    end = min(date(year, 12, 31), _window()[1])
    return date(year - 1, 11, 1), end


def fetch_series_mc(key, year, mc=_mc):
    a, b = _mc_range(year)
    if b < date(year, 1, 1):
        return {}
    data = mc("search/count-over-time", {"q": _mc_query(key), "start": a.isoformat(), "end": b.isoformat()})
    per = {}
    for p in ((data.get("count_over_time") or {}).get("counts") or []):
        d = str(p.get("date"))[:10]
        per[d] = per.get(d, 0) + int(p.get("count") or 0)
    return per


def fetch_series(key, year, get=_gdelt, mc=_mc):
    """{day: trouble articles} for one brand: year 0 = GDELT's rolling window, other years = Media Cloud."""
    if year != 0:
        return fetch_series_mc(key, year, mc)
    a, b = _window()
    data = get({"query": _query(key), "mode": "timelinevolraw", "format": "json",
                "startdatetime": a.strftime("%Y%m%d000000"), "enddatetime": b.strftime("%Y%m%d235959")})
    per = {}
    for p in ((data.get("timeline") or [{}])[0].get("data") or []):
        d = datetime.strptime(p["date"][:8], "%Y%m%d").date().isoformat()
        per[d] = per.get(d, 0) + int(p.get("value") or 0)
    return per


def episodes(series, year=None):
    """[(day, articles, normal)]: days when trouble coverage jumps, one per COOLDOWN_D days (only days in `year`
    when given — the months before are just the normal level)."""
    days = sorted(series)
    out, last = [], None
    for i, d in enumerate(days):
        v = series[d]
        if v < START_MIN:
            continue
        prev = [series[x] for x in days[max(0, i - 60):max(0, i - 3)]]
        if len(prev) < 30:
            continue
        normal = max(statistics.median(prev), 0.5)
        if v >= START_X * normal and (last is None or (date.fromisoformat(d) - date.fromisoformat(last)).days >= COOLDOWN_D):
            last = d
            if year is None or d[:4] == str(year):
                out.append((d, v, round(normal, 2)))
    return out


def _cumulate(d0, items):
    """items = [(YYYY-MM-DD, outlet)] → distinct outlets so far at the end of days 0..TIP_DAYS."""
    seen, cum = set(), []
    for k in range(TIP_DAYS + 1):
        end = (d0 + timedelta(days=k)).isoformat()
        for d, o in items:
            if d and o and d <= end:
                seen.add(o.lower())
        cum.append(len(seen))
    return cum


def outlets_by_day_mc(key, day, mc=_mc):
    d0 = date.fromisoformat(day)
    a, b = d0 - timedelta(days=1), d0 + timedelta(days=TIP_DAYS)
    data = mc("search/story-list", {"q": _mc_query(key), "start": a.isoformat(), "end": b.isoformat(),
                                    "page_size": MC_PAGE, "sort_order": "asc"})
    st = data.get("stories") or []
    items = [(str(x.get("publish_date") or "")[:10], x.get("media_name") or x.get("media_url")) for x in st]
    titles = [(x.get("title") or "")[:160] for x in st[:5]]
    return _cumulate(d0, items), bool(data.get("pagination_token")), titles


def outlets_by_day(key, day, get=_gdelt, mc=_mc):
    """Distinct outlets per day, cumulative, from day 0 to TIP_DAYS; start = up to the end of day 0
    (the day before counts too, as the story can begin the evening before)."""
    if _source(day) == "mediacloud":
        return outlets_by_day_mc(key, day, mc)
    d0 = date.fromisoformat(day)
    a, b = d0 - timedelta(days=1), d0 + timedelta(days=TIP_DAYS)
    data = get({"query": _query(key), "mode": "artlist", "format": "json", "maxrecords": 250, "sort": "dateasc",
                "startdatetime": a.strftime("%Y%m%d000000"), "enddatetime": b.strftime("%Y%m%d235959")})
    arts = data.get("articles") or []
    sd = lambda x: (x.get("seendate") or "")[:8]
    cum = _cumulate(d0, [(f"{sd(x)[:4]}-{sd(x)[4:6]}-{sd(x)[6:8]}" if len(sd(x)) == 8 else "", x.get("domain")) for x in arts])
    titles = [x.get("title", "")[:160] for x in arts[:5]]
    return cum, len(arts) >= 250, titles


def _price_days():
    first = date(min(MC_YEARS), 1, 1) if _mc_key() else _window()[0]
    return (date.today() - first).days + 220          # + the year before, for the beta


def outcomes(key, day, cache):
    """Wikipedia attention (× normal, days 0..5) and abnormal share returns 5 / 20 trading days on."""
    from engine import reality as R
    d0 = date.fromisoformat(day)
    out = {"attention_x": None, "ab5": None, "ab20": None}
    wiki, tic = R.BRANDS[key]
    if ("v", key, day) not in cache:
        try:
            cache[("v", key, day)] = R._pageviews(wiki, d0 - timedelta(days=60), d0 + timedelta(days=TIP_DAYS))
        except Exception:
            cache[("v", key, day)] = {}
    views = cache[("v", key, day)]
    base = [views[k] for k in views if -45 <= (date.fromisoformat(k) - d0).days <= -15]
    after = [views[k] for k in views if 0 <= (date.fromisoformat(k) - d0).days <= TIP_DAYS]
    if len(base) >= 15 and after:
        out["attention_x"] = round(max(after) / max(statistics.median(base), 50), 2)
    if tic:
        if ("p", tic) not in cache:
            try:
                cache[("p", tic)] = R._closes(tic, _price_days())
            except Exception:
                cache[("p", tic)] = {}
        if ("p", R.BENCH) not in cache:
            try:
                cache[("p", R.BENCH)] = R._closes(R.BENCH, _price_days())
            except Exception:
                cache[("p", R.BENCH)] = {}
        closes, bench = cache[("p", tic)], cache[("p", R.BENCH)]
        if closes and bench:
            beta = R._beta(closes, bench, d0)
            out["ab5"] = R.abnormal_return(closes, bench, d0, 7, beta)      # ~5 trading days
            out["ab20"] = R.abnormal_return(closes, bench, d0, 28, beta)    # ~20 trading days
    return out


def _work(get=_gdelt, sleep=time.sleep, now=None, mc=_mc):
    """One full pass, resumable: series per brand-year, then episodes, then outlets + outcomes per episode."""
    from db.database import SessionLocal
    from engine import reality as R
    session = SessionLocal()
    cache = {}
    try:
        years = _years()
        session.query(HistSeries).filter(~HistSeries.year.in_(YEARS + (-1,))).delete(synchronize_session=False)   # retired years
        if _mc_key():
            _mc_version(session)
        if 0 not in years and session.query(HistSeries.id).filter(HistSeries.year == 0).first():
            # Media Cloud now covers GDELT's window too: drop the GDELT run so no story is counted twice
            w0 = _window()[0].isoformat()
            session.query(HistSeries).filter(HistSeries.year == 0).delete(synchronize_session=False)
            session.query(HistEpisode).filter(HistEpisode.day >= w0).delete(synchronize_session=False)
        session.commit()
        cur = max(MC_YEARS)
        have = {(b, y) for b, y, t in session.query(HistSeries.brand, HistSeries.year, HistSeries.ts)
                .filter(HistSeries.status != "ERROR").all() if y not in (0, cur) or time.time() - t < 7 * 86400}
        keys = sorted(R.BRANDS, key=lambda k: (R.BRANDS[k][1] is None, k))       # brands with a share first
        for key in keys:
            for y in years:
                if (key, y) in have:
                    continue
                _state["msg"] = f"news series {key} {y or 'last 3 months'}"
                session.query(HistSeries).filter(HistSeries.brand == key, HistSeries.year == y).delete()
                try:
                    ser = fetch_series(key, y, get, mc)
                    has = any(v for d, v in ser.items() if y == 0 or d[:4] == str(y))
                    session.add(HistSeries(brand=key, year=y, status="OK" if has else "EMPTY", series=json.dumps(ser), ts=time.time()))
                    eps = episodes(ser, y or None)[:MAX_EPISODES_PER_YEAR]
                    old = {d for (d,) in session.query(HistEpisode.day).filter(HistEpisode.brand == key).all()}
                    for d, v, nrm in eps:
                        if d not in old:
                            session.add(HistEpisode(brand=key, day=d, articles=v, normal=nrm, status="NEW", ts=time.time()))
                except Exception as e:
                    session.add(HistSeries(brand=key, year=y, status="ERROR", error=str(e)[:200], ts=time.time()))
                    if "429" in str(e):
                        sleep(900)                      # GDELT is tired: wait 15 minutes
                session.commit()
                sleep(PAUSE_S if y == 0 else MC_PAUSE_S)
        retry = [e for e in session.query(HistEpisode).filter(HistEpisode.status.in_(["NEW", "ERROR"])).order_by(HistEpisode.id).all()
                 if e.status == "NEW" or any(w in (e.error or "") for w in ("429", "timed out", "MEDIACLOUD", "HTTP 5"))]
        for ep in retry:
            _state["msg"] = f"episode {ep.brand} {ep.day}"
            try:
                cum, trunc, titles = outlets_by_day(ep.brand, ep.day, get, mc)
                ep.start, ep.by_day, ep.truncated, ep.titles = cum[0], json.dumps(cum), int(trunc), json.dumps(titles)
                o = outcomes(ep.brand, ep.day, cache)
                ep.attention_x, ep.ab5, ep.ab20 = o["attention_x"], o["ab5"], o["ab20"]
                ep.status, ep.error = "OK", None
            except Exception as e:
                ep.status, ep.error = "ERROR", str(e)[:200]
                if "429" in str(e):
                    session.commit()
                    sleep(900)
            session.commit()
            sleep(PAUSE_S if _source() == "gdelt" else MC_PAUSE_S)
        _state["msg"] = "finished"
    finally:
        session.close()


def _thread():
    _state.update(running=True, started=time.time(), msg="starting")
    try:
        _work()
    except Exception as e:
        _state["msg"] = f"stopped: {e}"[:200]
        print(f"⚠️ news history: {e}")
    finally:
        _state["running"] = False
        print(f"📚 news history: {_state['msg']} ({_state['calls']} GDELT, {_state.get('mc_calls', 0)} Media Cloud requests)")


def pending(session):
    """Is there still work (brand-years not fetched, episodes not measured)?"""
    from engine import reality as R
    ok = session.query(HistSeries).filter(HistSeries.status != "ERROR")
    if _mc_key():
        m = session.query(HistSeries.series).filter(HistSeries.brand == "__mc_query").first()
        if not m or m[0] != str(MC_QUERY_V):
            return True
        if ok.filter(HistSeries.year.in_(MC_YEARS)).count() < len(R.BRANDS) * len(MC_YEARS):
            return True
    elif ok.filter(HistSeries.year == 0, HistSeries.ts >= time.time() - 7 * 86400).count() < len(R.BRANDS):
        return True
    if session.query(HistEpisode.id).filter(HistEpisode.status == "NEW").first() is not None:
        return True
    return any("HTTP 5" in (e or "") for (e,) in session.query(HistEpisode.error).filter(HistEpisode.status == "ERROR").all())


def resume():
    """Called every collector cycle: (re)starts the background run while there is work left — so it carries on by
    itself after a deploy or restart."""
    if _state["running"]:
        return False
    from db.database import SessionLocal
    s = SessionLocal()
    try:
        if not pending(s):
            return False
    finally:
        s.close()
    start()
    return True


def start():
    """Start (or resume) the background run. Safe to call often."""
    if _state["running"]:
        return {"started": False, **progress()}
    threading.Thread(target=_thread, daemon=True).start()
    return {"started": True, **progress()}


def progress():
    return {"running": _state["running"], "msg": _state["msg"], "gdelt_requests": _state["calls"],
            "mediacloud_requests": _state.get("mc_calls", 0), "mediacloud_key": bool(_mc_key())}


# ───────────────────────────── results ─────────────────────────────
def _med(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 2) if xs else None


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 2) if xs else None


def _brands_total():
    from engine import reality as R
    return len(R.BRANDS)


def results(session):
    from engine.reality import wilson
    from engine.tipping import CANDIDATES, GROWTHS
    eps = session.query(HistEpisode).filter(HistEpisode.status == "OK").all()
    years = _years()
    q = session.query(HistSeries).filter(HistSeries.year.in_(years))
    series_done = {("last 3 months" if y == 0 else str(y)): q.filter(HistSeries.year == y, HistSeries.status != "ERROR").count() for y in years}
    errors = [e for (e,) in session.query(HistSeries.error).filter(HistSeries.status == "ERROR").order_by(HistSeries.id.desc()).limit(3).all()]
    empty = {("last 3 months" if y == 0 else str(y)): q.filter(HistSeries.year == y, HistSeries.status == "EMPTY").count() for y in years}
    ep_errors = [f"{e.brand} {e.day}: {e.error}" for e in session.query(HistEpisode).filter(HistEpisode.status == "ERROR")
                 .order_by(HistEpisode.id.desc()).limit(3).all()]
    cases = []
    for e in eps:
        cum = json.loads(e.by_day or "[]")
        if not cum or (e.start or 0) < 3:
            continue                                   # the live rule only starts at 3 outlets too
        cases.append({"brand": e.brand, "day": e.day, "source": _source(e.day), "start": e.start, "outlets_5d": cum[-1], "truncated": bool(e.truncated),
                      "beyond": (e.attention_x or 0) >= BEYOND_X, "attention_x": e.attention_x, "ab5": e.ab5, "ab20": e.ab20,
                      "titles": json.loads(e.titles or "[]")[:2]})
    defs = {}
    for f in GROWTH_DEFS:                              # relative growth: comparable to the live feeds
        tip = lambda c: c["outlets_5d"] >= f * c["start"] and c["beyond"]
        t = [c for c in cases if tip(c)]
        n = [c for c in cases if not tip(c)]
        defs[f"outlets ×{f:g} in {TIP_DAYS} days + beyond the news"] = {
            "tipped": len(t), "cases": len(cases), "rate": round(len(t) / len(cases), 3) if cases else None,
            "range": wilson(len(t), len(cases)),
            "share_5d_tipped": _mean([c["ab5"] for c in t]), "share_5d_not": _mean([c["ab5"] for c in n]),
            "share_20d_tipped": _mean([c["ab20"] for c in t]), "share_20d_not": _mean([c["ab20"] for c in n]),
            "n_priced_tipped": sum(1 for c in t if c["ab20"] is not None), "n_priced_not": sum(1 for c in n if c["ab20"] is not None)}
    live = {}                                          # the live rule's own numbers, for reference (units differ)
    for T in CANDIDATES:
        for G in GROWTHS:
            k = sum(1 for c in cases if c["outlets_5d"] >= max(T, c["start"] + G) and c["beyond"])
            live[f"{T}+{G}"] = round(k / len(cases), 3) if cases else None
    by_start = {}
    for lo, hi in ((3, 5), (6, 10), (11, 25), (26, 10 ** 6)):
        cs = [c for c in cases if lo <= c["start"] <= hi]
        k = sum(1 for c in cs if c["outlets_5d"] >= 2 * c["start"] and c["beyond"])
        by_start[f"{lo}–{hi if hi < 10 ** 6 else '…'} outlets at the start"] = {
            "cases": len(cs), "doubled_and_beyond": k, "rate": round(k / len(cs), 3) if cs else None}
    beyond = [c for c in cases if c["beyond"]]
    by_year = {}
    for c in cases:
        by_year[c["day"][:4]] = by_year.get(c["day"][:4], 0) + 1
    return {"progress": progress(), "brands_done": series_done, "brands_total": _brands_total(), "last_errors": errors,
            "last_episode_errors": ep_errors, "brands_with_no_trouble_news": empty,
            "source": _source(),
            "window": ([f"{min(MC_YEARS)}-01-01", _window()[1].isoformat()] if _mc_key() else [d.isoformat() for d in _window()]),
            "episodes": len(eps), "episodes_waiting": session.query(HistEpisode).filter(HistEpisode.status == "NEW").count(),
            "cases": len(cases), "cases_by_year": dict(sorted(by_year.items())),
            "beyond_news_share": round(len(beyond) / len(cases), 3) if cases else None,
            "tip_definitions": defs, "by_start_outlets": by_start, "live_rule_units": live,
            "share_when_attention_spiked": {"5d": _mean([c["ab5"] for c in beyond]), "20d": _mean([c["ab20"] for c in beyond])},
            "share_when_no_spike": {"5d": _mean([c["ab5"] for c in cases if not c["beyond"]]),
                                    "20d": _mean([c["ab20"] for c in cases if not c["beyond"]])},
            "examples": sorted(cases, key=lambda c: -c["outlets_5d"])[:15],
            "note": ("Episodes are found mechanically (trouble coverage ≥ 3× normal), so the many stories that fizzled "
                     "are in, not only remembered crises. With MEDIACLOUD_API_KEY: Media Cloud's US national news since Jan 2023; without it, GDELT's last ~3 months. Both see far more outlets than our live feeds, so compare "
                     "relative growth, not absolute outlet numbers. share_* = mean abnormal return in % (beta-adjusted "
                     "vs the S&P 500): a tip definition is useful if tipped stories hurt the share clearly more than the "
                     "others. Research only — the live rule is not changed by this.")}
