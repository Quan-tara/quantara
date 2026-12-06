"""
What a narrative means to the people carrying it — 7 dimensions (framework step 3, 6 Dec 2026).

Read from the narrative's kept posts (engine/narrative_posts — the one gate), every READ_EVERY_H, once there are
MIN_POSTS posts in the last WINDOW_H. One AI call reads up to AI_POSTS posts and gives, as shares of the posts:

  1 emotions     anger, disgust, fear, sadness, amusement, surprise
  2 arousal      how intense the posts are on average (0 calm … 1 heated)
  3 morals       which moral foundation the posts appeal to: care, fairness, loyalty, authority, sanctity, liberty
  4 betrayal     a brand they trusted let them down
  5 mockery      ridicule, memes, jokes at the brand's expense
  6 stance       agree / disagree with the belief; identity: speaking as a member of a group (and which groups)
  7 action       saying they will or did act on it — boycott, switch, stop buying, complain, cancel (and which)

A fixed word list gives anger, disgust, fear, mockery, betrayal and action shares from the same posts, independent of
the AI. The second model re-reads a sample once a day (engine/audit, "meaning"), so the readings check themselves.
Recorded for the narrative page and the impact layer (step 4); nothing here moves bets, scores or the index.
"""
import json
import re
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

READ_EVERY_H = 12
WINDOW_H = 72
MIN_POSTS = 8
AI_POSTS = 30
MAX_PER_RUN = 3
DAILY_CALLS = 60

EMOTIONS = ("anger", "disgust", "fear", "sadness", "amusement", "surprise")
MORALS = ("care", "fairness", "loyalty", "authority", "sanctity", "liberty")
HEADLINE = ("anger", "disgust", "fear", "amusement", "arousal", "betrayal", "mockery", "agree", "identity", "action")

_W = {
    "mockery": r"lol|lmao|lmfao|rofl|😂|🤣|💀|🤡|clown|clowns|joke|jokes|hilarious|meme|memes",
    "betrayal": r"betray\w*|used to love|used to be (?:good|great)|trusted|sold out|lied to us|lying to us|loyal customer\w*|stabbed",
    "action": r"boycott\w*|never (?:buying|buy|eating|going) |stop(?:ped)? buying|won'?t buy|not buying|switch(?:ed|ing)? to|"
              r"cancel(?:led|ed|ing)?|done with|last time i|unsubscrib\w*|returning it|complain(?:ed|t)? to|filed a",
}
_RXW = {k: re.compile(r"\b(?:" + v + r")", re.I) for k, v in _W.items()}


class MeaningTick(Base):
    __tablename__ = "meaning_ticks"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, index=True)
    ts        = Column(Float, nullable=False, index=True)
    posts     = Column(Integer, nullable=False)
    dims      = Column(Text, nullable=True)           # JSON: the AI reading (None when the AI was not available)
    words     = Column(Text, nullable=False)          # JSON: the word-list reading
    sample    = Column(Text, nullable=True)           # JSON: the post uris read, so the second model can read the same ones
    example   = Column(Text, nullable=True)


_calls = {"day": None, "n": 0}


def _budget(now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    return DAILY_CALLS - _calls["n"]


def word_shares(texts):
    from engine.emotion import word_shares as ew
    n = len(texts) or 1
    out = ew(texts)
    out.update({k: round(sum(1 for t in texts if rx.search(t or "")) / n, 3) for k, rx in _RXW.items()})
    return out


PROMPT = """Below are social-media posts by people carrying this belief about US food & drink companies:
"{claim}"
Read them as a whole. For each item give the SHARE of the posts (0 to 1) it applies to; a post can count for several or none.
- emotions: anger, disgust, fear, sadness, amusement, surprise
- arousal: average intensity of the posts, 0 calm … 1 heated (not a share)
- morals — the value the post appeals to: care (harm to people), fairness (cheating, greed), loyalty (betrayal of a group),
  authority (rules, regulators), sanctity (purity, disgust at contamination), liberty (being controlled, choice taken away)
- betrayal: a brand they trusted or liked let them down
- mockery: ridicule, memes, jokes at the company's expense
- agree / disagree: the post supports / rejects the belief
- identity: the poster speaks as a member of a group ("as a mom", "working people", "farmers"); groups: up to 3 such groups
- action: the poster says they will or did act on it (boycott, switch brands, stop buying, complain, cancel, sue);
  actions: up to 3 such actions, in a few words
- strongest: the number of the one post that best shows how people feel
Posts:
{posts}
Answer JSON only: {{"anger":0,"disgust":0,"fear":0,"sadness":0,"amusement":0,"surprise":0,"arousal":0,"care":0,"fairness":0,
"loyalty":0,"authority":0,"sanctity":0,"liberty":0,"betrayal":0,"mockery":0,"agree":0,"disagree":0,"identity":0,"groups":[],
"action":0,"actions":[],"strongest":1}}"""

NUM = EMOTIONS + ("arousal",) + MORALS + ("betrayal", "mockery", "agree", "disagree", "identity", "action")


def read(claim, texts, ask):
    """One AI reading → dims dict, or None."""
    posts = "\n".join(f"{i + 1}. {t.replace(chr(10), ' ')[:220]}" for i, t in enumerate(texts[:AI_POSTS]))
    res = ask(PROMPT.format(claim=claim[:200], posts=posts), max_tokens=260)
    if not isinstance(res, dict):
        return None

    def f(v):
        try:
            return round(max(0.0, min(1.0, float(v))), 3)
        except Exception:
            return None
    out = {k: f(res.get(k)) for k in NUM}
    if sum(1 for v in out.values() if v is not None) < len(NUM) // 2:
        return None
    for k in ("groups", "actions"):
        v = res.get(k)
        out[k] = [str(x)[:40] for x in v if isinstance(x, (str, int))][:3] if isinstance(v, list) else []
    try:
        out["strongest"] = texts[int(res.get("strongest")) - 1][:280]
    except Exception:
        out["strongest"] = None
    return out


def run(session=None, now=None, ask=None):
    from engine import beliefs as B
    from engine.narrative_posts import posts as gated
    if not B.enabled():
        return 0
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        live = session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.last_ts >= now - 30 * 86400).all()
        recent = {bid for (bid,) in session.query(MeaningTick.belief_id).filter(MeaningTick.ts >= now - READ_EVERY_H * 3600).all()}
        if ask is None:
            from engine.narratives import ask_json as ask
        done = 0
        for b in sorted(live, key=lambda b: -b.last_ts):
            if done >= MAX_PER_RUN:
                break
            if b.id in recent:
                continue
            ps = gated(session, B._ids_into(session, b.id), now - WINDOW_H * 3600, now + 1)
            if len(ps) < MIN_POSTS:
                continue
            ps = ps[-AI_POSTS:]
            texts = [p.text or "" for p in ps]
            d = None
            if _budget(now) > 0:
                _calls["n"] += 1
                try:
                    d = read(b.claim, texts, ask)
                except Exception:
                    d = None
            ex = (d or {}).pop("strongest", None) if d else None
            session.add(MeaningTick(belief_id=b.id, ts=now, posts=len(ps), dims=json.dumps(d) if d else None,
                                    words=json.dumps(word_shares(texts)), sample=json.dumps([p.uri for p in ps]),
                                    example=json.dumps({"text": ex}) if ex else None))
            session.commit()
            done += 1
        if done:
            print(f"🧠 meaning: {done} narrative{'s' if done != 1 else ''} read")
        return done
    finally:
        if own:
            session.close()


def for_belief(session, ids, days=14, now=None):
    """Latest reading, the curve of the headline dimensions, and their trend."""
    from engine.emotion import trend
    now = now or time.time()
    rows = (session.query(MeaningTick).filter(MeaningTick.belief_id.in_(list(ids)), MeaningTick.ts >= now - days * 86400)
            .order_by(MeaningTick.ts).all())
    if not rows:
        return None
    pts = []
    for r in rows:
        d, w = json.loads(r.dims) if r.dims else None, json.loads(r.words)
        pts.append({"ts": r.ts, "posts": r.posts, "by": "ai" if d else "words", **(d or {k: w.get(k) for k in w})})
    last_ai = next((json.loads(r.dims) for r in reversed(rows) if r.dims), None)
    ex = next((json.loads(r.example).get("text") for r in reversed(rows) if r.example), None)
    return {"now": last_ai or pts[-1], "by": "ai" if last_ai else "words", "readings": len(rows), "posts": rows[-1].posts,
            "points": pts, "example": ex,
            "trend": {k: trend([p.get(k) for p in pts]) for k in ("anger", "action", "mockery", "betrayal", "arousal")}}


def check(session, now, ask, posts_by_uri=None):
    """Automatic check (engine/audit, once a day): the second model reads the same posts as the latest AI reading.
    One agreement per headline dimension within 0.2 of each other."""
    from engine.narrative_posts import NarrativePost
    r = (session.query(MeaningTick).filter(MeaningTick.dims.isnot(None), MeaningTick.ts >= now - 2 * 86400)
         .order_by(MeaningTick.ts.desc()).first())
    if not r:
        return 0, 0, []
    from engine.beliefs import Belief
    b = session.get(Belief, r.belief_id)
    uris = json.loads(r.sample or "[]")
    texts = [t for (t,) in session.query(NarrativePost.text).filter(NarrativePost.belief_id == r.belief_id,
                                                                    NarrativePost.uri.in_(uris)).all() if t]
    if not b or len(texts) < MIN_POSTS:
        return 0, 0, []
    other = read(b.claim, texts, ask)
    if not other:
        return 0, 0, []
    mine = json.loads(r.dims)
    n = agree = 0
    bad = []
    for k in HEADLINE:
        if mine.get(k) is None or other.get(k) is None:
            continue
        n += 1
        if abs(mine[k] - other[k]) <= 0.2:
            agree += 1
        else:
            bad.append({"narrative": b.name, "dimension": k, "first": mine[k], "second": other[k]})
    return n, agree, bad
