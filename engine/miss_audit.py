"""
What did we miss? — checking BACKWARDS from real damage (29 Nov 2026) — RECORDED ONLY
=========================================================================================
Word lists and brand lists can never be complete. So instead of trusting them, we start from the damage and look
back: for every brand with a real-world shock, did we have a story about it before (or at least when) it happened?
Every miss shows a gap (a word, a brand, a source); the share of misses is our miss rate — the number an insurer
will ask for.

Shocks, from data we already store every day (engine/reality.py, all free):
  attention  Wikipedia pageviews ≥ ATTN_X × the brand's normal level (median of days -45…-15), with real volume
  price      the share fell ≥ PRICE_DROP % more than the market explains (beta-adjusted, over 3 trading days)
             — the event-study measure used for the loss history
Honest limits: pageviews also jump for good news (a launch, a Super Bowl ad), and shares move for many reasons
(earnings, analysts). So a "miss" is a candidate gap, not proof — the headlines found for it show which it is.

Seen?  We look for the brand in everything we read: stories (listed or not), narrative readings, Bluesky discovery.
  ahead  first story ≥ 1 day before the shock          (what we want)
  same   first story from 1 day before to 1 day after  (we saw it, but not early)
  missed nothing in the 7 days before to 1 day after
For recent misses the server searches Google News once for the brand, so the moderator sees what happened.
"""
import json
import statistics
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

RUN_EVERY_H = 20
LOOKBACK_D = 60
ATTN_X = 3.0
ATTN_MIN_VIEWS = 3000
PRICE_DROP = 5.0
PRICE_DAYS = 3
SEEN_BEFORE_D = 7
MERGE_D = 7
NEWS_FOR_D = 10            # look up headlines for misses in the last N days (Google News only goes back a little)
NEWS_PER_RUN = 6


class MissEvent(Base):
    __tablename__ = "miss_events"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    brand     = Column(String(40), nullable=False, index=True)
    day       = Column(String(10), nullable=False, index=True)
    kind      = Column(String(10), nullable=False)          # attention | price
    size      = Column(Float, nullable=True)                # × normal views, or % abnormal fall
    seen      = Column(String(8), nullable=True)            # ahead | same | missed
    lead_days = Column(Float, nullable=True)                # how many days before the shock our first story was
    our_title = Column(String(240), nullable=True)
    headlines = Column(Text, nullable=True)                 # JSON: what the news said (for misses)
    ts        = Column(Float, nullable=False)


_state = {"last": 0.0}


def _d(s):
    return date.fromisoformat(s)


def shocks(views, closes, bench, since):
    """[(day, kind, size)] for one brand since `since` (date)."""
    from engine.reality import _beta
    out = []
    days = sorted(views)
    for k in days:
        d = _d(k)
        if d < since:
            continue
        base = [views[x] for x in days if -45 <= (_d(x) - d).days <= -15]
        if len(base) < 15:
            continue
        normal = max(statistics.median(base), 50)
        if views[k] >= ATTN_X * normal and views[k] >= ATTN_MIN_VIEWS:
            out.append((k, "attention", round(views[k] / normal, 1)))
    if closes and bench:
        cds = sorted(c for c in closes if c in bench)
        for i in range(1, len(cds) - PRICE_DAYS + 1):
            d0 = _d(cds[i - 1])
            if _d(cds[i]) < since:
                continue
            beta = _beta(closes, bench, d0)
            if beta is None:
                continue
            a0, a1 = closes[cds[i - 1]], closes[cds[i - 1 + PRICE_DAYS]]
            b0, b1 = bench[cds[i - 1]], bench[cds[i - 1 + PRICE_DAYS]]
            ab = 100 * ((a1 / a0 - 1) - beta * (b1 / b0 - 1))
            if ab <= -PRICE_DROP:
                out.append((cds[i], "price", round(ab, 1)))
    out.sort()
    merged, last = [], {}
    for day, kind, size in out:                              # one shock per brand and kind per week
        if kind in last and (_d(day) - _d(last[kind])).days < MERGE_D:
            continue
        last[kind] = day
        merged.append((day, kind, size))
    return merged


def _mentions(session, since_ts):
    """[(ts, title, brand-or-None)] of everything we read since since_ts: listed/watched stories, every story that
    pushed the index (forward log), narrative readings, attention items (videos, ridicule)."""
    from db.models import AttentionItem, ForwardLog, Narrative
    out = [(t, ti, None) for t, ti in session.query(Narrative.first_seen, Narrative.title)
           .filter(Narrative.first_seen >= since_ts).all() if t and ti]
    out += [(t, ti, br) for t, ti, br in session.query(ForwardLog.ts, ForwardLog.title, ForwardLog.brand)
            .filter(ForwardLog.ts >= since_ts, ForwardLog.kind != "outlook").all() if t]
    out += [(t, ti, br) for t, ti, br in session.query(AttentionItem.ts, AttentionItem.title, AttentionItem.brand)
            .filter(AttentionItem.ts >= since_ts).all() if t]
    try:
        from engine.beliefs import BeliefLink
        out += [(t, ti, br) for t, ti, br in session.query(BeliefLink.ts, BeliefLink.title, BeliefLink.brand)
                .filter(BeliefLink.ts >= since_ts).all() if t]
    except Exception:
        pass
    return out


def _names(key):
    from engine.reality import ALIASES, BRANDS
    names = {key, BRANDS[key][0].replace("_", " ").split(" (")[0].lower()}
    names |= {a for a, v in ALIASES.items() if v == key}
    return {n.replace("’", "'") for n in names if n and len(n) >= 3}


def seen(mentions, key, day):
    """('ahead'|'same'|'missed', lead days, our first title)."""
    names = _names(key)
    d0 = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
    hits = []
    for ts, title, br in mentions:
        if not (d0 - SEEN_BEFORE_D * 86400 <= ts <= d0 + 86400):
            continue
        low = (title or "").lower().replace("’", "'")
        if (br and br.lower().replace("’", "'") in names) or any(n in low for n in names):
            hits.append((ts, title))
    if not hits:
        return "missed", None, None
    ts, title = min(hits)
    lead = round((d0 - ts) / 86400, 1)
    return ("ahead" if lead >= 1 else "same"), lead, (title or "")[:240]


def _headlines(name):
    """Top Google News headlines for the brand in the last week (to see what a miss was about)."""
    import feedparser
    import requests
    from urllib.parse import quote
    url = f"https://news.google.com/rss/search?q={quote(name)}+when:7d&hl=en-US&gl=US&ceid=US:en"
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; QuantaraBot/1.0)"})
    if r.status_code != 200:
        return []
    return [{"title": e.get("title", "")[:200], "url": e.get("link")} for e in feedparser.parse(r.content).entries[:4]]


def run(session=None, now=None, force=False, news=None):
    """Once a day: find shocks in the last LOOKBACK_D days and check each against what we had read."""
    from engine import reality as R
    now = now or time.time()
    if not force and now - _state["last"] < RUN_EVERY_H * 3600:
        return 0
    _state["last"] = now
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        since = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=LOOKBACK_D)).date()
        lo = (since - timedelta(days=50)).isoformat()
        from db.models import RealityDaily
        rows = session.query(RealityDaily.brand, RealityDaily.day, RealityDaily.views, RealityDaily.close) \
            .filter(RealityDaily.day >= lo).all()
        views, closes = {}, {}
        for b, d, v, c in rows:
            if v is not None:
                views.setdefault(b, {})[d] = v
            if c is not None:
                closes.setdefault(b, {})[d] = c
        bench = closes.get("$" + R.BENCH, {})
        mentions = _mentions(session, datetime(since.year, since.month, since.day, tzinfo=timezone.utc).timestamp()
                             - SEEN_BEFORE_D * 86400)
        have = {(b, d, k) for b, d, k in session.query(MissEvent.brand, MissEvent.day, MissEvent.kind)
                .filter(MissEvent.day >= since.isoformat()).all()}
        news = news or _headlines
        n_new, n_news = 0, 0
        for key, (wiki, tic) in R.BRANDS.items():
            for day, kind, size in shocks(views.get(key, {}), closes.get("$" + tic, {}) if tic else {}, bench, since):
                if (key, day, kind) in have:
                    continue
                s, lead, title = seen(mentions, key, _d(day))
                ev = MissEvent(brand=key, day=day, kind=kind, size=size, seen=s, lead_days=lead, our_title=title, ts=now)
                if s == "missed" and (date.fromtimestamp(now) - _d(day)).days <= NEWS_FOR_D and n_news < NEWS_PER_RUN:
                    try:
                        ev.headlines = json.dumps(news(wiki.replace("_", " ").split(" (")[0]))
                        n_news += 1
                    except Exception:
                        pass
                session.add(ev)
                have.add((key, day, kind))
                n_new += 1
        session.commit()
        if n_new:
            print(f"🕳️ miss check: {n_new} new real-world shocks checked against what we had read")
        return n_new
    finally:
        if own:
            session.close()


def report(session, days=LOOKBACK_D, now=None):
    now = now or time.time()
    since = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=days)).date().isoformat()
    evs = session.query(MissEvent).filter(MissEvent.day >= since).order_by(MissEvent.day.desc()).all()
    by = {}
    for e in evs:
        d = by.setdefault(e.kind, {"shocks": 0, "ahead": 0, "same": 0, "missed": 0})
        d["shocks"] += 1
        d[e.seen or "missed"] += 1
    for d in by.values():
        d["miss_rate"] = round(d["missed"] / d["shocks"], 2) if d["shocks"] else None
        d["ahead_rate"] = round(d["ahead"] / d["shocks"], 2) if d["shocks"] else None
    from engine.reality import BRANDS
    return {"days": days, "by_kind": by, "events": [
        {"brand": BRANDS.get(e.brand, (e.brand,))[0].replace("_", " ").split(" (")[0], "day": e.day, "kind": e.kind,
         "size": e.size, "seen": e.seen, "lead_days": e.lead_days, "our_title": e.our_title,
         "headlines": json.loads(e.headlines or "[]")} for e in evs[:60]],
        "note": "A shock = Wikipedia attention ≥ 3× normal, or the share falling ≥ 5% more than the market explains in "
                "3 trading days. Pageviews also jump for good news and shares for earnings — a miss is a candidate gap; "
                "its headlines show whether it was reputational. Recorded only."}
