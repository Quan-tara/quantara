"""
From the stream to narratives and stories, by meaning (6 Dec 2026) — no search words anywhere.

Every collector run:
  narratives  each kept post (engine/stream) is compared with every live narrative: the narrative's meaning is the mean
              of its belief sentences and claim, read by the same local model. Posts close enough go through the AI
              gate (engine/relevance.about_belief) and are stored as narrative posts (engine/narrative_posts).
  stories     for the listed stories and the strongest candidates, the posts of the last day close in meaning to the
              story (its headline), or naming its brand and somewhat close, go through the story gate
              (engine/relevance.about_story). The kept ones feed the buzz panel, "talked about beyond the news",
              who spreads it, and the spread graph — the same tables as before, now from every post instead of a search.
  engagement  likes, reposts and replies of the kept posts, and their authors' handles, are fetched from Bluesky
              (app.bsky.feed.getPosts, 25 at a time).

How close is close enough is not set by us: posts a little below the line are also sent to the gate now and then
(EXPLORE), and the line sits where the gate still says yes to at least YES_RATE of the posts (calibrated per kind).
"""
import json
import random
import re
import time

from sqlalchemy import Column, Float, Integer, String

from db.database import Base

DEFAULT_SIM = {"narrative": 0.55, "story": 0.55}
BRAND_SLACK = 0.10            # a post naming the story's brand needs this much less similarity
EXPLORE = 0.10
EXPLORE_BELOW = 0.10
YES_RATE = 0.20
BAND = 0.02
MIN_BAND_N = 15
POSTS_PER_RUN = 4000
GATE_CALLS_RUN = 12
ENG_CALLS_RUN = 8
STORY_HOURS = 24


class StoryPost(Base):
    """A stream post looked at for a story, and the gate's verdict."""
    __tablename__ = "story_posts"

    id      = Column(Integer, primary_key=True, autoincrement=True)
    sid     = Column(String(16), nullable=False, index=True)
    uri     = Column(String(200), nullable=False, index=True)
    ts      = Column(Float, nullable=False)
    sim     = Column(Float, nullable=False)
    about   = Column(Integer, nullable=False)
    explore = Column(Integer, nullable=True)
    v       = Column(Integer, nullable=True)       # the gate version that read it (GATE_V)


# 12 Dec 2026: 2 = the strict gate (a reason pointing to the event). Verdicts are stored for good, so posts kept by the
# looser gate before kept counting — the second model agreed with only 41% of them. A "yes" from an older gate is read
# again; until then (or once it is older than the stream keeps) it does not count.
GATE_V = 2


# ───────────────────────────── thresholds from the gate's own verdicts ─────────────────────────────
def calibrated(rows, kind):
    """rows: [(sim, about)] → the lowest band start from which every band up has a yes-rate ≥ YES_RATE (≥ MIN_BAND_N
    verdicts each). Default until there is enough."""
    if len(rows) < 3 * MIN_BAND_N:
        return DEFAULT_SIM[kind], "default"
    bands = {}
    for sim, ok in rows:
        k = round((sim // BAND) * BAND, 2)
        bands.setdefault(k, []).append(ok)
    good = None
    for k in sorted(bands, reverse=True):
        v = bands[k]
        if len(v) < MIN_BAND_N:
            continue
        if sum(v) / len(v) >= YES_RATE:
            good = k
        else:
            break
    return (good, "calibrated") if good is not None else (DEFAULT_SIM[kind], "default")


def threshold(session, kind, now=None):
    now = now or time.time()
    if kind == "narrative":
        from engine.narrative_posts import NarrativePost
        rows = session.query(NarrativePost.sim, NarrativePost.about).filter(NarrativePost.sim.isnot(None),
                                                                            NarrativePost.seen_ts >= now - 30 * 86400).all()
    else:
        rows = session.query(StoryPost.sim, StoryPost.about).filter(StoryPost.ts >= now - 30 * 86400).all()
    return calibrated([(s, a) for s, a in rows], kind)


# ───────────────────────────── narratives ─────────────────────────────
_cent = {}


def centroids(session, now):
    """{belief id: (meaning vector, Belief)} for the live narratives, in the stream model's space."""
    import numpy as np
    from engine import beliefs as B, stream as ST
    out = {}
    for b in session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.retired.is_(None), B.Belief.last_ts >= now - 30 * 86400).all():
        ids = B._ids_into(session, b.id)
        sents = [b.claim]
        for (e,) in session.query(B.BeliefLink.extract).filter(B.BeliefLink.belief_id.in_(ids), B.BeliefLink.extract.isnot(None)).limit(60).all():
            try:
                sents.append(json.loads(e)["belief"])
            except Exception:
                pass
        key = (b.id, len(sents))
        if key not in _cent:
            v = ST.encode(list(dict.fromkeys(sents))).mean(axis=0)
            _cent[key] = v / (np.linalg.norm(v) or 1.0)
        out[b.id] = (_cent[key], b)
    return out


def match_narratives(session, now=None, gate=None, rnd=None):
    """Posts not looked at yet → candidates per narrative → gate → narrative posts. → {"looked", "sent", "kept"}."""
    import numpy as np
    from engine import stream as ST
    from engine.narrative_posts import NarrativePost
    now = now or time.time()
    rnd = rnd or random.Random()
    if gate is None:
        from engine.relevance import about_belief as gate
    posts = (session.query(ST.StreamPost).filter(ST.StreamPost.matched.is_(None), ST.StreamPost.ts >= now - 2 * 86400)
             .order_by(ST.StreamPost.ts).limit(POSTS_PER_RUN).all())
    cents = centroids(session, now)
    if not posts or not cents:
        for p in posts:
            p.matched = 1
        session.commit()
        return {"looked": len(posts), "sent": 0, "kept": 0}
    thr, how = threshold(session, "narrative", now)
    bids = list(cents)
    C = np.vstack([cents[b][0] for b in bids])
    X = np.vstack([ST.unpack(p.vec) for p in posts])
    S = X @ C.T
    cand = {}
    for i, p in enumerate(posts):
        for j in np.argsort(-S[i])[:2]:
            sim = float(S[i, j])
            if sim >= thr:
                cand.setdefault(bids[j], []).append((p, sim, 0))
            elif sim >= thr - EXPLORE_BELOW and rnd.random() < EXPLORE:
                cand.setdefault(bids[j], []).append((p, sim, 1))
    calls, sent, kept, waiting = 0, 0, 0, set()
    for bid, lst in sorted(cand.items(), key=lambda kv: -len(kv[1])):
        b = cents[bid][1]
        have = {u for (u,) in session.query(NarrativePost.uri).filter(NarrativePost.belief_id == bid,
                                                                     NarrativePost.uri.in_([p.uri for p, _, _ in lst])).all()}
        lst = [x for x in lst if x[0].uri not in have]
        for k in range(0, len(lst), 30):
            chunk = lst[k:k + 30]
            if calls >= GATE_CALLS_RUN:
                waiting.update(p.uri for p, _, _ in chunk)
                continue
            calls += 1
            flags = gate(bid, b.claim, [p.text for p, _, _ in chunk])
            if flags is None:
                waiting.update(p.uri for p, _, _ in chunk)
                continue
            for (p, sim, ex), ok in zip(chunk, flags):
                if ok is None:
                    waiting.add(p.uri)
                    continue
                session.add(NarrativePost(belief_id=bid, uri=p.uri, did=p.did, handle=p.handle or "", ts=p.ts, seen_ts=now,
                                          text=p.text[:300], eng=_eng(p), about=1 if ok else 0, query=None,
                                          sim=round(sim, 4), explore=ex))
                sent += 1
                kept += bool(ok)
    for p in posts:
        if p.uri not in waiting:
            p.matched = 1
    session.commit()
    return {"looked": len(posts), "sent": sent, "kept": kept, "threshold": thr, "threshold_by": how}


def _eng(p):
    return (p.likes or 0) + 2 * (p.reposts or 0)


# ───────────────────────────── stories ─────────────────────────────
def _names(text, brand):
    if not brand:
        return False
    k = brand.lower().replace("’", "'")
    return re.search(r"(?<![\w])" + re.escape(k) + r"(?![\w])", (text or "").lower().replace("’", "'")) is not None


def recent(session, now=None):
    """The kept posts of the last STORY_HOURS and their meaning matrix — loaded once per run, shared by all stories."""
    import numpy as np
    from engine import stream as ST
    now = now or time.time()
    posts = session.query(ST.StreamPost).filter(ST.StreamPost.ts >= now - STORY_HOURS * 3600).all()
    X = np.vstack([ST.unpack(p.vec) for p in posts]) if posts else None
    # 13 Dec 2026: detach them. A commit marks every object in the session as stale, and the next touch reloads it with
    # its own query — with tens of thousands of posts, one query per post per story checked: the collector "stalled"
    # for hours in the Bluesky check. Detached, they keep what was loaded and never go back to the database.
    for p in posts:
        session.expunge(p)
    return posts, X


def match_story(session, sid, title, company, now=None, gate=None, rnd=None, pool=None):
    """Stream posts of the last STORY_HOURS → candidates for this story → story gate → StoryPost rows.
    → (kept posts as StreamPost rows, status) — status UNCHECKED when the gate could not read them."""
    from engine import stream as ST
    now = now or time.time()
    rnd = rnd or random.Random()
    if gate is None:
        from engine.relevance import about_story as _g
        gate = lambda texts: _g(sid, title, company, texts)
    posts, X = pool or recent(session, now)
    if not posts:
        return [], "OK"
    thr, _ = threshold(session, "story", now)
    q = ST.encode([title])[0]
    sims = X @ q
    seen, again = {}, {}
    for row in session.query(StoryPost).filter(StoryPost.sid == sid).all():
        if row.v == GATE_V or not row.about:
            seen[row.uri] = row.about                  # read by this gate, or a "no" (a stricter gate keeps it a no)
        else:
            again[row.uri] = row                       # an older gate's "yes": read again
    todo = []
    for p, sim in zip(posts, sims):
        if p.uri in seen:
            continue
        if p.uri in again:
            todo.append((p, float(sim), again[p.uri].explore or 0))
            continue
        line = thr - (BRAND_SLACK if _names(p.text, company) else 0.0)
        if sim >= line:
            todo.append((p, float(sim), 0))
        elif sim >= line - EXPLORE_BELOW and rnd.random() < EXPLORE:
            todo.append((p, float(sim), 1))
    status = "OK"
    todo.sort(key=lambda x: -x[1])
    for k in range(0, min(len(todo), 90), 30):
        chunk = todo[k:k + 30]
        flags = gate([p.text for p, _, _ in chunk])
        if flags is None:
            status = "UNCHECKED"
            break
        for (p, sim, ex), ok in zip(chunk, flags):
            if p.uri in again:
                again[p.uri].about, again[p.uri].v = (1 if ok else 0), GATE_V
            else:
                session.add(StoryPost(sid=sid, uri=p.uri, ts=p.ts, sim=round(sim, 4), about=1 if ok else 0, explore=ex,
                                      v=GATE_V))
            seen[p.uri] = 1 if ok else 0
    session.commit()
    keep = {u for u, a in seen.items() if a == 1}
    return [p for p in posts if p.uri in keep], status


def story_posts(session, sid, hours=48, now=None):
    """The kept stream posts of a story, shaped like Bluesky API posts (for voices, bridges and the buzz panel)."""
    from engine import stream as ST
    now = now or time.time()
    uris = [u for (u,) in session.query(StoryPost.uri).filter(StoryPost.sid == sid, StoryPost.about == 1,
                                                              StoryPost.v == GATE_V,
                                                              StoryPost.ts >= now - hours * 3600).all()]
    if not uris:
        return []
    rows = session.query(ST.StreamPost).filter(ST.StreamPost.uri.in_(uris)).all()
    return [api_shape(p) for p in rows]


def api_shape(p):
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.ts))
    return {"uri": p.uri, "author": {"did": p.did, "handle": p.handle or ""}, "record": {"text": p.text, "createdAt": iso},
            "indexedAt": iso, "likeCount": p.likes or 0, "repostCount": p.reposts or 0, "quoteCount": 0,
            "replyCount": p.replies or 0}


# ───────────────────────────── engagement ─────────────────────────────
def refresh_engagement(session, uris, now=None, fetch=None, max_calls=ENG_CALLS_RUN):
    """Likes, reposts, replies and the handle for these posts (older than an hour, or never fetched)."""
    from engine import stream as ST
    now = now or time.time()
    if fetch is None:
        from engine import social as S
        if not S.configured():
            return 0
        from engine.bridges import _get
        fetch = lambda chunk: _get("app.bsky.feed.getPosts", [("uris", u) for u in chunk]).get("posts", [])
    rows = [p for p in session.query(ST.StreamPost).filter(ST.StreamPost.uri.in_(list(uris) or ["-"])).all()
            if not p.eng_ts or now - p.eng_ts > 3600]
    by = {p.uri: p for p in rows}
    done = 0
    for i in range(0, min(len(rows), 25 * max_calls), 25):
        chunk = [p.uri for p in rows[i:i + 25]]
        try:
            got = fetch(chunk)
        except Exception as e:
            print(f"⚠️ stream engagement: {e}")
            break
        for g in got:
            p = by.get(g.get("uri"))
            if p:
                p.likes, p.reposts, p.replies = g.get("likeCount") or 0, (g.get("repostCount") or 0) + (g.get("quoteCount") or 0), g.get("replyCount") or 0
                p.handle = (g.get("author") or {}).get("handle") or p.handle
                p.eng_ts = now
                done += 1
        for u in chunk:
            if by[u].eng_ts != now:
                by[u].eng_ts = now                     # deleted or hidden posts: not asked again for an hour
    session.commit()
    return done


def run(session=None, now=None):
    """Called from the collector: narratives first (they need nothing else), then the stories."""
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {"narratives": match_narratives(session, now)}
        from engine.narrative_posts import NarrativePost
        uris = [u for (u,) in session.query(NarrativePost.uri).filter(NarrativePost.about == 1,
                                                                     NarrativePost.seen_ts >= now - 2 * 86400).all()]
        refresh_engagement(session, uris, now)
        for r in session.query(NarrativePost).filter(NarrativePost.about == 1, NarrativePost.seen_ts >= now - 2 * 86400,
                                                     NarrativePost.handle == "").all():
            from engine import stream as ST
            p = session.get(ST.StreamPost, r.uri)
            if p and p.handle:
                r.handle, r.eng = p.handle, _eng(p)
        session.commit()
        return out
    finally:
        if own:
            session.close()
