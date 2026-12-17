"""
Players' bets as a sign of a narrative heating up (6 Dec 2026) — RECORDED BEFORE TRUSTED.

Nothing players do moves a narrative, the index or a settlement (that would let them push what they bet on). But what
they bet is information: when players buy "yes, it tips" on the stories under a narrative, or "yes, another brand" on
the narrative itself, above what the news alone gives, they expect it to heat up. That lean is measured here:

  lean     the crowd's push on the price (story_market crowd_offset, in points), averaged over the narrative's open
           markets — its listed stories and its own bet — weighted by the units players hold. + = hotter than the news.
  players  how many different players hold a position in those markets.

A snapshot every SNAP_H hours per narrative on the board. SETTLE_D days later it is compared with what happened: did
the narrative gain more new stories in the SETTLE_D days after than in the SETTLE_D days before, and did it reach a new
brand? The report says whether narratives the players leaned into grew more often than the others. It is shown to
people as the players' view, never as our measurement, until the report shows it predicts something.
"""
import time

from sqlalchemy import Column, Float, Integer

from db.database import Base

SNAP_H = 3
SETTLE_D = 7
MIN_PLAYERS = 3              # a snapshot with fewer players says nothing about the crowd
HOT_POINTS = 5.0             # "leaning hot": the crowd pushed prices up by this many points or more
MIN_CASES = 30               # settled snapshots with enough players before the report gives a verdict


class CrowdHeat(Base):
    __tablename__ = "crowd_heat"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, index=True)
    ts        = Column(Float, nullable=False, index=True)
    lean      = Column(Float, nullable=True)      # points, unit-weighted over the open markets
    players   = Column(Integer, nullable=False)
    units     = Column(Float, nullable=False)
    markets   = Column(Integer, nullable=False)
    before    = Column(Integer, nullable=True)     # new stories in the SETTLE_D days before / after the snapshot
    after     = Column(Integer, nullable=True)
    new_brand = Column(Integer, nullable=True)     # 1 = it reached a brand it had not reached before, within SETTLE_D days


def _markets(session, belief_id):
    """The open markets of a narrative: its listed stories and its own open bet."""
    from db.models import Narrative
    from engine.beliefs import BeliefLink, _ids_into
    from engine.narrative_bets import NarrativeBet, RETIRED_KINDS
    ids = _ids_into(session, belief_id)
    sids = [s for (s,) in session.query(BeliefLink.sid).filter(BeliefLink.belief_id.in_(ids)).all()]
    # 17 Dec 2026: nobody opens story bets any more; positions still held on listed stories count until they settle
    listed = [s for (s,) in session.query(Narrative.sid).filter(Narrative.sid.in_(sids), Narrative.status == "LISTED").all()] if sids else []
    bets = [b for (b,) in session.query(NarrativeBet.id).filter(NarrativeBet.belief_id.in_(ids), NarrativeBet.status == "OPEN",
                                                                  NarrativeBet.kind.notin_(RETIRED_KINDS)).all()]
    return listed + bets


def heat_now(session, belief_id):
    """{lean, players, units, markets} for one narrative right now (lean None when nobody holds a position)."""
    from db.models import StoryMarket, StoryPosition
    ms = _markets(session, belief_id)
    if not ms:
        return {"lean": None, "players": 0, "units": 0.0, "markets": 0}
    off = {m.sid: m.crowd_offset or 0.0 for m in session.query(StoryMarket).filter(StoryMarket.sid.in_(ms)).all()}
    units, players = {}, set()
    for sid, uid, u in (session.query(StoryPosition.sid, StoryPosition.user_id, StoryPosition.units)
                        .filter(StoryPosition.sid.in_(ms), StoryPosition.status == "OPEN").all()):
        if (u or 0) > 0:
            units[sid] = units.get(sid, 0.0) + u
            players.add(uid)
    tot = sum(units.values())
    lean = sum(off.get(s, 0.0) * u for s, u in units.items()) / tot if tot else None
    return {"lean": None if lean is None else round(lean, 1), "players": len(players), "units": round(tot, 1), "markets": len(ms)}


def label(h):
    """The players' view in plain words, or None when too few play it."""
    if not h or h.get("lean") is None or h.get("players", 0) < MIN_PLAYERS:
        return None
    x = h["lean"]
    word = "hotter than the news shows" if x >= HOT_POINTS else "cooler than the news shows" if x <= -HOT_POINTS else "about where the news is"
    return f"Players' bets: {word} ({x:+.0f} points, {h['players']} players)"


def snapshot(session, now=None):
    from engine.beliefs import board_live
    now = now or time.time()
    last = {}
    for bid, ts in session.query(CrowdHeat.belief_id, CrowdHeat.ts).all():
        last[bid] = max(last.get(bid, 0), ts)
    n = 0
    for x in board_live(session, now, max_n=50)["narratives"]:
        if now - last.get(x["id"], 0) < SNAP_H * 3600:
            continue
        h = heat_now(session, x["id"])
        if not h["markets"]:
            continue
        session.add(CrowdHeat(belief_id=x["id"], ts=now, lean=h["lean"], players=h["players"], units=h["units"], markets=h["markets"]))
        n += 1
    if n:
        session.commit()
    return n


def settle(session, now=None):
    """Snapshots SETTLE_D days old: what the narrative did in the days after."""
    from engine.beliefs import BeliefLink, _ids_into, bkey
    now = now or time.time()
    d = SETTLE_D * 86400
    n = 0
    for c in session.query(CrowdHeat).filter(CrowdHeat.after.is_(None), CrowdHeat.ts <= now - d).all():
        rows = (session.query(BeliefLink.ts, BeliefLink.brand).filter(BeliefLink.belief_id.in_(_ids_into(session, c.belief_id))).all())
        c.before = sum(1 for t, _ in rows if c.ts - d <= t < c.ts)
        c.after = sum(1 for t, _ in rows if c.ts <= t < c.ts + d)
        known = {bkey(b) for t, b in rows if b and t < c.ts}
        c.new_brand = int(any(b and bkey(b) not in known for t, b in rows if c.ts <= t < c.ts + d))
        n += 1
    if n:
        session.commit()
    return n


def report(session):
    rows = (session.query(CrowdHeat).filter(CrowdHeat.after.isnot(None), CrowdHeat.players >= MIN_PLAYERS,
                                            CrowdHeat.lean.isnot(None)).all())

    def rate(rs, f):
        return round(sum(1 for r in rs if f(r)) / len(rs), 2) if rs else None
    hot = [r for r in rows if r.lean >= HOT_POINTS]
    rest = [r for r in rows if r.lean < HOT_POINTS]
    out = {"settled": len(rows), "hot": len(hot), "rest": len(rest),
           "grew_when_hot": rate(hot, lambda r: r.after > r.before), "grew_otherwise": rate(rest, lambda r: r.after > r.before),
           "new_brand_when_hot": rate(hot, lambda r: r.new_brand), "new_brand_otherwise": rate(rest, lambda r: r.new_brand)}
    if len(rows) < MIN_CASES or not hot or not rest:
        out["verdict"] = f"collecting — {len(rows)} settled snapshots with {MIN_PLAYERS}+ players, {MIN_CASES} needed"
    elif (out["grew_when_hot"] or 0) > (out["grew_otherwise"] or 0) + 0.1:
        out["verdict"] = "narratives the players leaned into grew more often — a usable early sign so far"
    else:
        out["verdict"] = "no clear sign yet: narratives the players leaned into did not grow more often"
    return out


def status(session):
    try:
        return {"snapshots": session.query(CrowdHeat).count(), **report(session)}
    except Exception as e:
        session.rollback()
        return {"error": str(e)[:160]}


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        CrowdHeat.__table__.create(bind=session.get_bind(), checkfirst=True)
        settle(session, now)
        return snapshot(session, now)
    finally:
        if own:
            session.close()
