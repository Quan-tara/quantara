"""
The people carrying a narrative (framework step 3, 6 Dec 2026) — the narrative posts every other part reads.

Since 6 Dec 2026 (later the same day) the posts come from EVERY public Bluesky post (engine/stream), matched to the
narrative by meaning (engine/stream_match) and kept only when the AI gate (engine/relevance.about_belief) reads them as
expressing, arguing about or reacting to the belief. No search words. Everything that reads people for a narrative reads
these rows and nothing else:

  engine/communities    who carries it — communities, crossings, bridges
  engine/meaning        how they feel and what they intend to do (7 dimensions)
  engine/celebrity      reach and famous accounts
  engine/narrative_bets "Will it cross over?"

Posts the gate turned down are kept too (about = 0) with their similarity, so the matching line can be calibrated from
the gate's verdicts and the automatic checks can sample both sides. Unchecked posts are never stored.
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text, UniqueConstraint

from db.database import Base

READ_EVERY_H = 6             # reach and famous accounts: once per narrative in this many hours
MAX_PER_RUN = 4
HOURS = 48
KEEP_DAYS = 60


class NarrativePost(Base):
    __tablename__ = "narrative_posts"
    __table_args__ = (UniqueConstraint("belief_id", "uri", name="uq_narrative_post"),)

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, index=True)
    uri       = Column(String(200), nullable=False)
    did       = Column(String(80), nullable=False, index=True)
    handle    = Column(String(120), nullable=True)
    ts        = Column(Float, nullable=False, index=True)          # when it was posted
    seen_ts   = Column(Float, nullable=False)                      # when we read it
    text      = Column(Text, nullable=True)
    eng       = Column(Integer, nullable=True)                     # likes + 2 × (reposts + quotes)
    about     = Column(Integer, nullable=False)                    # 1 = the gate kept it, 0 = turned down
    query     = Column(String(80), nullable=True)
    sim       = Column(Float, nullable=True)                       # meaning similarity to the narrative when matched
    explore   = Column(Integer, nullable=True)                     # 1 = sent to the gate from just below the line


class NarrativeRead(Base):
    """One reading of one narrative (also when nothing was found), so the schedule and the page know it was read."""
    __tablename__ = "narrative_reads"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, index=True)
    ts        = Column(Float, nullable=False, index=True)
    found     = Column(Integer, nullable=True)
    kept      = Column(Integer, nullable=True)
    status    = Column(String(12), nullable=False, default="OK")   # OK | UNCHECKED | ERROR | NO_TERMS
    error     = Column(String(200), nullable=True)


def run(session=None, now=None, lookup=None):
    """Called from the collector: match new stream posts to narratives (engine/stream_match), record the reading,
    and reach / famous accounts from the kept posts (engine/celebrity)."""
    from engine import beliefs as B
    if not B.enabled():
        return 0
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        from engine.stream_match import run as match
        res = match(session, now).get("narratives") or {}
        touched = {bid for (bid,) in session.query(NarrativePost.belief_id).filter(NarrativePost.seen_ts == now).all()}
        for bid in touched:
            rows = session.query(NarrativePost).filter(NarrativePost.belief_id == bid, NarrativePost.seen_ts == now).all()
            session.add(NarrativeRead(belief_id=bid, ts=now, found=len(rows), kept=sum(r.about for r in rows), status="OK"))
        from engine.celebrity import CelebTick
        last = {bid for (bid,) in session.query(CelebTick.belief_id).filter(CelebTick.kind == "narrative",
                                                                           CelebTick.ts >= now - READ_EVERY_H * 3600).all()}
        for bid in list(touched)[:MAX_PER_RUN]:
            if bid in last:
                continue
            try:
                from engine.celebrity import record_narrative
                rows = posts(session, [bid], now - HOURS * 3600, now + 1)
                record_narrative(session, bid, {"handles": [r.handle for r in rows if r.handle],
                                                "engagement": [r.eng for r in rows if r.handle]}, now, lookup=lookup)
            except Exception as e:
                print(f"⚠️ celebrity {bid}: {e}")
        try:                                          # famous people named in the narratives' headlines (once a day)
            from engine.celebrity import headlines
            headlines(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ celebrity headlines: {e}")
        session.query(NarrativePost).filter(NarrativePost.seen_ts < now - KEEP_DAYS * 86400, NarrativePost.about == 0,
                                            NarrativePost.sim.is_(None)).delete()
        session.commit()
        if res.get("sent"):
            print(f"🗣️ narrative posts: {res['sent']} sent to the gate, {res['kept']} kept (line {res.get('threshold')}, {res.get('threshold_by')})")
        return res.get("kept", 0)
    finally:
        if own:
            session.close()


def posts(session, belief_ids, since, until=None):
    """The gated posts of these narratives in [since, until), oldest first, one per post."""
    q = session.query(NarrativePost).filter(NarrativePost.belief_id.in_(list(belief_ids)), NarrativePost.about == 1,
                                            NarrativePost.ts >= since)
    if until:
        q = q.filter(NarrativePost.ts < until)
    seen, out = set(), []
    for r in q.order_by(NarrativePost.ts).all():
        if r.uri not in seen:
            seen.add(r.uri)
            out.append(r)
    return out


def status(session, now=None):
    now = now or time.time()
    rows = session.query(NarrativeRead).filter(NarrativeRead.ts >= now - 86400).all()
    by = {}
    for r in rows:
        by[r.status] = by.get(r.status, 0) + 1
    from engine.relevance import _state
    try:
        from engine.stream import status as st
        stream = st(session, now)
    except Exception as e:
        stream = {"error": str(e)[:120]}
    return {"stream": stream, "reads_24h": by, "kept_24h": sum(r.kept or 0 for r in rows), "found_24h": sum(r.found or 0 for r in rows),
            "gate_error": _state.get("last_error")}
