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
NEWS_PER_RUN = 6           # Google News look-ups per daily run (gentle; older misses get theirs on later days)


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
    why       = Column(String(12), nullable=True)           # misses, read by AI: reputation | business | good | unclear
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


def _headlines(name, day):
    """Top Google News headlines about the brand from 2 days before to 2 days after the shock."""
    import feedparser
    import requests
    from urllib.parse import quote
    a, b = (day - timedelta(days=2)).isoformat(), (day + timedelta(days=3)).isoformat()
    url = f"https://news.google.com/rss/search?q={quote(chr(34) + name + chr(34))}+after:{a}+before:{b}&hl=en-US&gl=US&ceid=US:en"
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; QuantaraBot/1.0)"})
    if r.status_code != 200:
        return []
    return [{"title": e.get("title", "")[:200], "url": e.get("link")} for e in feedparser.parse(r.content).entries[:4]]


_WHY = """For each brand below, a sudden spike of public attention (or a share fall) happened on the given day. From the
headlines of those days, was it about the brand's REPUTATION (a scandal, boycott, outrage, safety problem, lawsuit, bad
treatment of customers or workers), plain BUSINESS news (earnings, deals, takeovers, executives, stock analysts,
expansion), GOOD news (a launch, a promotion, an ad, an award) or UNCLEAR?
{items}
Answer JSON only: {{"why": {{"<n>": "reputation|business|good|unclear"}}}}"""


def classify(session, now, ask=None):
    """AI reads the headlines of misses that have them and no verdict yet (one call)."""
    evs = session.query(MissEvent).filter(MissEvent.seen == "missed", MissEvent.why.is_(None),
                                          MissEvent.headlines.isnot(None)).limit(20).all()
    evs = [e for e in evs if json.loads(e.headlines or "[]")]
    if not evs:
        return 0
    try:
        from engine import beliefs as B
        if B._budget(now) <= 0:
            return 0
        B._calls["n"] += 1
    except Exception:
        pass
    if ask is None:
        from engine.narratives import ask_json as ask
    items = "\n".join(f'{i + 1}. {e.brand} on {e.day} ({e.kind}): ' + " | ".join(h["title"] for h in json.loads(e.headlines)[:4])
                       for i, e in enumerate(evs))
    try:
        res = ask(_WHY.format(items=items), max_tokens=40 + 15 * len(evs))
    except Exception:
        res = None
    n = 0
    for k, v in ((res or {}).get("why") or {}).items():
        try:
            e = evs[int(k) - 1]
        except Exception:
            continue
        v = str(v).lower().strip()
        e.why = v if v in ("reputation", "business", "good", "unclear") else "unclear"
        n += 1
    session.commit()
    return n


def run(session=None, now=None, force=False, news=None, ask=None):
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
                session.add(MissEvent(brand=key, day=day, kind=kind, size=size, seen=s, lead_days=lead, our_title=title, ts=now))
                have.add((key, day, kind))
                n_new += 1
        session.commit()
        for ev in (session.query(MissEvent).filter(MissEvent.seen == "missed", MissEvent.headlines.is_(None))
                   .order_by(MissEvent.day.desc()).limit(NEWS_PER_RUN).all()):      # what the news said, newest misses first
            try:
                ev.headlines = json.dumps(news(R.BRANDS[ev.brand][0].replace("_", " ").split(" (")[0], _d(ev.day)))
            except Exception:
                ev.headlines = "[]"
            time.sleep(0 if news is not _headlines else 2)
        session.commit()
        try:
            classify(session, now, ask)
        except Exception as e:
            session.rollback()
            print(f"⚠️ miss check reading: {e}")
        if n_new:
            print(f"🕳️ miss check: {n_new} new real-world shocks checked against what we had read")
        return n_new
    finally:
        if own:
            session.close()


def report(session, days=LOOKBACK_D, now=None):
    """Miss rate on REPUTATIONAL shocks under the current collection rules. A miss whose headlines are plain business
    or good news is not a gap (a reputation index should ignore it); shocks before the current rules started are shown
    apart, because the net was much smaller then."""
    now = now or time.time()
    since = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=days)).date().isoformat()
    try:
        from engine.attention import method_start
        rules = datetime.fromtimestamp(method_start(session), timezone.utc).date().isoformat()
    except Exception:
        rules = since
    evs = session.query(MissEvent).filter(MissEvent.day >= since).order_by(MissEvent.day.desc()).all()
    by = {}
    for e in evs:
        period = "current" if e.day >= rules else "before"
        d = by.setdefault(period, {}).setdefault(e.kind, {"shocks": 0, "ahead": 0, "same": 0, "missed": 0,
                                                          "missed_reputation": 0, "missed_not_reputation": 0, "missed_unread": 0})
        d["shocks"] += 1
        d[e.seen or "missed"] += 1
        if (e.seen or "missed") == "missed":
            d["missed_reputation" if e.why in ("reputation", "unclear") else "missed_not_reputation" if e.why else "missed_unread"] += 1
    for p in by.values():
        for d in p.values():
            counted = d["shocks"] - d["missed_not_reputation"]       # business / good-news shocks are not ours to catch
            d["counted"] = counted
            d["miss_rate"] = round((d["missed_reputation"] + d["missed_unread"]) / counted, 2) if counted else None
            d["ahead_rate"] = round(d["ahead"] / counted, 2) if counted else None
    from engine.reality import BRANDS
    return {"days": days, "rules_since": rules, "by_kind": by.get("current", {}), "before_rules": by.get("before", {}), "events": [
        {"brand": BRANDS.get(e.brand, (e.brand,))[0].replace("_", " ").split(" (")[0], "day": e.day, "kind": e.kind,
         "size": e.size, "seen": e.seen, "lead_days": e.lead_days, "our_title": e.our_title, "why": e.why,
         "period": "current" if e.day >= rules else "before",
         "headlines": json.loads(e.headlines or "[]")} for e in evs[:60]],
        "note": "A shock = Wikipedia attention ≥ 3× normal, or the share falling ≥ 5% more than the market explains in "
                "3 trading days. Misses are read by AI from their headlines: business or good news is not counted as a miss "
                "(a reputation index should ignore it). miss_rate = reputational (or unclear / not yet read) misses ÷ "
                "counted shocks, under the current collection rules. Recorded only."}
