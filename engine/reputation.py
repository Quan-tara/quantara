"""
Food Reputation Index (FRI) — the one number companies buy protection on
========================================================================
  FRI = 50% SAFETY  (the FSNI: recalls, outbreaks, FDA, GDELT — unchanged)
      + 50% SOCIAL  (food & drink stories people argue about)

SOCIAL = average of the 15 strongest food & drink stories (story score 0–100, empty slots
count 0). A story people are really talking about counts more: up to +50% for Bluesky
posts about it (40 posts in 24 h = the full +50%).
13 Dec 2026: 15 stories instead of 5 (one story could move the index 10 points in hours); a story counts only once the
AI reads it as trouble for a US food or drink company, under the company the AI names; one news event counts once, however
many entries carry it. The normal level restarts with these rules (INDEX_RULES).

OUTLOOK (0–100) — 15 Dec 2026: built from NARRATIVES (the platform's unit), and only from signals a test supports:
  momentum  35%  the narratives' SHARE of all stories read, last 3 days vs the 3 before (supported: last 3 days predict
                 the next 3); a share, so reading more stories is not growth (16 Dec 2026)
  path      25%  of the brands in the path of GROWING narratives, the share with trouble in the year before, against
                 that share among all brands the narratives hit (supported: path dependence)
  action    15%  how many of the people posting about live narratives say they will act (boycott, switch, complain),
                 weighted by each narrative's stories, against the usual level of the last 30 days — the one feeling whose
                 test says it predicts spread (16 Dec 2026: +0.71 beyond size, p 0.0025); counted while that test holds.
                 It replaced "crossing" (carried by 2+ groups of people), whose test said not shown.
  crowd     25%  players' prices on the narrative bets — counted only once players trade them
A part without data, or whose test has not said "supported", is shown and left out; the others are re-weighted.
The old story-based parts (bets on listed stories, Bluesky spikes per brand, searches per story, the index's own 24 h
change — the index looking at itself) left the outlook.
  under 35 = calm · 35–60 = watch · over 60 = pressure building

PROTECTION (demo) — pays if the FRI AVERAGES above the strike over the cover period:
  payout = cover × min(100%, 10% per point above the strike)
Premium = expected payout × 1.25 (+ a 1% floor). The expected payout comes from how the
index has moved in the past (FSNI history until the FRI has its own), shifted up when
the outlook says pressure is building.

Back-test (Nov 2026, 16 past cases): the signal rose on or before the event day; most of the
share-price damage came 1–3 months later → cover periods of 1–3 months.
"""

import json
import re
import math
import random
import statistics
import time

from sqlalchemy import Column, Float, String, Text

from db.database import Base, SessionLocal
from db.models import (ArenaReading, BehaviourSignal, IndexTick, Narrative, ProtectionPosition,
                       ReputationTick, SocialSignal)

SAFETY_W, SOCIAL_W = 0.5, 0.5
TOP_N = 15
KEEP_TOP = 25                    # stories stored with each reading (engine/index_moves reads them back)
INDEX_RULES = "fri-2026-12-13"   # the index's own rules version: its normal level and history count from its start
TALK_FULL = 40
WEIGHTS = {"momentum": 0.35, "path": 0.25, "action": 0.15, "crowd": 0.25}
PAY_PER_POINT = 0.10
LOADING, FLOOR = 1.25, 0.01
DAY = 86400


# ─────────────────────────────────────────────
# INDEX
# ─────────────────────────────────────────────
def _latest_fsni(session):
    t = (session.query(IndexTick.value).filter(IndexTick.headlines.isnot(None))   # value only, not the headlines JSON
         .order_by(IndexTick.ts.desc()).first())
    return t[0] if t else None


def _talk(session, sids):
    out = {}
    for r in (session.query(SocialSignal).filter(SocialSignal.sid.in_(list(sids) or ["-"]),
                                                 SocialSignal.source == "bluesky", SocialSignal.status == "OK",
                                                 SocialSignal.ts >= time.time() - DAY)
              .order_by(SocialSignal.ts).all()):
        out[r.sid] = r.posts or 0
    return out


def _social(session):
    r = (session.query(ArenaReading).filter(ArenaReading.arena == "everyday")
         .order_by(ArenaReading.ts.desc()).first())
    if not r or r.ts < time.time() - 2 * 3600:
        return None, []
    stories = json.loads(r.story_index or "[]")
    talk = _talk(session, [s["sid"] for s in stories])
    from engine.everyday import stakes, index_gate
    rows = []
    for s in stories:
        posts = talk.get(s["sid"], 0)
        level, mult = stakes([s.get("title", "")])
        # damage potential (price / safety / trust / boycott ×1.25 · nostalgia / novelty ×0.75) and talk (up to +50%)
        w = (s.get("score") or 0) * mult * (1 + 0.5 * min(1.0, posts / TALK_FULL))
        # no demand on the brand (jokes, listicles, taste tests) → no pressure, does not count
        ok, why = index_gate(s.get("title", ""), [], s.get("company"))   # the broad gate: real pressure, shown or not
        dem = why if ok else ""
        if not ok:
            w = 0.0
        rows.append({"sid": s["sid"], "title": s["title"], "score": round(s.get("score") or 0, 1),
                     "weighted": round(min(100.0, w), 1), "posts": posts, "company": s.get("company"),
                     "sector": s.get("sector"), "listed": bool(s.get("listed")), "url": s.get("url"), "stakes": level,
                     "source": s.get("source"), "demand": dem, "gate": None if ok else why,
                     "spread_r": s.get("spread_r"), "outlets": s.get("outlets") or 0, "regions": s.get("regions") or []})
    rows.sort(key=lambda x: x["weighted"], reverse=True)
    # 13 Dec 2026: words let a story in, meaning decides whether it counts (the AI's check, as before a listing)
    try:
        from engine import story_articles as SA
        by_sid = {s["sid"]: s for s in stories}
        verdict = SA.index_check(session, [by_sid[x["sid"]] for x in rows if x["weighted"] > 0])
        for x in rows:
            v = verdict.get(str(x["sid"])[:16])
            if x["weighted"] > 0 and v:
                x["check"] = v[2]
                if not v[0]:
                    x["weighted"], x["demand"] = 0.0, ""
                    x["gate"] = "not food & drink trouble" + (f" ({v[1]})" if v[1] else "")
                elif v[3] and v[3] != x.get("company"):
                    # the company the AI read the story as being about, not the brand word in the headline
                    # ("subway" in a train story, DoorDash on a Senate hearing)
                    x["company_by_words"], x["company"] = x.get("company"), v[3]
        rows.sort(key=lambda x: x["weighted"], reverse=True)
    except Exception as e:
        session.rollback()
        print(f"⚠️ index check error: {e}")
    try:                                           # headline tone (test, recorded only): counting stories first
        from engine.tone import tones
        tn = tones(session, [x["title"] for x in rows])
        for x in rows:
            x["tone"] = tn.get(x["title"])
    except Exception as e:
        print(f"⚠️ tone error: {e}")
    try:                                           # who spreads it + on how many platforms (test, recorded only)
        from engine.voices import run_checks, attach
        run_checks(session, rows)
        attach(session, rows)
        from engine import comments as YC
        YC.run(session, rows)                      # what people write under the videos (every 2 h)
        YC.attach(session, rows)
        from engine import outcomes as OC
        OC.run(session)                            # app ratings, brand search, revenue — outcomes closer to money
        try:
            from engine import bridges as BR
            BR.run(session)                        # phase 2: does a listed story jump between groups on Bluesky
        except Exception as e:
            session.rollback()
            print(f"⚠️ bridges: {e}")
    except Exception as e:
        session.rollback()
        print(f"⚠️ voices error: {e}")
    try:
        one_event_once(rows)
    except Exception as e:
        print(f"⚠️ same-event check error: {e}")
    try:
        same_event_by_ai(session, rows)
    except Exception as e:
        session.rollback()
        print(f"⚠️ same-event check (AI) error: {e}")
    _social.last_rows = rows                       # all stories, for the sector stocks
    top = rows[:TOP_N]
    social = sum(x["weighted"] for x in top) / TOP_N
    return round(social, 2), rows[:KEEP_TOP]


# ───────────────────────────── the same event in other words (15 Dec 2026; across companies 17 Dec 2026) ─────────────────
# Headlines that mean the same event in different words ("DoorDash sued over AI-powered data breach", "A class action
# alleges a DoorDash data breach affected 273 million accounts") sit below the same-event line of the headline model, so
# one breach counted four times. And one recall sold at several stores carries a different company in each article
# ("bread recalled at Wegmans", "… at Walmart", "… at Aldi"), so the same aluminium-in-bread recall counted three times.
# Every counting story is placed once into an event by the AI: each NEW story is read against the stories already placed
# (one call per reading, only when new stories come in), its event is kept (IndexEvent), and each event counts once —
# its strongest copy.
EVENT_N = 30          # the strongest counting stories placed into events (folding can lift a lower one into the top 15)
EVENT_NEW_MAX = 12    # new stories read per call; the rest come with the next reading
EVENT_V = 1

_SAME_EVENT = """Headlines from US news about food & drink companies:
{lines}

Stories 1–{known} are already sorted. For each story from {first} on: does it report the SAME EVENT as an earlier story in
this list? The same event = the same recall of the same product (also when sold at different stores or under different store
brands), the same lawsuit, outbreak, breach, closure wave or price row — including follow-ups about it (the company's reply,
its share price falling over it, new lawsuits over the same recall). Two different events about the same company are NOT the
same; two companies hit by one recall ARE.
Answer JSON only: {{"same": [{{"n": <later story>, "as": <earlier story>}}]}} — only stories that repeat an earlier one; [] if none."""


class IndexSame(Base):                                   # 15–17 Dec 2026, within one company (kept: the table exists)
    __tablename__ = "index_same"
    key    = Column(String(16), primary_key=True)
    groups = Column(Text, nullable=True)
    ts     = Column(Float, nullable=False)


class IndexEvent(Base):
    __tablename__ = "index_event"
    sid   = Column(String(16), primary_key=True)         # a counting story
    event = Column(String(16), nullable=False)           # the event it reports: the id of its event's first story
    ts    = Column(Float, nullable=False)
    v     = Column(Float, nullable=True)


def _co(x):
    return (x.get("company") or "").strip().lower().replace("’", "'")


def same_event_by_ai(session, rows, ask=None, now=None):
    """Folds counting stories that report one event, across companies. rows: strongest first. → how many were folded."""
    now = now or time.time()
    IndexEvent.__table__.create(bind=session.get_bind(), checkfirst=True)
    live = [x for x in rows if (x.get("weighted") or 0) > 0][:EVENT_N]
    if len(live) < 2:
        return 0
    sid_of = lambda x: str(x["sid"])[:16]
    ev = {r.sid: r.event for r in session.query(IndexEvent).filter(IndexEvent.sid.in_([sid_of(x) for x in live])).all()
          if (r.v or 0) == EVENT_V}
    known = [x for x in live if sid_of(x) in ev]
    new = [x for x in live if sid_of(x) not in ev][:EVENT_NEW_MAX]
    if new and (known or len(new) >= 2):
        if ask is None:
            from engine.narratives import ask_json as ask
        order = known + new
        lines = [f"{i}. {(x.get('title') or '')[:180]}" + (f"  [{x.get('company')}]" if x.get("company") else "")
                 for i, x in enumerate(order, 1)]
        try:
            res = ask(_SAME_EVENT.format(lines="\n".join(lines), known=len(known), first=len(known) + 1),
                      max_tokens=80 + 12 * len(new))
        except Exception:
            res = None
        if isinstance(res, dict) and isinstance(res.get("same"), list):
            link = {}
            for g in res["same"]:
                try:
                    n_, a_ = int(g.get("n")), int(g.get("as"))
                except (TypeError, ValueError, AttributeError):
                    continue
                if len(known) < n_ <= len(order) and 1 <= a_ < n_:   # only a new story, only to an earlier one
                    link[n_] = a_
            for i in range(len(known) + 1, len(order) + 1):        # in order, so a chain ends at a placed story
                x = order[i - 1]
                ev[sid_of(x)] = ev[sid_of(order[link[i] - 1])] if i in link else sid_of(x)
                session.merge(IndexEvent(sid=sid_of(x), event=ev[sid_of(x)], ts=now, v=EVENT_V))
            session.commit()
    groups = {}
    for x in live:
        if sid_of(x) in ev:
            groups.setdefault(ev[sid_of(x)], []).append(x)
    folded = 0
    for xs in groups.values():
        if len(xs) < 2:
            continue
        xs.sort(key=lambda x: -x["weighted"])
        for x in xs[1:]:
            x["weighted"], x["same_as"] = 0.0, xs[0]["sid"]
            x["gate"] = f"same event as “{(xs[0].get('title') or '')[:80]}”"
            folded += 1
    if folded:
        rows.sort(key=lambda x: x["weighted"], reverse=True)
    return folded


def _norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower().replace("’", "'")).strip()


def one_event_once(rows, encode=None, line=None):
    """13 Dec 2026: one news event counts once. The same recall or hack often sits in the list 2–3 times (one entry per
    brand named, or split by the grouping); when one copy left and another came in, the index jumped with nothing new
    in the world. Two counting entries are one event when their headlines are the same, or mean the same event (the
    same-event line the news grouping uses, set by the second model) and they are not about two different companies.
    The strongest copy counts; the others are kept, marked, at 0. rows: strongest first. → how many were folded."""
    live = [x for x in rows if (x.get("weighted") or 0) > 0]
    if len(live) < 2:
        return 0
    vecs = None
    try:
        if encode is None:
            from engine import stream as ST
            encode = ST.encode
        if line is None:
            from engine import narrative_index as NI
            line = NI._meaning_line()
        if line is not None:
            vecs = encode([x.get("title") or "" for x in live])
    except Exception as e:
        print(f"⚠️ same-event check (meaning): {e}")
        vecs = None
    co = lambda x: (x.get("company") or "").strip().lower().replace("’", "'")
    kept, folded = [], 0
    for i, x in enumerate(live):
        twin = None
        for j in kept:
            y = live[j]
            if _norm_title(x.get("title")) == _norm_title(y.get("title")):
                twin = y
                break
            if vecs is not None and (not co(x) or not co(y) or co(x) == co(y)) and float(vecs[i] @ vecs[j]) >= line:
                twin = y
                break
        if twin is None:
            kept.append(i)
            continue
        x["weighted"], x["same_as"] = 0.0, twin["sid"]
        x["gate"] = f"same event as “{(twin.get('title') or '')[:80]}”"
        folded += 1
    if folded:
        rows.sort(key=lambda x: x["weighted"], reverse=True)
    return folded


# ─────────────────────────────────────────────
# OUTLOOK
# ─────────────────────────────────────────────
def _narrative_counts(session, now):
    """{belief id: (stories in the last 3 days, in the 3 days before, name, brands hit in the last 7 days)} for live
    narratives (merged narratives counted under the one kept), plus "_all": every story read in each window — narrative or
    not — so a change in how many stories WE read (a wider intake) is not taken for growth in the world."""
    from engine import beliefs as B
    out, cache, all_ = {}, {}, [0, 0]
    for bid, ts, brand in session.query(B.BeliefLink.belief_id, B.BeliefLink.ts, B.BeliefLink.brand).filter(
            B.BeliefLink.ts >= now - 7 * DAY, B.BeliefLink.ts <= now).all():
        w = 0 if ts >= now - 3 * DAY else 1 if ts >= now - 6 * DAY else None
        if w is not None:
            all_[w] += 1
        if bid is None:
            continue
        if bid not in cache:
            cache[bid] = B._resolve(session, bid)
        b = cache[bid]
        if b is None or b.retired is not None:
            continue
        x = out.setdefault(b.id, [0, 0, b.name, set()])
        if w is not None:
            x[w] += 1
        if brand:
            x[3].add(brand.strip())
    out["_all"] = all_
    return out


GROW_X = 1.25        # a narrative is growing when its SHARE of the stories read rose by a quarter or more
# 17 Dec 2026: when WHICH stories count changes, the 3 days before and the 3 days after are not like with like — the
# narratives read only counting stories, so on 14 Dec (real food stories first) the share carrying a narrative doubled
# overnight. Momentum and the path wait until both their 3-day windows lie after the latest change (this date, or the
# index's own rules start). Each later change gets a new COUNT_RULES name: its start is written on the first reading with it.
COLLECT_SINCE = 1797346800.0           # 15 Dec 2026 15:00 UTC: one event counted once (after 14 Dec: food stories first)
COUNT_RULES = "count-2026-12-17"       # one event once across companies; no reading by meaning → a named brand is needed;
                                       # look-backs, appliance makers, general-retail rows and trouble abroad do not count


def count_start(session):
    """When the current rules for WHICH stories count started (never before COLLECT_SINCE)."""
    try:
        from engine import attention as A
        return max(COLLECT_SINCE, A.method_start_of(session, COUNT_RULES))
    except Exception as e:
        session.rollback()
        print(f"⚠️ count rules start: {e}")
        return COLLECT_SINCE


def windows_clean(session, now):
    """(True, since) when the last 6 days were all collected the same way; else (False, since)."""
    since = max(count_start(session), index_start(session))
    return now - 6 * DAY >= since, since


def _narratives(counts):
    return {k: v for k, v in counts.items() if k != "_all"}


def _growing(counts):
    tl, tp = counts.get("_all", [0, 0])
    if not tl or not tp:
        return {}
    return {k: v for k, v in _narratives(counts).items() if v[0] >= 2 and v[0] / tl > GROW_X * v[1] / tp}


def _momentum(session, now, counts):
    """16 Dec 2026: the narratives' SHARE of all stories read, last 3 days vs the 3 before — so reading more stories is not
    growth. On a log scale: the same share = 50, double = 75, four times = 100 (half = 25)."""
    tl, tp = counts.get("_all", [0, 0])
    nar = _narratives(counts)
    last, prev = sum(v[0] for v in nar.values()), sum(v[1] for v in nar.values())
    info = {"last_3d": last, "prev_3d": prev, "read_last_3d": tl, "read_prev_3d": tp}
    if last + prev < 5 or tl < 10 or tp < 10 or not prev:
        return None, info
    sl, sp = last / tl, prev / tp
    g = _growing(counts)
    top = sorted(g.items(), key=lambda kv: -(kv[1][0] / tl - kv[1][1] / tp))[:3]
    return max(0.0, min(100.0, 50 + 25 * math.log2(sl / sp))), info | {
        "share_last": round(sl, 3), "share_prev": round(sp, 3), "growing": len(g),
        "top": [{"id": k, "name": v[2], "last_3d": v[0], "prev_3d": v[1]} for k, v in top]}


def _past_trouble(session, brands, now):
    """Brands with a trouble episode 15–365 days ago (the path-dependence test's own definition)."""
    from engine.news_history import HistEpisode
    from datetime import date, timedelta
    if not brands:
        return []
    today = date.fromtimestamp(now)
    lo, hi = (today - timedelta(days=365)).isoformat(), (today - timedelta(days=15)).isoformat()
    norm = {b.lower().replace("’", "'"): b for b in brands}
    have = {r[0].lower().replace("’", "'") for r in session.query(HistEpisode.brand).filter(
        HistEpisode.status == "OK", HistEpisode.day >= lo, HistEpisode.day <= hi).distinct().all()}
    return sorted(norm[k] for k in norm if k in have)


def _path(session, now, counts):
    """16 Dec 2026: most famous brands had some trouble in the past year, so a COUNT of them only measured fame. Now: the
    share of brands in the path of growing narratives with a troubled past, against the same share among all brands the
    narratives hit this week. The same share = 50; every 10 points more = +10."""
    grow = _growing(counts)
    if not grow:
        return None, {"growing": 0}
    path = set().union(*[v[3] for v in grow.values()])
    every = set().union(*[v[3] for v in _narratives(counts).values()])
    if len(path) < 3 or len(every) < 5:
        return None, {"growing": len(grow), "brands": len(path)}
    pp, pe = _past_trouble(session, path, now), _past_trouble(session, every, now)
    sp, se = len(pp) / len(path), len(pe) / len(every)
    return max(0.0, min(100.0, 50 + 100 * (sp - se))), {"growing": len(grow), "brands": len(path), "with_past": pp[:8],
                                                         "share_path": round(sp, 2), "share_all": round(se, 2)}


def _verdict(session, key):
    try:
        from engine.predict_test import report
        return str((report(session).get(key) or {}).get("verdict") or "")
    except Exception:
        session.rollback()
        return ""


def _action(session, now, counts):
    """Saying they will act, now (each live narrative's latest reading of the last 36 h, weighted by its stories in the
    last 3 days) against the median reading of the last 30 days. The usual level = 50; every 10 points above = +10."""
    v = _verdict(session, "meaning_spreading")
    if not (v.startswith("supported") and "action" in v):
        return None, {"waiting": v or "its test has not run yet"}
    from engine.meaning import MeaningTick
    nar = _narratives(counts)
    latest, usual = {}, []
    for bid, ts, dims in session.query(MeaningTick.belief_id, MeaningTick.ts, MeaningTick.dims).filter(
            MeaningTick.ts >= now - 30 * DAY, MeaningTick.ts <= now, MeaningTick.dims.isnot(None)).all():
        try:
            a = float((json.loads(dims) or {}).get("action"))
        except (TypeError, ValueError):
            continue
        usual.append(a)
        if ts >= now - 1.5 * DAY and bid in nar and (bid not in latest or ts > latest[bid][0]):
            latest[bid] = (ts, a)
    if len(latest) < 3 or len(usual) < 10:
        return None, {"narratives_read": len(latest)}
    w = {b: max(1, nar[b][0]) for b in latest}
    now_a = sum(latest[b][1] * w[b] for b in latest) / sum(w.values())
    typical = sorted(usual)[len(usual) // 2]
    top = sorted(latest, key=lambda b: -latest[b][1])[:3]
    return max(0.0, min(100.0, 50 + 100 * (now_a - typical))), {
        "now": round(now_a, 3), "usual": round(typical, 3), "narratives_read": len(latest),
        "top": [{"id": b, "name": nar[b][2], "action": round(latest[b][1], 2)} for b in top]}


def _crowd(session, now):
    """Players' prices on the open narrative bets, weighted by how many people trade each; out until someone trades."""
    from engine.narrative_bets import NarrativeBet
    from engine.story_market import market, grow_price
    from db.models import StoryPosition
    rows = []
    for nb in session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN").all():
        t = session.query(StoryPosition.user_id).filter(StoryPosition.sid == nb.id).distinct().count()
        rows.append((grow_price(100 * nb.chance, market(session, nb.id).crowd_offset), t, 100 * nb.chance))
    players = sum(t for _, t, _ in rows)
    if not rows or not players:
        return None, {"bets": len(rows), "players": 0}
    w = sum(1 + t for _, t, _ in rows)
    lean = sum((p - m) * (1 + t) for p, t, m in rows) / w          # how far players lean above our own chance
    return max(0.0, min(100.0, 50 + 2 * lean)), {"bets": len(rows), "players": players, "lean": round(lean, 1)}


# the index rules changed on 15 Nov 2026 (one gate for real pressure, no fluff): the "normal" level is
# built only from readings made with the current rules, so old and new are never compared
METHOD_SINCE = 1794772800.0   # 2026-11-15 20:00 UTC (22:00 Kyiv)


def normal_level(session, since_rules, now=None):
    """17 Dec 2026: the normal level = the median reading of the last 7 days, counted only from readings made with the
    current rules for which stories count (20+ readings, about 10 h). Until there are 20, from the last change in how
    stories are collected (15 Dec) — never from the readings before it, which the off-topic pages kept far too low (4.4)
    and which pulled the normal level down."""
    now = now or time.time()
    for since in (count_start(session), COLLECT_SINCE):
        hist = [r.value for r in session.query(ReputationTick.value)
                .filter(ReputationTick.ts >= max(now - 7 * DAY, since_rules, since)).all()]
        if len(hist) >= 20:
            return round(statistics.median(hist), 2)
    return None


def index_start(session):
    """When the index's current rules started (INDEX_RULES): its normal level, chart and price history count from here,
    so readings made under the old rules (5 stories, words only) are never mixed in."""
    from engine import attention as A
    try:
        return A.method_start_of(session, INDEX_RULES)
    except Exception:
        session.rollback()
        return METHOD_SINCE


def label_for(o):
    return None if o is None else "calm" if o < 35 else "watch" if o <= 60 else "pressure building"


def outlook(session, value, now=None):
    now = now or time.time()
    parts, used = {}, {}
    try:
        counts = _narrative_counts(session, now)
    except Exception as e:
        session.rollback()
        counts = {}
        print(f"⚠️ outlook: {e}")
    clean, since = windows_clean(session, now)
    wait = {"waiting_until": since + 6 * DAY, "collection_changed": since}
    for name, fn in (("momentum", lambda: _momentum(session, now, counts) if clean else (None, wait)),
                     ("path", lambda: _path(session, now, counts) if clean else (None, wait)),
                     ("action", lambda: _action(session, now, counts)), ("crowd", lambda: _crowd(session, now))):
        try:
            score, info = fn()
        except Exception as e:
            score, info = None, {"error": str(e)[:80]}
        parts[name] = {"score": None if score is None else round(score, 1), "weight": WEIGHTS[name], **info}
        if score is not None and WEIGHTS[name] > 0:
            used[name] = score
    if not used:
        return None, parts
    parts["_based_on"] = {"parts": len(used), "of": len(WEIGHTS)}
    tw = sum(WEIGHTS[k] for k in used)
    return round(sum(WEIGHTS[k] * v for k, v in used.items()) / tw, 1), parts


# ─────────────────────────────────────────────
# READING (called every collector run)
# ─────────────────────────────────────────────
# The safety half is about US food. The FSNI behind it watches food safety in the US, UK, EU and Australia,
# so its value is scaled by how much of its current top stories are US food stories (28 Nov 2026).
# The shared parts (the FDA's US recall counts, the baseline) always keep 30%.
SAFETY_TOP_N = 8
SAFETY_KEEP = 0.3
FOREIGN_RX = re.compile(
    r"\b(canada|canadian|uk|u\.k\.|britain|british|england|scotland|scottish|wales|ireland|irish|"
    r"australia|australian|new zealand|germany|austria|france|italy|spain|netherlands|belgium|europe|european|eu|"
    r"india|china|japan|korea|philippines|singapore|malaysia|south africa|"
    r"tesco|sainsbury'?s?|asda|waitrose|morrisons|dunnes|rewe|edeka|kaufland|marks (?:&|and) spencer|"
    r"fsa|fsai|efsa|rasff|cfia)\b", re.I)
NON_ASCII_RX = re.compile(r"[äöüßÄÖÜ]")


def us_food_stories(stories):
    """The food-safety stories that are about US food: covered from the US, no foreign place or chain in the
    headline, not a German-language headline, not a medicine."""
    from engine.narrative_index import NON_FOOD_RX, PATHOGEN_RX
    out = []
    for f in stories:
        t = f.get("title") or ""
        if "US" not in (f.get("regions") or []):
            continue
        if FOREIGN_RX.search(t) or NON_ASCII_RX.search(t):
            continue
        if NON_FOOD_RX.search(t) and not PATHOGEN_RX.search(t):
            continue
        out.append(f)
    return out


_FOOD_IDX = {"ts": 0.0, "rows": []}


def _food_index(session):
    """The latest food-safety story list, read once per 10 minutes (it is a large JSON)."""
    from engine.narrative_index import _load_story_index
    if time.time() - _FOOD_IDX["ts"] > 600:
        _FOOD_IDX.update(ts=time.time(), rows=_load_story_index(session, arena="food"))
    return _FOOD_IDX["rows"]


def us_safety(session, fsni):
    """(scaled safety value, share of US food among the top stories, the US top stories)."""
    if fsni is None:
        return None, None, []
    top = sorted(_food_index(session), key=lambda x: -(x.get("score") or 0))[:SAFETY_TOP_N]
    tot = sum(max(0.0, x.get("score") or 0) for x in top)
    us = us_food_stories(top)
    if not tot:
        return round(fsni, 2), None, us
    share = sum(max(0.0, x.get("score") or 0) for x in us) / tot
    return round(fsni * (SAFETY_KEEP + (1 - SAFETY_KEEP) * share), 2), round(share, 2), us


# Themes see more than the index (28 Nov 2026): US food stories with real stakes that the index leaves out only
# because no national brand is named ("servers debate tip pooling", one LAX bar's tipping trick) still show where
# the industry's narratives are going. They count at half weight in the themes and never in the index.
THEME_ONLY_GATES = ("no US brand or US place named", "a single local business, not a national brand")
THEME_ONLY_WEIGHT = 0.5


def theme_only_rows(rows, session=None):
    """US stories with real stakes but no national brand (a tipping debate, one restaurant's fee): they can carry a
    narrative too. "Real stakes" = the news classifier reads them as food & drink trouble (by meaning); the old word
    list only until that classifier is trained."""
    cand = []
    for r in rows:
        if (r.get("weighted") or 0) > 0 or r.get("gate") not in THEME_ONLY_GATES:
            continue
        t = r.get("title") or ""
        if "US" not in (r.get("regions") or []) or FOREIGN_RX.search(t) or NON_ASCII_RX.search(t):
            continue
        cand.append(r)
    if not cand:
        return []
    keep = None
    try:
        from engine import stream as ST, stream_model as SM
        m = SM.current(session, "news")
        if m is not None and m.trouble is not None:
            sc = m.score(ST.encode([r["title"] for r in cand]))
            keep = [r for r, f, tr in zip(cand, sc["food"], sc["trouble"]) if f >= m.threshold and tr >= 0.5]
    except Exception as e:
        print(f"⚠️ no-brand stories (meaning): {e}")
    if keep is None:
        from engine.everyday import STAKE_RX
        keep = [r for r in cand if any(rx.search(r.get("title") or "") for rx in STAKE_RX.values())]
    return [{**r, "weighted": round(THEME_ONLY_WEIGHT * (r.get("score") or 0), 1), "theme_only": True} for r in keep]


def compute_reputation():
    session = SessionLocal()
    try:
        fsni = _latest_fsni(session)
        safety, us_share, _ = us_safety(session, fsni)
        if fsni is not None:
            print(f"🇺🇸 safety half: FSNI {fsni:.1f} × US food share {us_share} → {safety}")
        social, top = _social(session)
        try:                                                 # step 4: the narrative index takes the social half once proven
            from engine.impact import social_half
            v2 = social_half(session)
            if v2 is not None:
                social = v2
        except Exception as e:
            session.rollback()
            print(f"⚠️ narrative index error: {e}")
        if safety is None and social is None:
            return
        value = round(SAFETY_W * (safety or 0) + SOCIAL_W * (social or 0), 2) if safety is not None and social is not None \
            else round(safety if social is None else social, 2)
        try:
            from engine.attention import method_start, refresh
            since_rules = method_start(session)              # the current rules' start (21 Nov 2026: wider net)
            refresh(session)                                 # learned brands → brand lists
        except Exception as e:
            since_rules = METHOD_SINCE
            print(f"⚠️ method start error: {e}")
        since_rules = max(since_rules, index_start(session))
        normal = normal_level(session, since_rules)
        o, parts = outlook(session, value)
        session.add(ReputationTick(ts=time.time(), value=value, safety=safety, social=social, normal=normal,
                                   outlook=o, label=label_for(o), parts=json.dumps(parts), top=json.dumps(top)))
        session.commit()
        settle_due(session)
        try:
            from engine.sectors import compute_sectors, close_all
            compute_sectors(session, getattr(_social, "last_rows", []), safety)   # category info for companies
            close_all(session)                                                    # sector trading is retired
        except Exception as e:
            print(f"⚠️ sector stocks error: {e}")
        try:
            from engine import reality
            reality.log_signals(session, getattr(_social, "last_rows", []), value, o, label_for(o))
            reality.collect_in_background()          # pageviews + share prices, once a day
        except Exception as e:
            print(f"⚠️ reality check error: {e}")
        try:                                         # the beliefs the counting stories carry (engine/beliefs)
            from engine.beliefs import record as _beliefs
            # + the safety half's stories (recalls, outbreaks) and US no-brand stories with real stakes
            food = us_food_stories(sorted(_food_index(session),
                                          key=lambda x: -(x.get("score") or 0))[:SAFETY_TOP_N])
            safety_rows = [{"sid": f.get("sid"), "title": f.get("title"), "weighted": round(f.get("score") or 0, 1),
                            "company": f.get("company")} for f in food if (f.get("score") or 0) > 0]
            rows_ = getattr(_social, "last_rows", [])
            _beliefs(session, rows_ + theme_only_rows(rows_, session) + safety_rows)
        except Exception as e:
            session.rollback()
            print(f"⚠️ beliefs error: {e}")
        try:
            from engine.attention import record_rows
            record_rows(session, getattr(_social, "last_rows", []))   # ridicule + new brands (test, recorded only)
        except Exception as e:
            session.rollback()
            print(f"⚠️ attention error: {e}")
        try:
            from engine.attention import run_youtube_discovery
            run_youtube_discovery()                  # every 2 h: food-drama videos → attention layer + news searches
        except Exception as e:
            print(f"⚠️ youtube discovery error: {e}")
        try:
            from engine.spots import resolve
            resolve(session, getattr(_social, "last_rows", []))   # did a spotted brand make the news?
        except Exception as e:
            session.rollback()
            print(f"⚠️ spots error: {e}")
        print(f"🧭 Food Reputation Index {value:.1f} (safety {safety if safety is not None else '—'} · social "
              f"{social if social is not None else '—'}) | outlook {o if o is not None else '—'} {label_for(o) or ''}")
    finally:
        session.close()


def snapshot(session, days=7):
    start = index_start(session)
    rows = (session.query(ReputationTick).filter(ReputationTick.ts >= max(time.time() - days * DAY, start))
            .order_by(ReputationTick.ts).all())
    if not rows:
        return {"value": None, "series": [], "rules_since": start,
                "message": "no reading yet — the first comes with the next collector run"}
    last = rows[-1]
    ago = lambda h: next((r.value for r in reversed(rows) if r.ts <= last.ts - h * 3600), None)
    d24, d7 = ago(24), (rows[0].value if rows[0].ts <= last.ts - 6 * DAY else None)
    step = max(1, len(rows) // 300)
    return {"ts": last.ts, "value": last.value, "safety": last.safety, "social": last.social, "rules_since": start,
            "normal": last.normal, "change_24h": None if d24 is None else round(last.value - d24, 2),
            "change_7d": None if d7 is None else round(last.value - d7, 2),
            "outlook": last.outlook, "label": last.label, "parts": json.loads(last.parts or "{}"),
            "top": json.loads(last.top or "[]"),
            "weights": {"safety": SAFETY_W, "social": SOCIAL_W, "outlook": WEIGHTS},
            "series": [[r.ts, r.value, r.safety, r.social] for r in rows[::step]] + ([] if (len(rows) - 1) % step == 0
                                                                                     else [[last.ts, last.value, last.safety, last.social]])}


def for_company(session, sector=None, brand=None):
    """Live stories that touch the company's category or name it."""
    snap = snapshot(session, days=1)
    b = (brand or "").strip().lower().replace("’", "'")
    out = []
    for s in snap.get("top") or []:
        if (s.get("weighted") or 0) <= 0:          # only stories that really count in the index
            continue
        hit_brand = bool(b) and b in ((s.get("company") or "") + " " + s.get("title", "")).lower().replace("’", "'")
        hit_sector = bool(sector) and s.get("sector") == sector
        if hit_brand or hit_sector:
            out.append({**s, "match": "your brand" if hit_brand else "your category"})
    out.sort(key=lambda x: (x["match"] != "your brand", -x["weighted"]))
    return out


# ─────────────────────────────────────────────
# PROTECTION — pricing, buying, settling
# ─────────────────────────────────────────────
def _daily_means(rows):
    days = {}
    for ts, v in rows:
        days.setdefault(int(ts // DAY), []).append(v)
    return [sum(v) / len(v) for _, v in sorted(days.items())]


_DAILY = {}       # (table, day) → daily means, computed in the database and kept 6 h (database traffic)


def _daily_series(session, which):
    from sqlalchemy import func, cast, Integer
    hit = _DAILY.get(which)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    if which == "FRI":
        day = cast(ReputationTick.ts / DAY - 0.5, Integer)    # whole day number (floor on Postgres and SQLite)
        q = (session.query(day, func.avg(ReputationTick.value)).filter(ReputationTick.ts >= index_start(session))
             .group_by(day).order_by(day))
    else:
        day = cast(IndexTick.ts / DAY - 0.5, Integer)
        q = (session.query(day, func.avg(IndexTick.value)).filter(IndexTick.headlines.isnot(None))
             .group_by(day).order_by(day))
    series = [float(v) for _, v in q.all() if v is not None]
    _DAILY[which] = (time.time(), series)
    return series


def _future_shifts(session, days):
    """How the average over the next `days` differed from the level at the start, historically.
    Uses the FRI's own history once it has 2×days of it, else the FSNI's."""
    src, series = "FRI", _daily_series(session, "FRI")
    if len(series) < 2 * days + 5:
        src, series = "FSNI", _daily_series(session, "FSNI")
    shifts = [sum(series[i + 1:i + 1 + days]) / days - series[i] for i in range(len(series) - days - 1)]
    if len(shifts) >= 10:
        return shifts, f"{src} history ({len(series)} days)"
    sd = 3.0 * math.sqrt(days / 7)                     # provisional until there is enough history
    rnd = random.Random(42)
    return [rnd.gauss(0, sd) for _ in range(2000)], "provisional (not enough history yet)"


def quote(session, days=30, strike=None, cover=10000.0):
    snap = snapshot(session, days=1)
    level = snap.get("value")
    if level is None:
        return {"error": "no index reading yet"}
    normal = snap.get("normal") or level
    strike = float(strike) if strike is not None else round(normal + 10)
    shifts, basis = _future_shifts(session, days)
    sd = statistics.pstdev(shifts) or 1.0
    o = snap.get("outlook")
    tilt = 0.0 if o is None else (o - 50) / 50 * 0.5 * sd    # pressure building → higher expected average
    pays, hit = [], 0
    for s in shifts:
        avg = level + s + tilt
        f = max(0.0, min(1.0, (avg - strike) * PAY_PER_POINT))
        pays.append(f)
        hit += avg > strike
    exp = sum(pays) / len(pays)
    premium = cover * (exp * LOADING + FLOOR)
    return {"days": days, "strike": strike, "cover": cover, "level": level, "normal": snap.get("normal"),
            "outlook": o, "label": snap.get("label"),
            "chance_pays": round(100 * hit / len(shifts), 1), "expected_payout": round(cover * exp, 2),
            "premium": round(premium, 2), "premium_pct": round(100 * premium / cover, 2),
            "full_payout_at": strike + 1 / PAY_PER_POINT, "basis": basis,
            "terms": f"Pays if the Food Reputation Index averages above {strike:g} over the next {days} days: "
                     f"{int(PAY_PER_POINT * 100)}% of the cover per point above, full cover at "
                     f"{strike + 1 / PAY_PER_POINT:g} or more."}


def buy(session, user_id, days, strike, cover, sector=None, brand=None):
    q = quote(session, days, strike, cover)
    if q.get("error"):
        return q
    now = time.time()
    p = ProtectionPosition(user_id=user_id, sector=sector, brand=(brand or None) and brand[:60], notional=cover,
                           strike=q["strike"], start_ts=now, end_ts=now + days * DAY, premium=q["premium"])
    session.add(p)
    session.commit()
    return {"id": p.id, **q}


def average_between(session, a, b):
    vals = [r.value for r in session.query(ReputationTick.value)
            .filter(ReputationTick.ts >= a, ReputationTick.ts <= b).all()]
    return sum(vals) / len(vals) if vals else None


def settle_due(session):
    now = time.time()
    for p in session.query(ProtectionPosition).filter(ProtectionPosition.status == "OPEN",
                                                      ProtectionPosition.end_ts <= now).all():
        avg = average_between(session, p.start_ts, p.end_ts)
        if avg is None:
            continue
        p.average = round(avg, 2)
        p.payout = round(p.notional * max(0.0, min(1.0, (avg - p.strike) * PAY_PER_POINT)), 2)
        p.status, p.settled_at = "SETTLED", now
        print(f"🛡️ protection #{p.id} settled: average {avg:.1f} vs strike {p.strike:g} → payout {p.payout:,.0f}")
    session.commit()


def positions(session, user_id):
    out = []
    for p in (session.query(ProtectionPosition).filter(ProtectionPosition.user_id == user_id)
              .order_by(ProtectionPosition.start_ts.desc()).all()):
        live = p.average if p.status == "SETTLED" else average_between(session, p.start_ts, min(time.time(), p.end_ts))
        would = None if live is None else round(p.notional * max(0.0, min(1.0, (live - p.strike) * PAY_PER_POINT)), 2)
        out.append({"id": p.id, "sector": p.sector, "brand": p.brand, "cover": p.notional, "strike": p.strike,
                    "start": p.start_ts, "end": p.end_ts, "premium": p.premium, "status": p.status,
                    "average_so_far": None if live is None else round(live, 2),
                    "payout": p.payout if p.status == "SETTLED" else would})
    return out
