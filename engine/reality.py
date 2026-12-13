"""
REALITY CHECK — does what we measure match what really happens?

Two outside measures, both free:
  • Wikipedia pageviews (English, human readers only): sudden public attention on a brand.
    Free, CC0, needs only a descriptive User-Agent.
  • Share prices (Yahoo chart API): did the brand's share fall more than the S&P 500 afterwards?

Three uses:
  1. collect()        once a day: pageviews + closing prices for every tracked brand
  2. forward log      every warning is written down WHEN it happens (no hindsight possible):
                        signal  — a story starts pushing the index for a brand
                        listed  — a story is listed for players
                        outlook — the company outlook changes level (calm / watch / pressure)
  3. report()         hit rate, false-alarm rate and lift, on past listings and on the forward log

Honest limits: pageviews also jump for good news (a launch, an ad); share prices move for many
reasons, and private brands (Chick-fil-A, Subway…) have none. Both are checks, not proof.
"""
import json
import re
import statistics
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import requests

from db.database import SessionLocal
from db.models import ForwardLog, Narrative, RealityDaily

UA = {"User-Agent": "QuantaraBot/1.0 (https://quantara-7fdc.onrender.com; food reputation research) requests"}
YAHOO_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/124.0 Safari/537.36"}
BENCH = "^GSPC"
HISTORY_DAYS = 400          # first run: about a year of history, for the false-alarm test
SPIKE_X = 2.0               # attention counts as a spike at 2× the brand's normal level
WINDOW_D = 7                # look for the spike from the day before to 7 days after the warning
DAY = 86400

# brand → (English Wikipedia article, share ticker or None for private companies)
BRANDS = {
    "mcdonald's": ("McDonald's", "MCD"), "starbucks": ("Starbucks", "SBUX"),
    "chipotle": ("Chipotle_Mexican_Grill", "CMG"), "taco bell": ("Taco_Bell", "YUM"),
    "kfc": ("KFC", "YUM"), "pizza hut": ("Pizza_Hut", "YUM"), "wendy's": ("Wendy's", "WEN"),
    "burger king": ("Burger_King", "QSR"), "popeyes": ("Popeyes", "QSR"), "domino's": ("Domino's", "DPZ"),
    "papa john's": ("Papa_John's", "PZZA"), "jack in the box": ("Jack_in_the_Box", "JACK"),
    "wingstop": ("Wingstop", "WING"), "shake shack": ("Shake_Shack", "SHAK"),
    "cracker barrel": ("Cracker_Barrel", "CBRL"), "texas roadhouse": ("Texas_Roadhouse", "TXRH"),
    "olive garden": ("Olive_Garden", "DRI"), "chili's": ("Chili's", "EAT"), "denny's": ("Denny's", "DENN"),
    "applebee's": ("Applebee's", "DIN"), "ihop": ("IHOP", "DIN"), "dutch bros": ("Dutch_Bros_Coffee", "BROS"),
    "sweetgreen": ("Sweetgreen", "SG"), "krispy kreme": ("Krispy_Kreme", "DNUT"),
    "chick-fil-a": ("Chick-fil-A", None), "subway": ("Subway_(restaurant)", None),
    "jersey mike's": ("Jersey_Mike's_Subs", None), "dunkin": ("Dunkin'", None),
    "in-n-out": ("In-N-Out_Burger", None), "panera": ("Panera_Bread", None), "five guys": ("Five_Guys", None),
    "raising cane's": ("Raising_Cane's_Chicken_Fingers", None), "sonic": ("Sonic_Drive-In", None),
    "arby's": ("Arby's", None), "dairy queen": ("Dairy_Queen", "BRK-B"),
    "coca-cola": ("Coca-Cola", "KO"), "pepsi": ("Pepsi", "PEP"), "hershey": ("The_Hershey_Company", "HSY"),
    "kraft": ("Kraft_Heinz", "KHC"), "heinz": ("Kraft_Heinz", "KHC"), "mondelez": ("Mondelez_International", "MDLZ"),
    "oreo": ("Oreo", "MDLZ"), "bud light": ("Bud_Light", "BUD"), "anheuser-busch": ("Anheuser-Busch", "BUD"),
    "monster energy": ("Monster_Energy", "MNST"), "beyond meat": ("Beyond_Meat", "BYND"),
    "walmart": ("Walmart", "WMT"), "costco": ("Costco", "COST"), "target": ("Target_Corporation", "TGT"),
    "kroger": ("Kroger", "KR"), "albertsons": ("Albertsons", "ACI"), "trader joe's": ("Trader_Joe's", None),
    "whole foods": ("Whole_Foods_Market", None), "aldi": ("Aldi", None), "doordash": ("DoorDash", "DASH"),
    "instacart": ("Instacart", "CART"), "nestlé": ("Nestlé", "NSRGY"),
}
# 23 Nov 2026: more food & drink brands (engine/consumer.py)
from engine.consumer import WIDE_BRANDS as _WB, WIDE_ALIASES as _WA
BRANDS.update({k: (wiki, tic) for k, (_sec, wiki, tic) in _WB.items() if k not in BRANDS})
ALIASES = {"mcdonalds": "mcdonald's", "dominos": "domino's", "dunkin'": "dunkin", "coke": "coca-cola", "nestle": "nestlé",
           "kellogg's": None, "kraft heinz": "kraft"}
ALIASES.update({k: v for k, v in _WA.items() if k not in ALIASES})

_lock = threading.Lock()
_state = {"running": False, "last": 0.0, "msg": "not run yet"}


def brand_key(name):
    """'McDonald’s' → "mcdonald's" if we track it, else None."""
    if not name:
        return None
    k = name.lower().replace("’", "'").strip()
    k = ALIASES.get(k, k)
    return k if k in BRANDS else None


# ─────────────────────────────────────────────
# 1. COLLECT (once a day, in the background)
# ─────────────────────────────────────────────
def _pageviews(article, start, end):
    url = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/"
           f"{quote(article, safe='')}/daily/{start:%Y%m%d}00/{end:%Y%m%d}00")
    r = requests.get(url, headers=UA, timeout=30)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return {f"{i['timestamp'][:4]}-{i['timestamp'][4:6]}-{i['timestamp'][6:8]}": int(i["views"])
            for i in r.json().get("items", [])}


def _closes(ticker, days):
    p2 = int(time.time()) + DAY
    p1 = p2 - (days + 5) * DAY
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     params={"period1": p1, "period2": p2, "interval": "1d"}, headers=YAHOO_UA, timeout=30)
    r.raise_for_status()
    res = (r.json().get("chart") or {}).get("result") or []
    if not res:
        return {}
    ts = res[0].get("timestamp") or []
    ind = res[0].get("indicators") or {}
    cl = (ind.get("adjclose") or [{}])[0].get("adjclose") or (ind.get("quote") or [{}])[0].get("close") or []
    return {datetime.fromtimestamp(t, timezone.utc).date().isoformat(): float(c) for t, c in zip(ts, cl) if c}


def _store(session, key, values, field):
    if not values:
        return 0
    have = {r.day: r for r in session.query(RealityDaily).filter(RealityDaily.brand == key,
                                                                 RealityDaily.day.in_(list(values))).all()}
    for d, v in values.items():
        row = have.get(d)
        if row is None:
            row = RealityDaily(brand=key, day=d)
            session.add(row)
        setattr(row, field, v)
    session.commit()
    return len(values)


def collect(force=False):
    """Fetch pageviews and prices. Full year on the first run, last two weeks afterwards."""
    with _lock:
        if _state["running"] or (not force and time.time() - _state["last"] < 20 * 3600):
            return False
        _state["running"] = True
    session = SessionLocal()
    ok_w = ok_p = 0
    errs = []
    try:
        today = date.today()
        for key, (article, ticker) in BRANDS.items():
            try:
                n = session.query(RealityDaily).filter(RealityDaily.brand == key, RealityDaily.views.isnot(None)).count()
                start = today - timedelta(days=HISTORY_DAYS if n < 300 else 14)
                ok_w += bool(_store(session, key, _pageviews(article, start, today - timedelta(days=1)), "views"))
            except Exception as e:
                session.rollback()
                errs.append(f"{key}: {str(e)[:60]}")
            time.sleep(0.3)                               # one request at a time, gently
        for ticker in sorted({t for _, t in BRANDS.values() if t} | {BENCH}):
            try:
                n = session.query(RealityDaily).filter(RealityDaily.brand == "$" + ticker).count()
                ok_p += bool(_store(session, "$" + ticker, _closes(ticker, HISTORY_DAYS if n < 200 else 30), "close"))
            except Exception as e:
                session.rollback()
                errs.append(f"{ticker}: {str(e)[:60]}")
            time.sleep(0.5)
        _state["msg"] = (f"{datetime.now(timezone.utc):%d %b %H:%M} UTC · pageviews for {ok_w}/{len(BRANDS)} brands, "
                         f"prices for {ok_p} shares" + (f" · {len(errs)} errors (e.g. {errs[0]})" if errs else ""))
        print(f"🔬 reality check: {_state['msg']}")
        _state["last"] = time.time()
    finally:
        _state["running"] = False
        session.close()
    return True


def collect_in_background(force=False):
    if _state["running"] or (not force and time.time() - _state["last"] < 20 * 3600):
        return
    threading.Thread(target=collect, kwargs={"force": force}, daemon=True).start()


# ─────────────────────────────────────────────
# 2. FORWARD LOG (written at the moment of the warning)
# ─────────────────────────────────────────────
# One warning per brand per week: a story's ID can change between readings, and two stories about the
# same brand in the same week share one attention window, so counting both would count one outcome twice.
DEDUPE_D = 7
BASELINE_OUTLETS = 5
# The outlook only "changes level" once it is clearly past a line (calm < 35 · watch 35–60 · pressure > 60):
# moving up needs +MARGIN over the line, moving down −MARGIN under it. Hovering at 35 is not a change.
MARGIN = 3.0


def _features(r):
    """What we knew about the story when the warning was made (test features, judged by the track record)."""
    f = {k: r.get(k) for k in ("voices", "concentration", "platforms", "comment_complaints") if r.get(k) is not None}
    return json.dumps(f) if f else None


def sticky_label(prev, value):
    """The outlook level, with a buffer around the lines so it doesn't flip every reading."""
    if value is None:
        return prev
    order = ["calm", "watch", "pressure building"]
    raw = "calm" if value < 35 else "watch" if value <= 60 else "pressure building"
    if prev not in order or raw == prev:
        return raw
    if order.index(raw) > order.index(prev):          # going up
        need = 35 + MARGIN if raw == "watch" else 60 + MARGIN
        return raw if value >= need else prev
    need = 35 - MARGIN if raw == "calm" else 60 - MARGIN  # going down
    return raw if value < need else prev


def _norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()[:80]


def _dup_key(brand, title):
    return brand or ("t:" + _norm_title(title))


def log_signals(session, rows, fri, outlook, label):
    """Called with the index rows each reading. A story that starts pushing the index for a tracked
    brand is logged once per brand per week ('signal'). An outlook level change is logged once ('outlook')."""
    try:
        from engine.everyday import brand_in
        now = time.time()

        try:                                    # the week starts fresh when the rules restart
            from engine.attention import method_start
            fresh_from = max(now - DEDUPE_D * DAY, method_start(session))
        except Exception:
            fresh_from = now - DEDUPE_D * DAY

        def recent(kind):
            return {_dup_key(b, t) for (b, t) in session.query(ForwardLog.brand, ForwardLog.title)
                    .filter(ForwardLog.kind == kind, ForwardLog.ts >= fresh_from).all()}

        known = recent("signal")
        for r in rows:
            if (r.get("weighted") or 0) <= 0:
                continue
            b = brand_key(r.get("company")) or brand_key(brand_in([r.get("title") or ""]))
            k = _dup_key(b, r.get("title"))
            if k in known:
                continue
            known.add(k)
            session.add(ForwardLog(ts=now, kind="signal", brand=b, sid=r.get("sid"), title=(r.get("title") or "")[:300],
                                   fri=fri, outlook=outlook, label=label, weight=r.get("weighted"), tone=r.get("tone"),
                                   features=_features(r)))
        # 'spread': a counting story is spreading (R ≥ 1.3, 3+ new articles in 24 h) — once per brand per week,
        # so later we can see whether spreading stories really hit brands more often than the rest
        spread_known = recent("spread")
        for r in rows:
            sr = r.get("spread_r") or {}
            if (r.get("weighted") or 0) > 0 and sr.get("label") == "spreading":
                b = brand_key(r.get("company")) or brand_key(brand_in([r.get("title") or ""]))
                k = _dup_key(b, r.get("title"))
                if k in spread_known:
                    continue
                spread_known.add(k)
                session.add(ForwardLog(ts=now, kind="spread", brand=b, sid=r.get("sid"), title=(r.get("title") or "")[:300],
                                       fri=fri, outlook=outlook, label=f"R {sr.get('r')}", weight=r.get("weighted"),
                                       tone=r.get("tone"), features=_features(r)))
        # 'baseline': the naive rule our warnings must beat — a tracked brand in BASELINE_OUTLETS+ outlets in this
        # reading (all its stories together), no gate, no score, no AI. Same checks, same one-per-brand-per-week.
        per_brand = {}
        for r in rows:
            b = brand_key(r.get("company")) or brand_key(brand_in([r.get("title") or ""]))
            if b:
                agg = per_brand.setdefault(b, {"outlets": 0, "title": r.get("title"), "best": 0})
                agg["outlets"] += r.get("outlets") or 0
                if (r.get("outlets") or 0) > agg["best"]:
                    agg["best"], agg["title"] = r.get("outlets") or 0, r.get("title")
        base_known = recent("baseline")
        for b, agg in per_brand.items():
            if agg["outlets"] >= BASELINE_OUTLETS and _dup_key(b, agg["title"]) not in base_known:
                base_known.add(_dup_key(b, agg["title"]))
                session.add(ForwardLog(ts=now, kind="baseline", brand=b, title=(agg["title"] or "")[:300],
                                       label=f"{agg['outlets']} outlets", fri=fri))
        last = (session.query(ForwardLog).filter(ForwardLog.kind == "outlook").order_by(ForwardLog.ts.desc()).first())
        lvl = sticky_label(last.label if last else None, outlook) if outlook is not None else label
        if lvl and (last is None or last.label != lvl):
            session.add(ForwardLog(ts=now, kind="outlook", fri=fri, outlook=outlook, label=lvl,
                                   title=f"outlook {'starts at' if last is None else 'moves to'} {lvl}"))
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"⚠️ forward log error: {e}")


def log_listed(session, sid, title, company):
    """Adds the entry to the caller's session; the caller commits (with the listing itself)."""
    try:
        from engine.everyday import brand_in
        b = brand_key(company) or brand_key(brand_in([title or ""]))
        session.add(ForwardLog(ts=time.time(), kind="listed", brand=b, sid=sid, title=(title or "")[:300]))
    except Exception as e:
        print(f"⚠️ forward log error: {e}")


# ─────────────────────────────────────────────
# 3. WHAT FOLLOWED
# ─────────────────────────────────────────────
def _series(session, key, field):
    rows = session.query(RealityDaily.day, getattr(RealityDaily, field)).filter(RealityDaily.brand == key).all()
    return {d: v for d, v in rows if v is not None}


def _d(s):
    return date.fromisoformat(s)


def attention(views, day0):
    """(ratio, peak_day) — highest pageviews from the day before to WINDOW_D days after day0, against the
    brand's normal level (median of days -45…-15). None if there is not enough data yet."""
    base = [views[k] for k in views if -45 <= (_d(k) - day0).days <= -15]
    after = [(views[k], k) for k in views if -1 <= (_d(k) - day0).days <= WINDOW_D]
    if len(base) < 15 or len(after) < WINDOW_D:
        return None, None
    normal = max(statistics.median(base), 50)
    peak, pday = max(after)
    return round(peak / normal, 2), pday


def _close_on(closes, day):
    ks = sorted(k for k in closes if _d(k) <= day)
    return closes[ks[-1]] if ks else None


def excess_return(closes, bench, day0, days):
    """Share return minus S&P 500 return from day0 to day0+days, in %. None if not there yet."""
    end = day0 + timedelta(days=days)
    if not closes or end > date.today() - timedelta(days=1):
        return None
    a0, a1, b0, b1 = _close_on(closes, day0), _close_on(closes, end), _close_on(bench, day0), _close_on(bench, end)
    if None in (a0, a1, b0, b1):
        return None
    return round(100 * ((a1 / a0) - (b1 / b0)), 2)


BETA_WINDOW = (150, 30)      # beta from daily returns 150…30 days before the warning (before any story effect)
BETA_MIN_DAYS = 60


def _beta(closes, bench, day0):
    """How strongly the share normally moves with the S&P 500 (slope of daily returns), or None."""
    lo, hi = day0 - timedelta(days=BETA_WINDOW[0]), day0 - timedelta(days=BETA_WINDOW[1])
    days = sorted(k for k in closes if k in bench and lo <= _d(k) <= hi)
    xs, ys = [], []
    for a, b in zip(days, days[1:]):
        if closes[a] and bench[a]:
            ys.append(closes[b] / closes[a] - 1)
            xs.append(bench[b] / bench[a] - 1)
    if len(xs) < BETA_MIN_DAYS:
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    vx = sum((x - mx) ** 2 for x in xs)
    return None if vx <= 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx


def abnormal_return(closes, bench, day0, days, beta=None):
    """Event-study style: the share's return minus what the market move explains for THIS share
    (beta × S&P 500 return), day0 → day0+days, in %. None if not there yet or no beta."""
    end = day0 + timedelta(days=days)
    if not closes or end > date.today() - timedelta(days=1):
        return None
    beta = _beta(closes, bench, day0) if beta is None else beta
    a0, a1, b0, b1 = _close_on(closes, day0), _close_on(closes, end), _close_on(bench, day0), _close_on(bench, end)
    if beta is None or None in (a0, a1, b0, b1):
        return None
    return round(100 * ((a1 / a0 - 1) - beta * (b1 / b0 - 1)), 2)


def outcome(session, brand, ts, cache):
    if brand not in BRANDS:
        return None
    day0 = datetime.fromtimestamp(ts, timezone.utc).date()
    if brand not in cache:
        t = BRANDS[brand][1]
        cache[brand] = (_series(session, brand, "views"), _series(session, "$" + t, "close") if t else {})
    if "$bench" not in cache:
        cache["$bench"] = _series(session, "$" + BENCH, "close")
    views, closes = cache[brand]
    x, pday = attention(views, day0)
    beta = _beta(closes, cache["$bench"], day0) if closes else None
    return {"attention_x": x, "spike": None if x is None else x >= SPIKE_X, "peak_day": pday,
            "excess_30d": excess_return(closes, cache["$bench"], day0, 30),
            "excess_90d": excess_return(closes, cache["$bench"], day0, 90),
            "beta": None if beta is None else round(beta, 2),
            "abnormal_5d": abnormal_return(closes, cache["$bench"], day0, 5, beta),     # event-study window: read in a week
            "abnormal_30d": abnormal_return(closes, cache["$bench"], day0, 30, beta),
            "abnormal_90d": abnormal_return(closes, cache["$bench"], day0, 90, beta), "listed_day": day0.isoformat(),
            **_money_outcomes(session, brand, day0, cache)}


def _money_outcomes(session, brand, day0, cache):
    """Outcomes closer to money (engine/outcomes.py): brand search, app rating drop, revenue slowdown."""
    try:
        from db.models import AppDaily, RevenueQuarter, SearchDaily
        from engine import outcomes as O
        if "$s:" + brand not in cache:
            cache["$s:" + brand] = {d: v for d, v in session.query(SearchDaily.day, SearchDaily.value)
                                    .filter(SearchDaily.brand == brand).all() if v is not None}
            cache["$a:" + brand] = {d: (n, a) for d, n, a in session.query(AppDaily.day, AppDaily.n, AppDaily.avg)
                                    .filter(AppDaily.brand == brand).all()}
            cache["$r:" + brand] = sorted((e, y) for e, y in session.query(RevenueQuarter.end, RevenueQuarter.yoy)
                                          .filter(RevenueQuarter.brand == brand).all() if y is not None)
        sx = O.search_x(cache["$s:" + brand], day0) if cache["$s:" + brand] else None
        return {"search_x": sx, "search_jump": None if sx is None else sx >= 1.5,
                "app_drop": O.app_drop(cache["$a:" + brand], day0) if cache["$a:" + brand] else None,
                "revenue_slowdown": O.revenue_slowdown(cache["$r:" + brand], day0) if cache["$r:" + brand] else None}
    except Exception:
        return {}


# ─────────────────────────────────────────────
# 4. REPORT — hit rate, false alarms, lift
# ─────────────────────────────────────────────
def _rate(xs):
    xs = [x for x in xs if x is not None]
    return (round(100 * sum(xs) / len(xs), 1), len(xs)) if xs else (None, 0)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return (round(sum(xs) / len(xs), 2), len(xs)) if xs else (None, 0)


def wilson(k, n, z=1.96):
    """95% range for a hit rate of k out of n (Wilson score interval), in %; (None, None) when n = 0."""
    if not n:
        return None, None
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / den
    return round(100 * max(0.0, mid - half), 1), round(100 * min(1.0, mid + half), 1)


def mean_range(xs, z=1.96):
    """95% range for an average (normal approximation), or (None, None) with fewer than 3 values."""
    xs = [x for x in xs if x is not None]
    if len(xs) < 3:
        return None, None
    m = sum(xs) / len(xs)
    sd = (sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) ** 0.5
    h = z * sd / len(xs) ** 0.5
    return round(m - h, 2), round(m + h, 2)


def needed(base_pct, lift=3.0):
    """Checked warnings needed to show a hit rate LIFT× the ordinary-day rate (95% confidence, 80% power)."""
    if not base_pct:
        return None
    p0 = base_pct / 100
    p1 = min(0.95, p0 * lift)
    if p1 <= p0:
        return None
    n = ((1.96 * (p0 * (1 - p0)) ** 0.5 + 0.84 * (p1 * (1 - p1)) ** 0.5) / (p1 - p0)) ** 2
    return int(n + 0.999)


_cache = {"ts": 0.0, "data": None}


def report(session, max_age=600):
    """Cached for 10 minutes — the calculation is heavy for a small server."""
    if _cache["data"] is not None and time.time() - _cache["ts"] < max_age:
        return _cache["data"]
    _cache["data"], _cache["ts"] = _report(session), time.time()
    return _cache["data"]


def _counts_today(title, sid=None, checked=None):
    """Would today's rules count this warning? The word gate, and (13 Dec 2026) the AI's meaning check where it read the
    story — so a gold-bar or food-bank headline logged before the check is left out of every test too."""
    if sid and checked and checked.get(str(sid)[:16]) is False:
        return False
    try:
        from engine.everyday import index_gate
        return index_gate(title or "")[0]
    except Exception:
        return True


def _checked(session):
    """{sid: ok} from the AI's current food & drink check."""
    try:
        from engine.story_articles import FoodCheck, FT_V, _tables
        _tables(session)
        return {sid: bool(ok) for sid, ok in session.query(FoodCheck.sid, FoodCheck.ok).filter(FoodCheck.v == FT_V).all()}
    except Exception:
        session.rollback()
        return {}


def _report(session):
    from engine.everyday import brand_in
    cache = {"$bench": _series(session, "$" + BENCH, "close")}

    # A) past listings (stories players could bet on), matched to a tracked brand
    # Warnings whose headline today's rules would not count (jokes, obituaries, investor pieces…)
    # are left out of every test, so a rule fixed later also cleans the record.
    left_out = {"past": 0, "forward": 0}
    past = []
    for n in session.query(Narrative).filter(Narrative.status.in_(["LISTED", "CLOSED"])).all():
        snap = {}
        try:
            snap = json.loads(n.snapshot or "{}")
        except Exception:
            pass
        b = brand_key((snap.get("bet") or {}).get("company")) or brand_key(brand_in([n.title or ""]))
        if not b:
            continue
        if not _counts_today(n.title):
            left_out["past"] += 1
            continue
        o = outcome(session, b, n.first_seen or n.listed_at, cache)
        if o:
            past.append({"sid": n.sid, "brand": b, "title": n.title, "arena": n.arena or "food", **o})

    # B) controls: the same brands on ordinary days (every 7th day, nowhere near a warning)
    warn_days = {}
    for p in past:
        warn_days.setdefault(p["brand"], []).append(_d(p["listed_day"]))
    for f in session.query(ForwardLog).filter(ForwardLog.brand.isnot(None)).all():
        warn_days.setdefault(f.brand, []).append(datetime.fromtimestamp(f.ts, timezone.utc).date())
    controls = []
    for b in BRANDS:
        if b not in cache:
            t = BRANDS[b][1]
            cache[b] = (_series(session, b, "views"), _series(session, "$" + t, "close") if t else {})
        views, closes = cache[b]
        if not views:
            continue
        days = sorted(_d(k) for k in views)
        d = days[0] + timedelta(days=50)
        while d <= date.today() - timedelta(days=WINDOW_D + 2):
            if all(abs((d - w).days) > 14 for w in warn_days.get(b, [])):
                x, _ = attention(views, d)
                if x is not None:
                    controls.append({"brand": b, "attention_x": x, "spike": x >= SPIKE_X,
                                     "excess_30d": excess_return(closes, cache.get("$bench", {}), d, 30),
                                     "abnormal_5d": abnormal_return(closes, cache.get("$bench", {}), d, 5),
                                     "abnormal_30d": abnormal_return(closes, cache.get("$bench", {}), d, 30)})
            d += timedelta(days=7)

    # C) recall: big attention jumps (≥3× normal) since our first listing — did we warn first?
    first = min((_d(p["listed_day"]) for p in past), default=None)
    big = []
    if first:
        for b in BRANDS:
            views = cache.get(b, ({}, {}))[0]
            for k in sorted(views):
                d = _d(k)
                if d < first:
                    continue
                base = [views[j] for j in views if -45 <= (_d(j) - d).days <= -15]
                if len(base) < 15:
                    continue
                if views[k] >= 3 * max(statistics.median(base), 50):
                    if not big or big[-1]["brand"] != b or (d - _d(big[-1]["day"])).days > 14:
                        warned = any(-7 <= (d - w).days <= 2 for w in warn_days.get(b, []))
                        big.append({"brand": b, "day": k, "x": round(views[k] / max(statistics.median(base), 50), 1),
                                    "warned": warned})

    hit, n_hit = _rate([p["spike"] for p in past])
    base_rate, n_ctl = _rate([c["spike"] for c in controls])
    ex_w, n_ex_w = _mean([p["excess_30d"] for p in past])
    ex_c, n_ex_c = _mean([c["excess_30d"] for c in controls])
    ab_w, n_ab_w = _mean([p.get("abnormal_30d") for p in past])
    ab_c, n_ab_c = _mean([c.get("abnormal_30d") for c in controls])
    ab5_w, n_ab5_w = _mean([p.get("abnormal_5d") for p in past])
    ab5_c, n_ab5_c = _mean([c.get("abnormal_5d") for c in controls])

    # D) forward log, with results where enough time has passed
    fwd = []
    test_cards = set()
    try:
        from db.models import Spot
        from engine.story_comments import is_moderator
        by_card = {}
        for sp in session.query(Spot).all():
            by_card.setdefault(sp.card_sid, []).append(sp.user_id)
        test_cards = {c for c, us in by_card.items() if all(is_moderator(u) for u in us)}
    except Exception:
        pass
    # repeats written before 21 Nov (same brand again within a week; outlook flapping at a line)
    # are replayed with today's rules and left out, so the old log is judged like the new one
    try:                                       # warnings made under earlier rules are kept apart
        from engine.attention import method_start
        rules_since = method_start(session)
    except Exception:
        rules_since = 0.0
    repeat_ids, kept_at, lvl = set(), {}, None
    for f in session.query(ForwardLog).order_by(ForwardLog.ts).all():
        if f.kind in ("signal", "spread", "listed", "narrative", "baseline", "attention"):
            k = (f.kind, _dup_key(f.brand, f.title))
            if k in kept_at and kept_at[k] < rules_since <= f.ts:
                kept_at.pop(k)                 # a warning under the old rules doesn't block one under the new
            if k in kept_at and f.ts - kept_at[k] < DEDUPE_D * DAY:
                repeat_ids.add(f.id)
            else:
                kept_at[k] = f.ts
        elif f.kind == "outlook":
            new_lvl = sticky_label(lvl, f.outlook) if f.outlook is not None else f.label
            if new_lvl == lvl:
                repeat_ids.add(f.id)
            lvl = new_lvl
    left_out["repeats"] = 0
    left_out["previous"] = 0
    checked = _checked(session)
    for f in session.query(ForwardLog).order_by(ForwardLog.ts.desc()).limit(2000).all():
        if f.kind == "spot" and f.sid in test_cards:
            continue
        if f.id in repeat_ids:
            left_out["repeats"] += 1
            continue
        if f.kind in ("signal", "spread", "listed", "narrative") and f.title and not _counts_today(f.title, f.sid, checked):
            left_out["forward"] += 1
            continue
        o = outcome(session, f.brand, f.ts, cache) if f.brand else None
        prev = f.ts < rules_since
        if prev:
            left_out["previous"] += 1
        fwd.append({"ts": f.ts, "kind": f.kind, "brand": f.brand, "title": f.title, "label": f.label,
                    "fri": f.fri, "weight": f.weight, "result": o, "previous": prev, "tone": f.tone,
                    "features": json.loads(f.features) if f.features else {}})
    total = session.query(ForwardLog).count() - sum(1 for f in session.query(ForwardLog.sid).filter(ForwardLog.kind == "spot").all()
                                                    if f[0] in test_cards)
    total = max(0, total - left_out["forward"] - len(repeat_ids) - left_out["previous"])
    since = session.query(ForwardLog.ts).order_by(ForwardLog.ts).first()

    kinds = {}
    for f in fwd:
        if f.get("previous"):
            continue
        k = kinds.setdefault(f["kind"], {"entries": 0, "checked": 0, "spikes": 0, "ex30": [], "ab30": [], "ab5": [],
                                         "sj": [], "ad": [], "rv": []})
        k["entries"] += 1
        o = f.get("result") or {}
        if o.get("spike") is not None:
            k["checked"] += 1
            k["spikes"] += 1 if o["spike"] else 0
        if o.get("excess_30d") is not None:
            k["ex30"].append(o["excess_30d"])
        if o.get("abnormal_30d") is not None:
            k["ab30"].append(o["abnormal_30d"])
        if o.get("abnormal_5d") is not None:
            k["ab5"].append(o["abnormal_5d"])
        for key, col in (("search_jump", "sj"), ("app_drop", "ad"), ("revenue_slowdown", "rv")):
            if o.get(key) is not None:
                k[col].append(bool(o[key]))
    # tone split (test): story warnings with a clearly negative headline vs the rest
    from engine.tone import NEGATIVE
    tone_split = {}
    for f in fwd:
        if f.get("previous") or f["kind"] not in ("signal", "spread") or f.get("tone") is None:
            continue
        g = tone_split.setdefault("negative" if f["tone"] <= NEGATIVE else "other", {"entries": 0, "checked": 0, "spikes": 0})
        g["entries"] += 1
        o = f.get("result") or {}
        if o.get("spike") is not None:
            g["checked"] += 1
            g["spikes"] += 1 if o["spike"] else 0
    for g in tone_split.values():
        g["spike_rate"] = round(100 * g["spikes"] / g["checked"], 1) if g["checked"] else None
        g["range"] = wilson(g["spikes"], g["checked"])
    # feature splits (test): do warnings with many independent voices / several platforms hit more often?
    from engine.voices import BROAD_AUTHORS, CONCENTRATED
    feature_splits = {"voices": {}, "platforms": {}, "comments": {}}
    for f in fwd:
        if f.get("previous") or f["kind"] not in ("signal", "spread"):
            continue
        ft = f.get("features") or {}
        groups = []
        if ft.get("voices") is not None:
            broad = ft["voices"] >= BROAD_AUTHORS and (ft.get("concentration") or 0) < CONCENTRATED
            groups.append(("voices", "broad" if broad else "narrow"))
        if ft.get("platforms") is not None:
            groups.append(("platforms", "several" if ft["platforms"] >= 2 else "news only"))
        if ft.get("comment_complaints") is not None:
            groups.append(("comments", "angry" if ft["comment_complaints"] >= 0.3 else "calm"))
        o = f.get("result") or {}
        for name, bucket in groups:
            g = feature_splits[name].setdefault(bucket, {"entries": 0, "checked": 0, "spikes": 0})
            g["entries"] += 1
            if o.get("spike") is not None:
                g["checked"] += 1
                g["spikes"] += 1 if o["spike"] else 0
    for split in feature_splits.values():
        for g in split.values():
            g["spike_rate"] = round(100 * g["spikes"] / g["checked"], 1) if g["checked"] else None
            g["range"] = wilson(g["spikes"], g["checked"])
    by_kind = {k: {"entries": v["entries"], "checked": v["checked"],
                   "spike_rate": round(100 * v["spikes"] / v["checked"], 1) if v["checked"] else None,
                   "excess_30d": round(sum(v["ex30"]) / len(v["ex30"]), 2) if v["ex30"] else None,
                   "range": wilson(v["spikes"], v["checked"]),
                   "abnormal_30d": round(sum(v["ab30"]) / len(v["ab30"]), 2) if v["ab30"] else None,
                   "n_abnormal": len(v["ab30"]), "abnormal_range": mean_range(v["ab30"]),
                   "abnormal_5d": round(sum(v["ab5"]) / len(v["ab5"]), 2) if v["ab5"] else None,
                   "n_abnormal_5d": len(v["ab5"]), "abnormal_5d_range": mean_range(v["ab5"]),
                   "money": {name: {"rate": round(100 * sum(xs) / len(xs), 1), "n": len(xs)} if xs else None
                             for name, xs in (("search_jump", v["sj"]), ("app_drop", v["ad"]),
                                              ("revenue_slowdown", v["rv"]))}}
               for k, v in kinds.items()}
    return {
        "collector": _state["msg"],
        "rules": {"spike": f"pageviews ≥ {SPIKE_X:g}× the brand's normal level, from the day before to "
                           f"{WINDOW_D} days after", "normal": "median of days −45…−15"},
        "past_test": {
            "warnings": n_hit, "hit_rate": hit, "controls": n_ctl, "base_rate": base_rate,
            "hit_range": wilson(sum(1 for p in past if p.get("spike")), n_hit),
            "base_range": wilson(sum(1 for c in controls if c.get("spike")), n_ctl),
            "needed": needed(base_rate),
            "abnormal_30d_after_warning": ab_w, "n_abnormal_warning": n_ab_w,
            "abnormal_30d_range": mean_range([p.get("abnormal_30d") for p in past]),
            "abnormal_30d_ordinary_days": ab_c, "n_abnormal_ordinary": n_ab_c,
            "abnormal_5d_after_warning": ab5_w, "n_abnormal_5d_warning": n_ab5_w,
            "abnormal_5d_ordinary_days": ab5_c, "n_abnormal_5d_ordinary": n_ab5_c,
            "lift": round(hit / base_rate, 1) if hit is not None and base_rate else None,
            "excess_30d_after_warning": ex_w, "n_excess_warning": n_ex_w,
            "excess_30d_ordinary_days": ex_c, "n_excess_ordinary": n_ex_c,
            "big_jumps": len(big), "big_jumps_warned": sum(1 for x in big if x["warned"]),
            "missed": [x for x in big if not x["warned"]][-12:],
            "cases": sorted(past, key=lambda p: p["listed_day"], reverse=True)[:40],
        },
        "forward": {"since": max(since[0], rules_since) if since else None, "rules_since": rules_since, "needed": needed(base_rate), "entries": total, "latest": fwd[:60], "by_kind": by_kind},
        "left_out": left_out,
        "tone_split": tone_split,
        "feature_splits": feature_splits,
    }
