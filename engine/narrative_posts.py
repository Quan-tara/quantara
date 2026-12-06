"""
The people carrying a narrative (framework step 3, 6 Dec 2026) — the ONE collector of social posts for narratives.

Every READ_EVERY_H, for the live narratives (engine/beliefs), the latest Bluesky posts with the narrative's core phrases
(engine/narrative_life terms, e.g. "shrinkflation", "price gouging") go through the same AI gate as story posts
(engine/relevance.about_belief): only posts that express, argue about or react to the belief are kept. Everything that
reads people for a narrative reads these rows and nothing else:

  engine/communities   who carries it — which communities, crossings, bridges
  engine/meaning       how they feel and what they intend to do (7 dimensions)
  engine/celebrity     reach and famous accounts (the gated posts only)
  engine/narrative_bets "Will it cross over?"

Posts the gate turned down are kept too (about = 0), so they are never asked about again and the automatic checks
can sample both sides. Unchecked posts are never stored: when the AI is down the narrative waits for the next round.
"""
import json
import time
from datetime import datetime

from sqlalchemy import Column, Float, Integer, String, Text, UniqueConstraint

from db.database import Base

READ_EVERY_H = 6
MAX_PER_RUN = 4
HOURS = 48
PAGES = 2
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


def _ts(p):
    s = p.get("indexedAt") or (p.get("record") or {}).get("createdAt")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _due(session, now):
    from engine import beliefs as B
    from engine.narrative_life import BeliefTerms
    live = session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.last_ts >= now - 30 * 86400).all()
    if not live:
        return [], {}
    terms = {t.belief_id: t for t in session.query(BeliefTerms).filter(BeliefTerms.belief_id.in_([b.id for b in live])).all()}
    recent = {bid for (bid,) in session.query(NarrativeRead.belief_id).filter(NarrativeRead.ts >= now - READ_EVERY_H * 3600,
                                                                              NarrativeRead.status != "UNCHECKED").all()}
    due = [b for b in sorted(live, key=lambda b: -b.last_ts) if b.id not in recent]
    return due[:MAX_PER_RUN], terms


def read_one(session, b, queries, now, search, gate):
    """Search, gate, store. → (found, kept) or raises."""
    raw = {}
    for q in queries:
        for p in search(q):
            if p.get("uri") and (p.get("author") or {}).get("did"):
                raw.setdefault(p["uri"], (p, q))
    have = {u for (u,) in session.query(NarrativePost.uri).filter(NarrativePost.belief_id == b.id,
                                                                  NarrativePost.uri.in_(list(raw) or ["-"])).all()}
    new = [(p, q) for u, (p, q) in raw.items() if u not in have]
    if not new:
        return len(raw), 0
    texts = [((p.get("record") or {}).get("text") or "") for p, _ in new]
    flags = gate(b.id, b.claim, texts)
    if flags is None:
        raise LookupError("AI gate unavailable")
    kept = 0
    for (p, q), t, ok in zip(new, texts, flags):
        if ok is None:
            continue                                  # not judged yet: asked next round, never stored unchecked
        a = p.get("author") or {}
        session.add(NarrativePost(belief_id=b.id, uri=p["uri"][:200], did=a["did"][:80], handle=(a.get("handle") or "")[:120],
                                  ts=_ts(p) or now, seen_ts=now, text=t[:300], query=q[:80], about=1 if ok else 0,
                                  eng=(p.get("likeCount") or 0) + 2 * ((p.get("repostCount") or 0) + (p.get("quoteCount") or 0))))
        kept += bool(ok)
    return len(raw), kept


def run(session=None, now=None, search=None, gate=None, lookup=None):
    """Called from the collector. Reads up to MAX_PER_RUN narratives not read in the last READ_EVERY_H."""
    from engine import beliefs as B
    if not B.enabled():
        return 0
    from engine import social as S
    if search is None:
        if not S.configured() or time.time() < S._state.get("blocked_until", 0):
            return 0
        from engine.voices import _search_posts
        search = lambda q: _search_posts(f'"{q}"', hours=HOURS, pages=PAGES)
    if gate is None:
        from engine.relevance import about_belief as gate
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        due, terms = _due(session, now)
        try:
            from engine.narrative_life import ensure_terms
            if any(b.id not in terms for b in due):
                ensure_terms(session, [b for b in due if b.id not in terms], now)
                due, terms = _due(session, now)
        except Exception as e:
            print(f"⚠️ narrative terms: {e}")
        done = 0
        for b in due:
            t = terms.get(b.id)
            queries = json.loads(t.history or "[]") if t else []
            if not queries:
                session.add(NarrativeRead(belief_id=b.id, ts=now, status="NO_TERMS"))
                continue
            try:
                found, kept = read_one(session, b, queries, now, search, gate)
                session.add(NarrativeRead(belief_id=b.id, ts=now, found=found, kept=kept, status="OK"))
                session.commit()
                done += 1
            except LookupError as e:
                session.rollback()
                session.add(NarrativeRead(belief_id=b.id, ts=now, status="UNCHECKED", error=str(e)[:200]))
            except Exception as e:
                session.rollback()
                session.add(NarrativeRead(belief_id=b.id, ts=now, status="ERROR", error=str(e)[:200]))
                print(f"⚠️ narrative posts {b.name}: {e}")
            try:                                     # reach and famous accounts, from the gated posts only
                from engine.celebrity import record_narrative
                rows = posts(session, [b.id], now - HOURS * 3600, now + 1)
                record_narrative(session, b.id, {"handles": [r.handle for r in rows], "engagement": [r.eng for r in rows]},
                                 now, lookup=lookup)
            except Exception as e:
                print(f"⚠️ celebrity {b.name}: {e}")
        session.query(NarrativePost).filter(NarrativePost.seen_ts < now - KEEP_DAYS * 86400, NarrativePost.about == 0).delete()
        session.commit()
        if done:
            print(f"🗣️ narrative posts: {done} narrative{'s' if done != 1 else ''} read")
        return done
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
    return {"reads_24h": by, "kept_24h": sum(r.kept or 0 for r in rows), "found_24h": sum(r.found or 0 for r in rows),
            "gate_error": _state.get("last_error")}
