"""
Emotion curves per narrative (29 Nov 2026) — Shiller's affect, measured over time — RECORDED ONLY
=====================================================================================================
Shiller: narratives spread on emotion — anger, disgust and fear make people retell. A label on one story ("anger 0.6")
says little; the question is whether anger is RISING in the people carrying a narrative, and whether rising anger
comes before faster spread. So, for every live narrative (engine/beliefs.py), every READ_EVERY_H:

  posts     the latest Bluesky posts with the narrative's core phrase (engine/narrative_life terms, e.g. "shrinkflation")
  AI        the share of those posts expressing anger / disgust / fear (one call, up to AI_POSTS posts)
  words     the same three shares from a fixed word list — a cross-check that does not depend on the AI; if the two
            move together over time, the reading is trustworthy (report: agreement)
  trend     rising / falling / steady from the last readings ("anger up 3 readings in a row")

report() asks Shiller's question: does a rise in anger come before a rise in new stories carrying the narrative?
Nothing here changes listing, bets, prices or the index.
"""
import json
import re
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

READ_EVERY_H = 6
MAX_PER_RUN = 3
AI_POSTS = 25
MIN_POSTS = 8              # fewer posts than this: stored, but not used for the trend
DAILY_CALLS = 30
HOURS = 24

WORDS = {
    "anger": """angry anger furious fuming livid outraged outrage outrageous rage enraged mad pissed infuriating infuriated
              ridiculous unacceptable disgrace shameful greedy greed ripoff rip-off scam scammed robbery robbing gouging
              boycott fed hate hateful insulting insult""".split(),
    "disgust": """disgusting disgusted gross vile nasty revolting sickening sick nauseating repulsive filthy rotten moldy
                mold slimy foul yuck eww ew horrid appalling""".split(),
    "fear": """afraid scared scary terrified terrifying fear fearful worried worrying anxious unsafe dangerous danger
             toxic poison poisoned poisoning contaminated contamination hospitalized deadly risk alarming""".split(),
}
_RX = {k: re.compile(r"\b(" + "|".join(re.escape(w) for w in v) + r")\b", re.I) for k, v in WORDS.items()}


class EmotionTick(Base):
    __tablename__ = "emotion_ticks"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    belief_id = Column(Integer, nullable=False, index=True)
    ts        = Column(Float, nullable=False, index=True)
    posts     = Column(Integer, nullable=True)
    anger     = Column(Float, nullable=True)            # AI: share of posts expressing it, 0–1
    disgust   = Column(Float, nullable=True)
    fear      = Column(Float, nullable=True)
    w_anger   = Column(Float, nullable=True)            # word list: share of posts with a word of it, 0–1
    w_disgust = Column(Float, nullable=True)
    w_fear    = Column(Float, nullable=True)
    example   = Column(Text, nullable=True)             # JSON: one post that shows the strongest emotion
    query     = Column(String(80), nullable=True)


_calls = {"day": None, "n": 0}


def _budget(now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    return DAILY_CALLS - _calls["n"]


def word_shares(texts):
    n = len(texts) or 1
    return {k: round(sum(1 for t in texts if rx.search(t or "")) / n, 3) for k, rx in _RX.items()}


_PROMPT = """Below are recent social-media posts about a belief people hold about US food & drink companies:
"{claim}"
For the posts as a whole, what share of them (0 to 1) clearly express ANGER, DISGUST and FEAR? A post can express
several or none (jokes, news links and neutral posts express none). Also give the number of the single post that
shows the strongest emotion.
Posts:
{posts}
Answer JSON only: {{"anger": 0.0, "disgust": 0.0, "fear": 0.0, "strongest": 1}}"""


def _ai(claim, texts, ask):
    posts = "\n".join(f"{i + 1}. {t.replace(chr(10), ' ')[:220]}" for i, t in enumerate(texts[:AI_POSTS]))
    res = ask(_PROMPT.format(claim=claim[:200], posts=posts), max_tokens=60)
    if not isinstance(res, dict):
        return None

    def f(v):
        try:
            return round(max(0.0, min(1.0, float(v))), 3)
        except Exception:
            return None
    out = {k: f(res.get(k)) for k in ("anger", "disgust", "fear")}
    try:
        out["strongest"] = texts[int(res.get("strongest")) - 1][:280]
    except Exception:
        out["strongest"] = None
    return out


def run(session=None, now=None, ask=None, search=None, lookup=None):
    """Called from the collector. Reads up to MAX_PER_RUN narratives whose last reading is older than READ_EVERY_H."""
    from engine import beliefs as B
    if not B.enabled():
        return 0
    from engine import social as S
    if search is None:
        if not S.configured():
            return 0
        search = S.search
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        from engine.narrative_life import BeliefTerms
        live = session.query(B.Belief).filter(B.Belief.merged_into.is_(None), B.Belief.last_ts >= now - 30 * 86400).all()
        terms = {t.belief_id: t for t in session.query(BeliefTerms).filter(BeliefTerms.belief_id.in_([b.id for b in live])).all()}
        last = {}
        for bid, ts in session.query(EmotionTick.belief_id, EmotionTick.ts).filter(EmotionTick.ts >= now - READ_EVERY_H * 3600).all():
            last[bid] = max(last.get(bid, 0), ts)
        due = [b for b in sorted(live, key=lambda b: -b.last_ts) if b.id in terms and b.id not in last][:MAX_PER_RUN]
        if ask is None:
            from engine.narratives import ask_json as ask
        done = 0
        for b in due:
            hist = json.loads(terms[b.id].history or "[]")
            if not hist:
                continue
            q = hist[0]
            try:
                res = search(q, hours=HOURS)
            except Exception as e:
                print(f"⚠️ emotion {b.name}: {e}")
                continue
            texts = [t for t in (res.get("texts") or []) if t]
            try:                                     # who posted: reach and celebrities (engine/celebrity)
                from engine.celebrity import record_narrative
                record_narrative(session, b.id, res, now, lookup=lookup)
            except Exception as e:
                print(f"⚠️ celebrity {b.name}: {e}")
            w = word_shares(texts)
            a = None
            if len(texts) >= MIN_POSTS and _budget(now) > 0:
                _calls["n"] += 1
                try:
                    a = _ai(b.claim, texts, ask)
                except Exception:
                    a = None
            session.add(EmotionTick(belief_id=b.id, ts=now, posts=len(texts), query=q[:80],
                                    anger=(a or {}).get("anger"), disgust=(a or {}).get("disgust"), fear=(a or {}).get("fear"),
                                    w_anger=w["anger"], w_disgust=w["disgust"], w_fear=w["fear"],
                                    example=json.dumps({"text": (a or {}).get("strongest")}) if a and a.get("strongest") else None))
            session.commit()
            done += 1
        try:                                         # famous people named in the headlines (once a day)
            from engine.celebrity import headlines
            headlines(session, now, ask)
        except Exception as e:
            session.rollback()
            print(f"⚠️ celebrity headlines: {e}")
        if done:
            print(f"😠 emotion: {done} narrative{'s' if done != 1 else ''} read")
        return done
    finally:
        if own:
            session.close()


def trend(vals):
    """'rising' / 'falling' / 'steady' from the last readings (oldest first); rising = up in each of the last 3
    readings, or up by 0.15+ over the last 4."""
    v = [x for x in vals if x is not None]
    if len(v) < 3:
        return None
    if all(v[i] > v[i - 1] for i in range(len(v) - 2, len(v))) and v[-1] - v[-3] >= 0.05:
        return "rising"
    if all(v[i] < v[i - 1] for i in range(len(v) - 2, len(v))) and v[-3] - v[-1] >= 0.05:
        return "falling"
    if len(v) >= 4 and v[-1] - v[-4] >= 0.15:
        return "rising"
    if len(v) >= 4 and v[-4] - v[-1] >= 0.15:
        return "falling"
    return "steady"


def for_belief(session, ids, days=14, now=None):
    """The emotion curve of a narrative: readings with enough posts, oldest first, plus the trend per emotion."""
    now = now or time.time()
    rows = (session.query(EmotionTick).filter(EmotionTick.belief_id.in_(list(ids)), EmotionTick.ts >= now - days * 86400)
            .order_by(EmotionTick.ts).all())
    pts = [{"ts": r.ts, "posts": r.posts, "anger": r.anger if r.anger is not None else r.w_anger,
            "disgust": r.disgust if r.disgust is not None else r.w_disgust, "fear": r.fear if r.fear is not None else r.w_fear,
            "by": "ai" if r.anger is not None else "words"} for r in rows if (r.posts or 0) >= MIN_POSTS]
    if not pts and not rows:
        return None
    ex = next((json.loads(r.example).get("text") for r in reversed(rows) if r.example), None)
    out = {"points": pts, "readings": len(rows), "example": ex,
           "trend": {k: trend([p[k] for p in pts]) for k in ("anger", "disgust", "fear")},
           "now": pts[-1] if pts else None, "query": rows[-1].query if rows else None}
    if not pts:
        out["note"] = f"too few posts so far (fewer than {MIN_POSTS} per reading)"
    return out


def _corr(a, b):
    n = len(a)
    if n < 5:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if not va or not vb:
        return None
    return round(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb) ** 0.5, 2)


def report(session, now=None):
    """(1) Does a rise in anger come before more new stories carrying the narrative (next 3 days vs the 3 before)?
    (2) Do the AI and the word list agree (so the reading can be trusted)?"""
    from engine import beliefs as B
    now = now or time.time()
    rises, growth, ai, wd = [], [], [], []
    for bid in {b for (b,) in session.query(EmotionTick.belief_id).distinct().all()}:
        ids = B._ids_into(session, bid)
        rows = [r for r in session.query(EmotionTick).filter(EmotionTick.belief_id == bid).order_by(EmotionTick.ts).all()
                if (r.posts or 0) >= MIN_POSTS]
        links = [ts for (ts,) in session.query(B.BeliefLink.ts).filter(B.BeliefLink.belief_id.in_(ids)).all()]
        for r in rows:
            if r.anger is not None and r.w_anger is not None:
                ai.append(r.anger)
                wd.append(r.w_anger)
        for p, r in zip(rows, rows[1:]):
            if r.ts + 3 * 86400 > now:
                continue
            a0 = p.anger if p.anger is not None else p.w_anger
            a1 = r.anger if r.anger is not None else r.w_anger
            if a0 is None or a1 is None:
                continue
            after = sum(1 for t in links if r.ts < t <= r.ts + 3 * 86400)
            before = sum(1 for t in links if r.ts - 3 * 86400 < t <= r.ts)
            rises.append(a1 - a0)
            growth.append(after - before)
    return {"pairs": len(rises), "anger_rise_vs_later_spread": _corr(rises, growth),
            "readings_both_methods": len(ai), "ai_vs_words_agreement": _corr(ai, wd),
            "note": ("anger_rise_vs_later_spread > 0.3 with 30+ pairs: rising anger tends to come before more stories "
                     "carrying the narrative (Shiller's emotional contagion). ai_vs_words_agreement > 0.5: the AI reading "
                     "follows the plain word count, so it can be trusted. Recorded only — read after a few weeks.")}
