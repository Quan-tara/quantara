"""
Tipping, the scientific version (29 Nov 2026) — RECORDED ONLY
==============================================================
"Will it tip?" is settled by a practical rule (outlets + talk). This module watches for the tipping point
itself, as complexity science describes it, so the two can be compared once enough stories have finished.

Every 3-hourly timeline reading of a story (engine/measures.py) gets an assessment:

  * loop balance — the reinforcing loop (contagion: each new outlet / post brings more) against the balancing
    loops (fatigue: coverage stops; company response: apology, reversal, action…):
      R_news   new outlets in the last 24 h ÷ new outlets in the 24 h before (smoothed, like an epidemic's R)
      R_talk   the same for Bluesky posts about the story
      brake    the strongest company response so far (reversal / apology / action count as a brake)
      dominance "reinforcing" | "balancing" | "even"
  * early warning — critical slowing down: in the last few readings the growth swings more (variance) and
    changes more slowly (lag-1 autocorrelation) than before. Shorter window than measures.early_warning
    (stories live 3–5 days).
  * transition — the first reading where the learned tipping signal fires (engine/tipping_signal: new outlets in
    the last 12 h speeding up against the day before, K and M learned on earlier days and kept only when they held up
    on later ones) and no strong brake yet. Stamped once. (13 Dec 2026 — the hand-set rule it replaces, "R ≥ 1 for
    two readings in a row", caught 20% of the stories that tipped and fired on 29% of the others.)

Nothing here changes scores, the index, listing, bets or prices. report() compares "transition detected"
with the practical rule on finished stories: earlier? fewer misses? fewer false alarms?
"""
import json
import statistics
import time

from sqlalchemy import Boolean, Column, Float, Integer, String

from db.database import Base

EW_WINDOW = 4              # readings per early-warning window (≈ 12 h each)
STRONG_BRAKES = ("reversal", "apology", "action")
PER_DAY = 8                # readings per day at one every 3 h


class StoryTransition(Base):
    """One assessment per timeline reading (recorded only)."""
    __tablename__ = "story_transitions"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    sid        = Column(String(16), nullable=False, index=True)
    ts         = Column(Float, nullable=False, index=True)
    r_news     = Column(Float, nullable=True)
    r_talk     = Column(Float, nullable=True)
    new_24h    = Column(Integer, nullable=True)
    posts_24h  = Column(Integer, nullable=True)
    brake      = Column(String(12), nullable=True)      # strongest company response so far
    dominance  = Column(String(12), nullable=True)      # reinforcing / balancing / even
    ew_rising  = Column(Boolean, nullable=True)         # early warning: variance and autocorrelation both rising
    transition = Column(Boolean, nullable=False, default=False)   # True on the reading where it was first detected


def _r(recent, before):
    return round((recent + 0.5) / (before + 0.5), 2)


def _ac1(v):
    if len(v) < 3 or statistics.pvariance(v) == 0:
        return 0.0
    m = statistics.mean(v)
    return sum((v[i] - m) * (v[i - 1] - m) for i in range(1, len(v))) / sum((x - m) ** 2 for x in v)


def early_warning(growth, window=EW_WINDOW):
    if len(growth) < 2 * window:
        return None
    now_, before = growth[-window:], growth[-2 * window:-window]
    return statistics.pvariance(now_) > statistics.pvariance(before) and _ac1(now_) > _ac1(before)


def _outlets_at(points, t):
    v = None
    for p in points:
        if p["ts"] > t:
            break
        v = p.get("outlets") or 0
    return v


def assess(points, responses=(), rule=None):
    """points: timeline readings (oldest first) with ts, outlets, posts. responses: company response kinds so far.
    rule: the tipping signal's K and M (engine/tipping_signal) — 13 Dec 2026: "reinforcing" now means that signal
    fired (new outlets in 12 h speeding up against the day before), learned from history instead of set by hand."""
    if len(points) < 2:
        return None
    outs = [p.get("outlets") or 0 for p in points]
    posts = [p.get("posts") or 0 for p in points]
    k = min(PER_DAY, len(points) - 1)
    new_now = max(0, outs[-1] - outs[-1 - k])
    new_before = max(0, outs[-1 - k] - outs[max(0, len(outs) - 1 - 2 * k)]) if len(outs) > k + 1 else 0
    # Bluesky "posts" is already a 24 h count: compare it with the count a day earlier
    p_now, p_before = posts[-1], posts[-1 - k]
    r_news, r_talk = _r(new_now, new_before), _r(p_now, p_before)
    order = ["reversal", "apology", "action", "denial", "statement"]
    brake = next((b for b in order if b in set(responses)), None)
    strong = brake in STRONG_BRAKES
    from engine.tipping_signal import fires, DEFAULT
    rule = rule or DEFAULT
    t = points[-1]["ts"]
    o12, o36 = _outlets_at(points, t - 12 * 3600), _outlets_at(points, t - 36 * 3600)
    signal = (o12 is not None and o36 is not None and
              fires(max(0, outs[-1] - o12), max(0, o12 - o36), rule["k"], rule["m"]))
    if signal and not strong:
        dom = "reinforcing"
    elif strong or (new_now == 0 and p_now <= p_before):
        dom = "balancing"
    else:
        dom = "even"
    growth = [b - a for a, b in zip(outs, outs[1:])]
    return {"r_news": r_news, "r_talk": r_talk, "new_24h": new_now, "posts_24h": p_now, "brake": brake,
            "dominance": dom, "ew_rising": early_warning(growth)}


def record(session, sid, now=None):
    """Assess the latest timeline reading of a story and store it; stamp the transition once."""
    from db.models import CompanyResponse, StoryTimeline
    now = now or time.time()
    pts = [{"ts": p.ts, "outlets": p.outlets, "posts": p.posts}
           for p in session.query(StoryTimeline).filter(StoryTimeline.sid == sid).order_by(StoryTimeline.ts).all()]
    if len(pts) < 2:
        return None
    last = session.query(StoryTransition.ts).filter(StoryTransition.sid == sid).order_by(StoryTransition.ts.desc()).first()
    if last and last[0] >= pts[-1]["ts"]:
        return None                                  # this reading is assessed already
    resp = [k for (k,) in session.query(CompanyResponse.kind).filter(CompanyResponse.sid == sid,
                                                                       CompanyResponse.ts <= pts[-1]["ts"]).all()]
    from engine.tipping_signal import current as _rule
    a = assess(pts, resp, _rule(session))
    if not a:
        return None
    already = session.query(StoryTransition).filter(StoryTransition.sid == sid, StoryTransition.transition.is_(True)).first()
    hit = not already and a["dominance"] == "reinforcing"         # the learned signal fires once: that is the point
    session.add(StoryTransition(sid=sid, ts=pts[-1]["ts"], transition=bool(hit), **a))
    if hit:
        print(f"🌀 Tipping point detected (recorded only)  {sid}  R news {a['r_news']} · talk {a['r_talk']}")
    return a


def for_story(session, sid):
    rows = session.query(StoryTransition).filter(StoryTransition.sid == sid).order_by(StoryTransition.ts).all()
    if not rows:
        return None
    last = rows[-1]
    t = next((r for r in rows if r.transition), None)
    return {"r_news": last.r_news, "r_talk": last.r_talk, "dominance": last.dominance, "brake": last.brake,
            "ew_rising": last.ew_rising, "readings": len(rows), "transition_at": t.ts if t else None}


def report(session):
    """Scientific signal vs. the practical rule, on finished 'Will it tip?' stories."""
    from db.models import Narrative
    out = {"stories": 0, "both": 0, "rule_only": 0, "signal_only": 0, "neither": 0, "lead_h": [], "cases": []}
    for n in session.query(Narrative).filter(Narrative.status.in_(["TIPPED", "FADED", "CLOSED", "EXPIRED"])).all():
        snap = json.loads(n.snapshot or "{}")
        b = snap.get("bet") or {}
        if b.get("kind") != "tip":
            continue
        t = (session.query(StoryTransition).filter(StoryTransition.sid == n.sid, StoryTransition.transition.is_(True)).first())
        has_rows = session.query(StoryTransition.id).filter(StoryTransition.sid == n.sid).first()
        if not has_rows:
            continue                                   # listed before the recording started
        tipped = bool(b.get("tipped"))
        out["stories"] += 1
        key = "both" if tipped and t else "rule_only" if tipped else "signal_only" if t else "neither"
        out[key] += 1
        lead = round((b["tipped_at"] - t.ts) / 3600, 1) if tipped and t and b.get("tipped_at") else None
        if lead is not None:
            out["lead_h"].append(lead)
        out["cases"].append({"sid": n.sid, "title": n.title, "viral": bool(b.get("viral")), "tipped": tipped,
                             "transition_at": t.ts if t else None, "tipped_at": b.get("tipped_at"), "lead_h": lead})
    lh = out.pop("lead_h")
    out["median_lead_h"] = statistics.median(lh) if lh else None
    out["note"] = ("lead_h > 0: the tipping point was detected that many hours before the rule settled the story. "
                   "signal_only = false alarms of the signal (or misses of the rule); rule_only = misses of the signal.")
    return out
