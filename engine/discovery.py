"""
Story discovery — find food stories on Bluesky BEFORE the news has them
=======================================================================
Every collector run (15 min) we count, for a rotating batch of food brands, the posts of the last 3 hours that name
the brand among EVERY public English post the stream kept as about food & drink companies (engine/stream, 6 Dec 2026).
Each brand is compared with its OWN normal level (median of its readings over the last
7 days). A SPIKE = at least 15 posts and at least 3× normal.

For a spiking brand we work out what people are talking about (the most common words in
the posts, e.g. "Wendy's → menu, price, discontinued"). Then:
  • it shows up in the moderators' candidates panel as "Rising on Bluesky"
  • the food & drink arena searches Google News for "<brand> <those words>" — so news
    articles about it are pulled in early, and the story can be listed as soon as the
    normal listing rules are met (social posts alone never list a story)

Full cycle over all brands ≈ 1.5 hours. Brands are warmed up for ~6 readings before a
spike can be called (a brand needs a normal level first).
"""

import json
import re
import statistics
import time
from collections import Counter

from db.database import SessionLocal
from db.models import BrandBuzz

WINDOW_H       = 3
BATCH          = 20          # brands per collector run
HISTORY_D      = 7
MIN_HISTORY    = 6
SPIKE_X        = 3.0
SPIKE_MIN      = 15
RISING_KEEP_H  = 6           # a spike stays "rising" this long
_state = {"pos": 0, "warned": False}

# brands whose name is also an everyday word or place are left out (subway, target, iceland …)
_AMBIGUOUS = {"subway", "target", "iceland", "co-op", "costa", "pret", "coke", "m&s", "h-e-b", "mars",
              "leon", "sonic", "corona", "innocent", "prime hydration", "just eat", "monster energy",
              "mcdonalds", "dominos", "nestle", "whole foods", "trader joe's", "walkers", "heinz"}
_EXTRA = ["heinz ketchup", "monster energy drink", "prime drink"]


def brands():
    from engine.everyday import FOOD_BRANDS, GROCERS, NON_US_BRANDS
    out = []
    for b in FOOD_BRANDS + GROCERS + _EXTRA:
        if b not in out and b not in NON_US_BRANDS:   # US brands only (6 Dec 2026: no names left out — the stream reads meaning)
            out.append(b)
    return out


_STOP = set("""
the a an and or but if then so to of in on at for with by from as is are was were be been being it its
this that these those i you he she we they me my your our their his her them us just not no yes do does
did done have has had will would can could should what when where who why how all any some more most
very really too also than only about out up down over get got like one two new now today time year
lol im ive dont cant wont thats theres youre its it's i'm i've don't can't won't that's there's you're
via amp https http www com co uk org people going still even much make made good bad back want need
know think see say said look looks thing things way day days week ever never always every
""".split())


COMPLAINT_SHARE, COMPLAINT_MIN = 0.25, 5


def _topic(texts, brand):
    """Most common words in the posts besides the brand → what people are talking about."""
    from engine.everyday import BUZZ_GENERIC, _norm_word
    bw = set(re.findall(r"[a-z0-9]+", brand.lower())) | {_norm_word(brand.lower()).replace(" ", "")}
    c = Counter()
    for t in texts:
        seen = set()
        for w in re.findall(r"[a-z][a-z'’-]{3,}", (t or "").lower()):
            w = _norm_word(w)
            if not w or w in _STOP or w in bw or w in BUZZ_GENERIC or w in seen or w.startswith("http"):
                continue
            seen.add(w)
            c[w] += 1
    need = max(3, len(texts) // 10)              # said by at least ~10% of the posts
    return [w for w, n in c.most_common(8) if n >= need][:4]


def run_discovery():
    """6 Dec 2026: counts come from EVERY public post the stream kept as about food & drink companies (engine/stream),
    not from a Bluesky search — so "Target practice" or "subway delays" never count for the brand, and the brands
    whose names are everyday words are no longer left out. A complaint is a post the trouble reading (taught by the AI,
    engine/stream_model) scores as criticism, anger, ridicule or worry — no word list."""
    from engine import stream as ST
    from engine.stream_match import _names
    all_b = brands()
    batch = [all_b[(_state["pos"] + i) % len(all_b)] for i in range(min(BATCH, len(all_b)))]
    _state["pos"] = (_state["pos"] + len(batch)) % len(all_b)
    session = SessionLocal()
    spikes, checked = [], 0
    try:
        now = time.time()
        connected = sum(r.seconds or 0 for r in session.query(ST.StreamHour)
                        .filter(ST.StreamHour.hour >= int((now - WINDOW_H * 3600) // 3600)).all())
        if connected < 0.8 * WINDOW_H * 3600:
            return                                   # the stream was not running the whole window: no fair count
        posts = session.query(ST.StreamPost).filter(ST.StreamPost.ts >= now - WINDOW_H * 3600).all()
        for b in batch:
            rec = BrandBuzz(brand=b, ts=now)
            mine = [p for p in posts if _names(p.text, b)]
            prev = [x for (x,) in session.query(BrandBuzz.posts)
                    .filter(BrandBuzz.brand == b, BrandBuzz.status == "OK", BrandBuzz.ts >= now - HISTORY_D * 86400).all() if x is not None]
            base = statistics.median(prev) if len(prev) >= MIN_HISTORY else None
            rec.posts, rec.baseline = len(mine), base
            tr = [p.trouble for p in mine if p.trouble is not None]
            rec.complaints = sum(1 for x in tr if x >= 0.5) if tr or not mine else None
            rec.spike = bool(base is not None and len(mine) >= SPIKE_MIN and len(mine) >= SPIKE_X * max(base, 3))
            if rec.spike or len(mine) >= SPIKE_MIN:
                rec.words = json.dumps(_topic([p.text for p in mine], b))
                top = max(mine, key=lambda p: (p.likes or 0) + 2 * (p.reposts or 0) + (p.trouble or 0))
                rec.top_post = json.dumps({"text": top.text[:280], "handle": top.handle or "", "likes": top.likes or 0,
                                           "reposts": top.reposts or 0,
                                           "url": f"https://bsky.app/profile/{top.handle or top.did}/post/{top.uri.rsplit('/', 1)[-1]}"})
            if rec.spike:
                spikes.append(f"{b} {len(mine)} posts ({len(mine) / max(base, 3):.1f}×) → {', '.join(json.loads(rec.words or '[]'))}")
            session.add(rec)
            checked += 1
        session.commit()
        print(f"🔎 discovery: {checked} brands counted in the stream"
              + (f" — RISING: {'; '.join(spikes)}" if spikes else " — nothing rising"))
    finally:
        session.close()


def rising(session, hours=RISING_KEEP_H):
    """Brands spiking in the last few hours, newest first, one entry per brand."""
    rows = (session.query(BrandBuzz).filter(BrandBuzz.spike.is_(True), BrandBuzz.ts >= time.time() - hours * 3600)
            .order_by(BrandBuzz.ts.desc()).all())
    out, seen = [], set()
    from engine.everyday import NON_US_BRANDS
    for r in rows:
        if r.brand in seen or r.brand in NON_US_BRANDS:
            continue
        seen.add(r.brand)
        out.append({"brand": r.brand, "ts": r.ts, "posts": r.posts, "baseline": r.baseline,
                    "x": round(r.posts / max(r.baseline or 0, 3), 1),
                    "words": json.loads(r.words or "[]"),
                    "top_post": json.loads(r.top_post) if r.top_post else None,
                    "complaints": r.complaints,
                    "trouble": bool(r.complaints is not None and r.complaints >= COMPLAINT_MIN
                                    and r.complaints >= COMPLAINT_SHARE * (r.posts or 0))})
    return out


def overview(session):
    """For /api/discovery: what is rising, and how far the warm-up is."""
    now = time.time()
    # counted in the database; only each brand's latest row is sent back (was: a week of full rows per call)
    from sqlalchemy import func
    since = now - HISTORY_D * 86400
    per, last_ts = {}, {}
    for b, n, mx in (session.query(BrandBuzz.brand, func.count(BrandBuzz.id), func.max(BrandBuzz.ts))
                     .filter(BrandBuzz.ts >= since, BrandBuzz.status == "OK").group_by(BrandBuzz.brand).all()):
        per[b], last_ts[b] = n, mx
    latest = {}
    if last_ts:
        for r in (session.query(BrandBuzz).filter(BrandBuzz.ts >= now - 6 * 3600, BrandBuzz.status == "OK").all()):
            if last_ts.get(r.brand) == r.ts:
                latest[r.brand] = r
    from engine.everyday import NON_US_BRANDS
    busiest = sorted([r for r in latest.values() if r.brand not in NON_US_BRANDS],
                     key=lambda r: r.posts or 0, reverse=True)[:15]
    return {"brands": len(brands()), "warmed_up": sum(1 for b in brands() if per.get(b, 0) >= MIN_HISTORY),
            "rising": rising(session),
            "busiest_now": [{"brand": r.brand, "posts_3h": r.posts, "normal": r.baseline,
                             "words": json.loads(r.words or "[]")} for r in busiest]}
