"""
How far a narrative has reached, day by day (13 Dec 2026)
=========================================================
The narrative page's spread chart: one line for everything it has reached so far (news outlets + Bluesky posts) and bars
underneath for how much it grew each day, with a smoothed line through them. Taking off = bars growing and the line bending
up; the tallest smoothed bar = the moment it spread fastest (the tipping point, where the line is steepest); running out of
steam = bars shrinking while the line flattens.

  outlets   each story's outlet count is read from every stored reading and kept per day (StoryReach: its highest count
            that day). A narrative's outlets on a day = the sum, over its stories, of the most outlets each had reached by
            then — so the line never goes down. A story with no reading kept counts as 1 outlet from the day it was read.
  posts     Bluesky posts the stream gate kept as being about one of its stories (story_posts, current gate), by day.

record() runs with every collector run (the latest readings); backfill() once reads every stored reading since the start.
"""

import json
import math
import time

from sqlalchemy import Column, Float, Integer, String

from db.database import Base

DAY = 86400
BACKFILL_V = "reach-backfill-1"
SMOOTH = 3
WEEKS_AFTER_D = 90
_state = {"running": False, "last_error": None, "backfilled": None}


class StoryReach(Base):
    """A story's highest outlet count on one (UTC) day."""
    __tablename__ = "story_reach"

    sid     = Column(String(16), primary_key=True)
    day     = Column(Integer, primary_key=True)
    outlets = Column(Integer, nullable=False)
    ts      = Column(Float, nullable=True)


def _table(session):
    try:
        StoryReach.__table__.create(bind=session.get_bind(), checkfirst=True)
    except Exception:
        session.rollback()


def _collect(acc, ts, stories):
    d = int(ts // DAY)
    for x in stories or []:
        sid, o = x.get("sid"), x.get("outlets") or 0
        if sid and o > 0:
            k = (str(sid)[:16], d)
            if o > acc.get(k, (0, 0))[0]:
                acc[k] = (int(o), ts)


def _write(session, acc):
    if not acc:
        return 0
    have = {}
    sids = list({s for s, _ in acc})
    days = list({d for _, d in acc})
    for i in range(0, len(sids), 500):
        for r in session.query(StoryReach).filter(StoryReach.sid.in_(sids[i:i + 500]), StoryReach.day.in_(days)).all():
            have[(r.sid, r.day)] = r
    n = 0
    for (sid, d), (o, ts) in acc.items():
        r = have.get((sid, d))
        if r is None:
            session.add(StoryReach(sid=sid, day=d, outlets=o, ts=ts))
            n += 1
        elif o > r.outlets:
            r.outlets, r.ts = o, ts
            n += 1
    session.commit()
    return n


def _latest_readings(session, since):
    """(ts, stories) for the readings made since `since`: every arena's, and the food-safety index's."""
    import sqlalchemy as sa
    from db.models import ArenaReading
    out = [(ts, json.loads(idx or "[]")) for ts, idx in session.query(ArenaReading.ts, ArenaReading.story_index)
           .filter(ArenaReading.ts >= since).all()]
    for ts, h in session.execute(sa.text("SELECT ts, headlines FROM index_ticks WHERE ts >= :t AND headlines LIKE :p"),
                                 {"t": since, "p": '%"story_index"%'}).fetchall():
        try:
            out.append((float(ts), (json.loads(h) or {}).get("story_index") or []))
        except Exception:
            continue
    return out


def record(session, now=None):
    """With every collector run: the readings made since the last one recorded (at most a day back) → outlets per day."""
    from sqlalchemy import func
    now = now or time.time()
    _table(session)
    last = session.query(func.max(StoryReach.ts)).scalar()
    since = max(now - DAY, (last or 0) - 60)
    acc = {}
    for ts, stories in _latest_readings(session, since):
        _collect(acc, ts, stories)
    return _write(session, acc)


def backfill(session):
    """Once: every stored reading (one every 3 h per arena; the food-safety index's every 12th) → StoryReach."""
    import sqlalchemy as sa
    from engine.attention import method_start_of
    from engine.readings import sampled
    _table(session)
    from db.models import MethodStart
    if session.query(MethodStart).filter(MethodStart.version == BACKFILL_V).first():
        _state["backfilled"] = True
        return 0
    acc = {}
    for ts, _arena, idx in sampled(session, None, 0.0, 3 * 3600):
        try:
            _collect(acc, ts, json.loads(idx or "[]"))
        except Exception:
            continue
    ids = [r[0] for r in session.execute(sa.text("SELECT id FROM index_ticks WHERE headlines LIKE :p ORDER BY ts"),
                                         {"p": '%"story_index"%'}).fetchall()]
    for i in ids[::12] + ids[-1:]:
        row = session.execute(sa.text("SELECT ts, headlines FROM index_ticks WHERE id = :i"), {"i": i}).fetchone()
        try:
            _collect(acc, float(row[0]), (json.loads(row[1]) or {}).get("story_index") or [])
        except Exception:
            continue
    n = _write(session, acc)
    method_start_of(session, BACKFILL_V)              # written once: the backfill is done
    _state["backfilled"] = True
    print(f"📈 reach: {n} story-days read from the stored readings")
    return n


def run(session_factory=None, now=None):
    """Collector hook: the latest readings now; the backfill once, in the background."""
    if session_factory is None:
        from db.database import SessionLocal as session_factory
    s = session_factory()
    try:
        record(s, now)
    except Exception as e:
        s.rollback()
        _state["last_error"] = str(e)[:200]
        print(f"⚠️ reach: {e}")
    finally:
        s.close()
    if _state["backfilled"] or _state["running"]:
        return
    _state["running"] = True
    import threading

    def work():
        s2 = session_factory()
        try:
            backfill(s2)
        except Exception as e:
            s2.rollback()
            _state["last_error"] = str(e)[:200]
            print(f"⚠️ reach backfill: {e}")
        finally:
            s2.close()
            _state["running"] = False
    threading.Thread(target=work, name="reach-backfill", daemon=True).start()


# ───────────────────────────── the curve ─────────────────────────────
def _posts_by_day(session, sids):
    try:
        from engine.stream_match import StoryPost, GATE_V
    except Exception:
        return {}
    out = {}
    for i in range(0, len(sids), 500):
        for (ts,) in session.query(StoryPost.ts).filter(StoryPost.sid.in_(sids[i:i + 500]), StoryPost.about == 1,
                                                       StoryPost.v == GATE_V).all():
            d = int(ts // DAY)
            out[d] = out.get(d, 0) + 1
    return out


def curve(session, links, first_ts=None, now=None, now_is=None):
    """links: (sid, ts) of the narrative's stories. → the spread chart's data, or None without stories."""
    now = now or time.time()
    links = [(str(s)[:16], t) for s, t in links if s]
    if not links:
        return None
    _table(session)
    sids = list({s for s, _ in links})
    seen = {}
    for i in range(0, len(sids), 500):
        for sid, d, o in session.query(StoryReach.sid, StoryReach.day, StoryReach.outlets).filter(
                StoryReach.sid.in_(sids[i:i + 500])).all():
            seen.setdefault(sid, {})[d] = o
    link_day = {}
    for s, t in links:
        link_day[s] = min(link_day.get(s, 10 ** 9), int(t // DAY))
    posts = _posts_by_day(session, sids)
    day0 = min(list(link_day.values()) + [min(d) for d in seen.values() if d] + ([int(first_ts // DAY)] if first_ts else []))
    today = int(now // DAY)
    n = max(1, today - day0 + 1)
    # each story: the most outlets it had reached by each day (1 from the day it was read, if no reading was kept)
    out_cum = [0] * n
    for s in sids:
        days = dict(seen.get(s) or {})
        if not days:
            days = {link_day[s]: 1}
        best = 0
        for k in range(n):
            best = max(best, days.get(day0 + k, 0))
            out_cum[k] += best
    post_new = [posts.get(day0 + k, 0) for k in range(n)]
    total, run_posts = [], 0
    for k in range(n):
        run_posts += post_new[k]
        total.append(out_cum[k] + run_posts)
    new = [total[0]] + [total[k] - total[k - 1] for k in range(1, n)]
    unit, step = ("day", 1) if n <= WEEKS_AFTER_D else ("week", 7)
    starts = [(day0 + k) * DAY for k in range(n)]
    if step == 7:                                   # weeks counted back from today, so the last bar is this week
        off = n % 7
        cut = ([0] if off else []) + list(range(off, n, 7))
        ends = cut[1:] + [n]
        new = [sum(new[a:b]) for a, b in zip(cut, ends)]
        total = [total[b - 1] for b in ends]
        starts = [starts[a] for a in cut]
    m = len(new)
    smooth = [round(sum(new[max(0, i - 1):i + 2]) / len(new[max(0, i - 1):i + 2]), 2) for i in range(m)]
    fast = max(range(m), key=lambda i: smooth[i]) if any(new) else None
    if fast is not None:                            # the busiest burst (smoothed), pinned to its biggest day
        fast = max(range(max(0, fast - 1), min(m, fast + 2)), key=lambda i: new[i])
    # "fastest" only when it stands out: its smoothed growth at least twice the usual (median) growth, and 3+ new
    usual = sorted(smooth)[m // 2]
    clear = fast is not None and smooth[fast] >= 2 * max(usual, 0.5) and new[fast] >= 3
    last3, prev3 = sum(new[-3:]) if unit == "day" else None, sum(new[-6:-3]) if unit == "day" else None
    outlets_now, posts_now = out_cum[-1], sum(post_new)
    fmt = lambda t: time.strftime("%-d %b", time.gmtime(t))
    parts = [f"Reached {outlets_now} news outlet{'s' if outlets_now != 1 else ''}"
             + (f" and {posts_now} Bluesky post{'s' if posts_now != 1 else ''}" if posts_now else "")
             + f" since {fmt(day0 * DAY)}."]
    if clear:
        parts.append(f"Spread fastest {'in the week of' if unit == 'week' else 'around'} {fmt(starts[fast])}"
                     + (" — that is now." if fast >= m - 2 else "."))
    elif m > 7:
        parts.append("No clear burst: it has grown at a fairly even pace.")
    if last3 is not None and m > 6:
        parts.append(f"{last3} new in the last 3 days ({prev3} the 3 days before).")
    if now_is:
        parts.append(f"Now: {now_is}.")
    return {"unit": unit, "starts": starts, "total": total, "new": new, "smooth": smooth,
            "fastest_i": fast if clear else None, "outlets": outlets_now, "posts": posts_now,
            "last_3": last3, "prev_3": prev3, "reading": " ".join(parts)}


def status(session):
    _table(session)
    return {"story_days": session.query(StoryReach).count(), "backfilled": _state["backfilled"],
            "backfill_running": _state["running"], "last_error": _state["last_error"]}
