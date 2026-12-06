"""
Celebrities and reach (29 Nov 2026) — network theory + Shiller — RECORDED ONLY
=================================================================================
Shiller: narratives travel with famous names attached. Network research adds a warning: a big account gives REACH
(a post seen by millions), but whether it SPREADS is unpredictable (Bakshy et al. 2011, Goel et al. 2016), and
changing behaviour — a boycott — usually needs many ordinary people reinforcing each other (Centola; Watts & Dodds).
So reach is measured on its own, next to the person-to-person spread we already measure, and gets a weight only if
the data shows it matters:

  stories     from the Bluesky spread check of listed stories (engine/bridges): the posting accounts' followers →
              reach (sum), biggest account, accounts with NOTABLE+ and CELEB+ followers
  narratives  from the posts read for the emotion curve (engine/emotion, every 6 h): the authors' follower counts
              (Bluesky profiles) → the same numbers, per narrative and over time
  headlines   a famous person named in the narrative's headlines (AI, once a day) — a celebrity can attach without
              posting on Bluesky at all

report(): after a celebrity attached, does a narrative gain more new stories than after readings without one? Do
listed stories with a celebrity among their posters tip more often? Never a trigger on its own: one big account must
not be able to move the index (it could be bought).
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

NOTABLE = 100_000
CELEB = 500_000
TOP_AUTHORS = 25
HEADLINE_EVERY_H = 24


class CelebTick(Base):
    __tablename__ = "celeb_ticks"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    kind      = Column(String(10), nullable=False, index=True)     # narrative | headlines
    belief_id = Column(Integer, nullable=True, index=True)
    ts        = Column(Float, nullable=False, index=True)
    posts     = Column(Integer, nullable=True)
    reach     = Column(Integer, nullable=True)       # followers of the (top) posting accounts, summed
    biggest   = Column(Integer, nullable=True)
    notable   = Column(Integer, nullable=True)       # accounts with NOTABLE+ followers
    celebs    = Column(Text, nullable=True)          # JSON [{"handle", "name", "followers"}] with CELEB+ followers, or names from headlines


def from_posts(handles, engagement, lookup):
    """Reach numbers from one search result: the TOP_AUTHORS most engaged authors' follower counts."""
    eng = {}
    for h, e in zip(handles, engagement or [0] * len(handles)):
        if h:
            eng[h] = eng.get(h, 0) + (e or 0) + 1
    top = [h for h, _ in sorted(eng.items(), key=lambda x: -x[1])[:TOP_AUTHORS]]
    prof = lookup(top) if top else {}
    fol = {h: (prof.get(h) or {}).get("followers") or 0 for h in top}
    celebs = [{"handle": h, "name": (prof.get(h) or {}).get("name") or h, "followers": f}
              for h, f in sorted(fol.items(), key=lambda x: -x[1]) if f >= CELEB]
    return {"reach": sum(fol.values()), "biggest": max(fol.values(), default=0),
            "notable": sum(1 for f in fol.values() if f >= NOTABLE), "celebs": celebs}


def record_narrative(session, belief_id, res, now, lookup=None):
    """Called by engine/emotion after it searched the narrative's posts."""
    if lookup is None:
        from engine.social import profiles as lookup
    handles = res.get("handles") or []
    if not handles:
        return None
    r = from_posts(handles, res.get("engagement"), lookup)
    session.add(CelebTick(kind="narrative", belief_id=belief_id, ts=now, posts=len(handles), reach=r["reach"],
                          biggest=r["biggest"], notable=r["notable"], celebs=json.dumps(r["celebs"][:5])))
    return r


_HEAD = """Do these news headlines about US food & drink companies name a FAMOUS REAL PERSON — a celebrity, athlete, musician,
influencer or politician (not a company executive, not an ordinary customer or worker, and never a cartoon character, mascot,
movie character or brand character such as Snoopy or Ronald McDonald)? List the famous real people, or none.
{items}
Answer JSON only: {{"famous": {{"<n>": ["Name"]}}}}"""


def headlines(session, now, ask=None):
    """Once a day: famous people named in the headlines of live narratives (one AI call for all)."""
    from engine import beliefs as B
    last = session.query(CelebTick.ts).filter(CelebTick.kind == "headlines").order_by(CelebTick.ts.desc()).first()
    if last and now - last[0] < HEADLINE_EVERY_H * 3600 - 300:
        return 0
    live = session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None), B.Belief.last_ts >= now - 14 * 86400).all()
    items, idx = [], {}
    for b in live:
        ids = B._ids_into(session, b.id)
        ts = [t for (t,) in session.query(B.BeliefLink.title).filter(B.BeliefLink.belief_id.in_(ids)).limit(8).all() if t]
        if ts:
            idx[len(items) + 1] = b.id
            items.append(f"{len(items) + 1}. " + " | ".join(x[:140] for x in ts))
    if not items:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    try:
        res = ask(_HEAD.format(items="\n".join(items)), max_tokens=40 + 20 * len(items))
    except Exception:
        res = None
    if not isinstance(res, dict):
        return 0
    n = 0
    for k, names in (res.get("famous") or {}).items():
        try:
            bid = idx[int(k)]
        except Exception:
            continue
        names = [x for x in (names or []) if isinstance(x, str) and x.strip() and x.lower() != "none"][:5]
        session.add(CelebTick(kind="headlines", belief_id=bid, ts=now, celebs=json.dumps([{"name": x} for x in names])))
        n += 1
    session.commit()
    return n


def for_belief(session, ids, days=14, now=None):
    """Reach over time and the celebrities attached to a narrative."""
    now = now or time.time()
    rows = (session.query(CelebTick).filter(CelebTick.belief_id.in_(list(ids)), CelebTick.ts >= now - days * 86400)
            .order_by(CelebTick.ts).all())
    if not rows:
        return None
    nar = [r for r in rows if r.kind == "narrative"]
    names, seen = [], set()
    for r in rows:
        for c in json.loads(r.celebs or "[]"):
            key = (c.get("handle") or c.get("name") or "").lower()
            if key and key not in seen:
                seen.add(key)
                names.append({**c, "where": "Bluesky" if r.kind == "narrative" else "headlines", "ts": r.ts})
    last = nar[-1] if nar else None
    return {"reach_now": last.reach if last else None, "biggest_now": last.biggest if last else None,
            "notable_now": last.notable if last else None,
            "reach_points": [{"ts": r.ts, "reach": r.reach} for r in nar], "celebrities": names[:8]}


def story_reach(session, sid):
    """From the latest Bluesky spread check of a listed story: reach, biggest account, celebrities among the posters."""
    from db.models import StoryBridges
    br = (session.query(StoryBridges).filter(StoryBridges.sid == sid, StoryBridges.status == "OK")
          .order_by(StoryBridges.ts.desc()).first())
    if not br:
        return None
    nodes = json.loads(br.graph or "{}").get("nodes", []) if br.graph else []
    fol = [n.get("followers") or 0 for n in nodes]
    celebs = [{"handle": n.get("handle"), "followers": n.get("followers")} for n in nodes
              if (n.get("followers") or 0) >= CELEB and n.get("handle")]
    return {"reach": br.audience if br.audience is not None else sum(fol), "biggest": max(fol, default=0),
            "notable": sum(1 for f in fol if f >= NOTABLE), "celebrities": celebs, "checked": br.ts}


def _corr_split(pairs):
    a = [g for c, g in pairs if c]
    b = [g for c, g in pairs if not c]
    m = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    return {"with": len(a), "without": len(b), "growth_with": m(a), "growth_without": m(b)}


def report(session, now=None):
    """(1) Narratives: new stories in the 3 days after a reading with a celebrity among the posters (or named in the
    headlines) vs readings without. (2) Listed stories: tip rate with vs without a celebrity among the posters."""
    from engine import beliefs as B
    from db.models import Narrative
    now = now or time.time()
    pairs = []
    for r in session.query(CelebTick).filter(CelebTick.ts <= now - 3 * 86400).all():
        if r.belief_id is None:
            continue
        ids = B._ids_into(session, r.belief_id)
        links = [t for (t,) in session.query(B.BeliefLink.ts).filter(B.BeliefLink.belief_id.in_(ids)).all()]
        after = sum(1 for t in links if r.ts < t <= r.ts + 3 * 86400)
        before = sum(1 for t in links if r.ts - 3 * 86400 < t <= r.ts)
        pairs.append((bool(json.loads(r.celebs or "[]")), after - before))
    stories = []
    for n in session.query(Narrative).filter(Narrative.status != "LISTED").all():
        b = json.loads(n.snapshot or "{}").get("bet") or {}
        if b.get("kind") != "tip":
            continue
        sr = story_reach(session, n.sid)
        if sr:
            stories.append((bool(sr["celebrities"]), bool(b.get("tipped"))))
    w = [t for c, t in stories if c]
    wo = [t for c, t in stories if not c]
    rate = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    return {"narratives": _corr_split(pairs),
            "stories": {"with_celebrity": len(w), "tip_rate_with": rate(w), "without": len(wo), "tip_rate_without": rate(wo)},
            "note": ("growth = new stories carrying the narrative in the 3 days after a reading minus the 3 days before. "
                     "If growth_with is clearly above growth_without (and tip_rate_with above tip_rate_without) over "
                     "20+ cases each, celebrity reach earns a weight. Recorded only; never a trigger on its own.")}
