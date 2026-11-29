"""
News history test (29 Nov 2026) — hundreds of past cases instead of waiting a year — RESEARCH ONLY
=====================================================================================================
Live, fewer than one US food trouble story a week starts spreading, so the tip rule would need until 2027 to be
tested. The past has hundreds. For every tracked brand (engine/reality.BRANDS) and YEARS, from free sources:

  1. GDELT (global news archive): trouble articles about the brand per day — "<brand>" with boycott, lawsuit, recall,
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

YEARS = (0,)                      # 0 = the rolling window GDELT's free search covers (about the last 3 months);
WINDOW_D = 85                     # GDELT DOC 2.0 only searches ~3 months back, so 2023–2025 came back empty (29 Nov 2026).
                                  # Older years need another archive (Media Cloud, engine/news_history docstring).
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


def fetch_series(key, year, get=_gdelt):
    """{day: trouble articles} for one brand over the window (year 0 = the rolling window GDELT covers)."""
    a, b = _window() if year == 0 else (date(year, 1, 1), date(year, 12, 31))
    data = get({"query": _query(key), "mode": "timelinevolraw", "format": "json",
                "startdatetime": a.strftime("%Y%m%d000000"), "enddatetime": b.strftime("%Y%m%d235959")})
    per = {}
    for p in ((data.get("timeline") or [{}])[0].get("data") or []):
        d = datetime.strptime(p["date"][:8], "%Y%m%d").date().isoformat()
        per[d] = per.get(d, 0) + int(p.get("value") or 0)
    return per


def episodes(series):
    """[(day, articles, normal)]: days when trouble coverage jumps, one per COOLDOWN_D days."""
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
            out.append((d, v, round(normal, 2)))
            last = d
    return out


def outlets_by_day(key, day, get=_gdelt):
    """Distinct outlets (domains) per day, cumulative, from day 0 to TIP_DAYS; start = up to the end of day 0
    (the day before counts too, as the story can begin the evening before)."""
    d0 = date.fromisoformat(day)
    a, b = d0 - timedelta(days=1), d0 + timedelta(days=TIP_DAYS)
    data = get({"query": _query(key), "mode": "artlist", "format": "json", "maxrecords": 250, "sort": "dateasc",
                "startdatetime": a.strftime("%Y%m%d000000"), "enddatetime": b.strftime("%Y%m%d235959")})
    arts = data.get("articles") or []
    seen, cum = set(), []
    for k in range(TIP_DAYS + 1):
        end = (d0 + timedelta(days=k)).strftime("%Y%m%d")
        for x in arts:
            if (x.get("seendate") or "")[:8] <= end and x.get("domain"):
                seen.add(x["domain"].lower())
        cum.append(len(seen))
    titles = [x.get("title", "")[:160] for x in arts[:5]]
    return cum, len(arts) >= 250, titles


def outcomes(key, day, cache):
    """Wikipedia attention (× normal, days 0..5) and abnormal share returns 5 / 20 trading days on."""
    from engine import reality as R
    d0 = date.fromisoformat(day)
    out = {"attention_x": None, "ab5": None, "ab20": None}
    wiki, tic = R.BRANDS[key]
    if ("v", key) not in cache:
        try:
            a, b = _window()
            cache[("v", key)] = R._pageviews(wiki, a - timedelta(days=60), b)
        except Exception:
            cache[("v", key)] = {}
    views = cache[("v", key)]
    base = [views[k] for k in views if -45 <= (date.fromisoformat(k) - d0).days <= -15]
    after = [views[k] for k in views if 0 <= (date.fromisoformat(k) - d0).days <= TIP_DAYS]
    if len(base) >= 15 and after:
        out["attention_x"] = round(max(after) / max(statistics.median(base), 50), 2)
    if tic:
        if ("p", tic) not in cache:
            try:
                n = (date.today() - _window()[0]).days + 220
                cache[("p", tic)] = R._closes(tic, n)
            except Exception:
                cache[("p", tic)] = {}
        if ("p", R.BENCH) not in cache:
            try:
                cache[("p", R.BENCH)] = R._closes(R.BENCH, (date.today() - _window()[0]).days + 220)
            except Exception:
                cache[("p", R.BENCH)] = {}
        closes, bench = cache[("p", tic)], cache[("p", R.BENCH)]
        if closes and bench:
            beta = R._beta(closes, bench, d0)
            out["ab5"] = R.abnormal_return(closes, bench, d0, 7, beta)      # ~5 trading days
            out["ab20"] = R.abnormal_return(closes, bench, d0, 28, beta)    # ~20 trading days
    return out


def _work(get=_gdelt, sleep=time.sleep, now=None):
    """One full pass, resumable: series per brand-year, then episodes, then outlets + outcomes per episode."""
    from db.database import SessionLocal
    from engine import reality as R
    session = SessionLocal()
    cache = {}
    try:
        session.query(HistSeries).filter(~HistSeries.year.in_(YEARS)).delete(synchronize_session=False)   # old empty years
        session.commit()
        have = {(b, y) for b, y, t in session.query(HistSeries.brand, HistSeries.year, HistSeries.ts)
                .filter(HistSeries.status != "ERROR").all() if y != 0 or time.time() - t < 7 * 86400}
        keys = sorted(R.BRANDS, key=lambda k: (R.BRANDS[k][1] is None, k))       # brands with a share first
        for key in keys:
            for y in YEARS:
                if (key, y) in have:
                    continue
                _state["msg"] = f"news series {key} {y}"
                session.query(HistSeries).filter(HistSeries.brand == key, HistSeries.year == y).delete()
                try:
                    ser = fetch_series(key, y, get)
                    session.add(HistSeries(brand=key, year=y, status="OK" if ser else "EMPTY", series=json.dumps(ser), ts=time.time()))
                    eps = episodes(ser)[:MAX_EPISODES_PER_YEAR]
                    old = {d for (d,) in session.query(HistEpisode.day).filter(HistEpisode.brand == key).all()}
                    for d, v, nrm in eps:
                        if d not in old:
                            session.add(HistEpisode(brand=key, day=d, articles=v, normal=nrm, status="NEW", ts=time.time()))
                except Exception as e:
                    session.add(HistSeries(brand=key, year=y, status="ERROR", error=str(e)[:200], ts=time.time()))
                    if "429" in str(e):
                        sleep(900)                      # GDELT is tired: wait 15 minutes
                session.commit()
                sleep(PAUSE_S)
        retry = [e for e in session.query(HistEpisode).filter(HistEpisode.status.in_(["NEW", "ERROR"])).order_by(HistEpisode.id).all()
                 if e.status == "NEW" or "429" in (e.error or "") or "timed out" in (e.error or "")]
        for ep in retry:
            _state["msg"] = f"episode {ep.brand} {ep.day}"
            try:
                cum, trunc, titles = outlets_by_day(ep.brand, ep.day, get)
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
            sleep(PAUSE_S)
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
        print(f"📚 news history: {_state['msg']} ({_state['calls']} GDELT requests)")


def pending(session):
    """Is there still work (brand-years not fetched, episodes not measured)?"""
    from engine import reality as R
    done = session.query(HistSeries).filter(HistSeries.status != "ERROR", HistSeries.year.in_(YEARS),
                                            HistSeries.ts >= time.time() - 7 * 86400).count()
    if done < len(R.BRANDS) * len(YEARS):
        return True
    return session.query(HistEpisode.id).filter(HistEpisode.status == "NEW").first() is not None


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
    return {"running": _state["running"], "msg": _state["msg"], "gdelt_requests": _state["calls"]}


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
    series_done = session.query(HistSeries).filter(HistSeries.status != "ERROR", HistSeries.year.in_(YEARS)).count()
    errors = [e for (e,) in session.query(HistSeries.error).filter(HistSeries.status == "ERROR").limit(3).all()]
    empty = session.query(HistSeries).filter(HistSeries.status == "EMPTY", HistSeries.year.in_(YEARS)).count()
    cases = []
    for e in eps:
        cum = json.loads(e.by_day or "[]")
        if not cum or (e.start or 0) < 3:
            continue                                   # the live rule only starts at 3 outlets too
        cases.append({"brand": e.brand, "day": e.day, "start": e.start, "outlets_5d": cum[-1], "truncated": bool(e.truncated),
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
    return {"progress": progress(), "brands_done": series_done, "brands_total": _brands_total(), "last_errors": errors, "brands_with_no_trouble_news": empty,
            "window": [d.isoformat() for d in _window()],
            "episodes": len(eps), "cases": len(cases),
            "beyond_news_share": round(len(beyond) / len(cases), 3) if cases else None,
            "tip_definitions": defs, "by_start_outlets": by_start, "live_rule_units": live,
            "share_when_attention_spiked": {"5d": _mean([c["ab5"] for c in beyond]), "20d": _mean([c["ab20"] for c in beyond])},
            "share_when_no_spike": {"5d": _mean([c["ab5"] for c in cases if not c["beyond"]]),
                                    "20d": _mean([c["ab20"] for c in cases if not c["beyond"]])},
            "examples": sorted(cases, key=lambda c: -c["outlets_5d"])[:15],
            "note": ("Episodes are found mechanically (trouble coverage ≥ 3× normal), so the many stories that fizzled "
                     "are in, not only remembered crises. GDELT sees far more outlets than our live feeds, so compare "
                     "relative growth, not absolute outlet numbers. share_* = mean abnormal return in % (beta-adjusted "
                     "vs the S&P 500): a tip definition is useful if tipped stories hurt the share clearly more than the "
                     "others. Research only — the live rule is not changed by this.")}
