"""
Automatic checks (6 Dec 2026, framework: Validation rules) — nothing here needs a person.

Once a day a second, independent AI model (Groq, not the Gemini model that made the decisions) re-judges a random
sample of what the site decided:
  relevance  — the Bluesky posts kept as "about this story": are they?
  assign     — stories matched to a narrative by meaning: does the headline carry that belief?
  pairs      — pairs of belief sentences at many similarity levels: same belief or not? These judgements set the
               join threshold for matching by meaning (calibrated_join), so the threshold comes from data, not from us.
  known      — fixed belief pairs with known answers (KNOWN_PAIRS): same belief must be above the threshold,
               different beliefs below it. Uses embeddings only.
A rising disagreement rate or a failing known pair says which step to fix first. /api/audit shows it all.
"""
import json
import os
import random
import re
import time

import requests
from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

EVERY_S = 24 * 3600
REL_ROWS = 6
ASSIGN_N = 20
PAIRS_N = 30
PAIR_DAYS = 60
MIN_PAIRS = 40
PRECISION = 0.85
GRID = [round(0.60 + 0.01 * i, 2) for i in range(36)]      # 0.60 … 0.95

KNOWN_PAIRS = [   # (a, b, same belief?) — the answer is fixed; the check fails if matching by meaning disagrees
    ("Food companies use inflation as cover to raise prices more than their costs",
     "Grocery chains are raising prices far beyond what their costs justify", True),
    ("Companies quietly shrink products while charging the same price",
     "Brands make packages smaller without lowering prices and hope nobody notices", True),
    ("Fast food has become too expensive for ordinary people",
     "Eating at fast food chains is no longer affordable for working families", True),
    ("Big food brands put profits ahead of food safety",
     "Large food companies cut corners on safety to save money", True),
    ("Food companies use inflation as cover to raise prices more than their costs",
     "Fast food workers are underpaid and mistreated by their employers", False),
    ("Companies quietly shrink products while charging the same price",
     "Brands that take political stances deserve to be boycotted", False),
    ("Big food brands put profits ahead of food safety",
     "Restaurants are replacing workers with AI and robots", False),
    ("Fast food has become too expensive for ordinary people",
     "Ultra-processed food is making Americans sick", False),
]

_state = {"last_error": None}


class AuditTick(Base):
    __tablename__ = "audit_ticks"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    ts     = Column(Float, nullable=False, index=True)
    kind   = Column(String(16), nullable=False, index=True)
    n      = Column(Integer, nullable=False)
    agree  = Column(Integer, nullable=False)
    detail = Column(Text, nullable=True)          # JSON: the disagreements, so a person can see what went wrong


class AuditPair(Base):
    """One pair of belief sentences judged by the second model: the data the join threshold is set from."""
    __tablename__ = "audit_pairs"

    id   = Column(Integer, primary_key=True, autoincrement=True)
    ts   = Column(Float, nullable=False, index=True)
    sim  = Column(Float, nullable=False)
    same = Column(Integer, nullable=False)
    a    = Column(String(240), nullable=True)
    b    = Column(String(240), nullable=True)


def configured():
    return bool(os.getenv("GROQ_API_KEY", "").strip())


def judge(prompt, max_tokens=400):
    """The second model → parsed JSON dict, or None."""
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        return None
    try:
        r = requests.post("https://api.groq.com/openai/v1/chat/completions", timeout=40,
                          headers={"Authorization": f"Bearer {key}"},
                          json={"model": os.getenv("AUDIT_MODEL", "llama-3.3-70b-versatile"), "temperature": 0,
                                "max_tokens": max_tokens, "response_format": {"type": "json_object"},
                                "messages": [{"role": "user", "content": prompt}]})
    except Exception as e:
        _state["last_error"] = str(e)[:120]
        return None
    if r.status_code != 200:
        _state["last_error"] = f"groq HTTP {r.status_code}"
        return None
    try:
        txt = r.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", txt, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception:
        return None


def _ids(res, key):
    out = set()
    for x in (res or {}).get(key) or []:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            pass
    return out


# ───────────────────────────── the four checks ─────────────────────────────
def check_relevance(session, now, ask):
    from db.models import Narrative, SocialSignal
    rows = (session.query(SocialSignal).filter(SocialSignal.source == "bluesky", SocialSignal.status == "OK",
                                               SocialSignal.checked == 1, SocialSignal.posts > 0,
                                               SocialSignal.ts >= now - 3 * 86400).all())
    random.shuffle(rows)
    n = agree = 0
    bad = []
    for r in rows[:REL_ROWS]:
        posts = [p.get("text") or "" for p in json.loads(r.sample or "[]")][:5]
        t = session.query(Narrative.title).filter(Narrative.sid == r.sid).scalar()
        if not posts or not t:
            continue
        res = ask(f'A news story: "{t[:200]}"\nWhich of these posts are about THIS story (the same event or claim), not just the '
                  f'same company?\n' + "\n".join(f"{i + 1}. {p[:240]}" for i, p in enumerate(posts)) +
                  '\nAnswer JSON only: {"about": [numbers]}')
        if not isinstance(res, dict):
            continue
        yes = _ids(res, "about")
        for i, p in enumerate(posts):
            n += 1
            if i + 1 in yes:
                agree += 1
            else:
                bad.append({"story": t[:120], "post": p[:160]})
    return n, agree, bad


def check_assign(session, now, ask):
    from engine.beliefs import Belief, BeliefLink, PROMPT_V, _resolve
    rows = (session.query(BeliefLink).filter(BeliefLink.v == PROMPT_V, BeliefLink.belief_id.isnot(None),
                                             BeliefLink.ts >= now - 7 * 86400).all())
    random.shuffle(rows)
    rows = rows[:ASSIGN_N]
    items = []
    for l in rows:
        b = _resolve(session, l.belief_id)
        if b:
            items.append((l, b))
    if not items:
        return 0, 0, []
    res = ask("For each headline, does it carry the belief next to it (the same claim people retell), even if the brand differs?\n"
              + "\n".join(f'{i + 1}. headline: "{l.title[:180]}" — belief: "{b.claim[:200]}"' for i, (l, b) in enumerate(items))
              + '\nAnswer JSON only: {"carries": [numbers of the pairs where it does]}', max_tokens=300)
    if not isinstance(res, dict):
        return 0, 0, []
    yes = _ids(res, "carries")
    bad = [{"headline": l.title[:140], "belief": b.claim[:160], "sim": l.sim} for i, (l, b) in enumerate(items) if i + 1 not in yes]
    return len(items), len(items) - len(bad), bad


def check_pairs(session, now, ask):
    """Judge PAIRS_N pairs of recent belief sentences spread over the similarity range; store them for calibration."""
    from engine.beliefs import BeliefLink
    from engine.embed import embed, cos
    rows = (session.query(BeliefLink.extract).filter(BeliefLink.extract.isnot(None), BeliefLink.ts >= now - 30 * 86400)
            .order_by(BeliefLink.ts.desc()).limit(150).all())
    sents = list(dict.fromkeys(json.loads(e)["belief"] for (e,) in rows))
    if len(sents) < 4:
        return 0, 0, []
    vec = embed(session, sents)
    sents = [s for s in sents if s in vec]
    pairs = [(cos(vec[a], vec[b]), a, b) for i, a in enumerate(sents) for b in sents[i + 1:]]
    bands = {}
    for p in pairs:
        if p[0] >= 0.55:
            bands.setdefault(min(8, int((p[0] - 0.55) / 0.05)), []).append(p)
    pick = []
    while len(pick) < PAIRS_N and any(bands.values()):
        for k in sorted(bands):
            if bands[k] and len(pick) < PAIRS_N:
                pick.append(bands[k].pop(random.randrange(len(bands[k]))))
    if not pick:
        return 0, 0, []
    res = ask("For each pair, do the two sentences state the SAME belief (the same claim people retell, maybe in other words)?\n"
              + "\n".join(f'{i + 1}. "{a[:200]}" | "{b[:200]}"' for i, (_, a, b) in enumerate(pick))
              + '\nAnswer JSON only: {"same": [numbers of the pairs that are the same belief]}', max_tokens=300)
    if not isinstance(res, dict):
        return 0, 0, []
    yes = _ids(res, "same")
    for i, (sim, a, b) in enumerate(pick):
        session.add(AuditPair(ts=now, sim=round(sim, 4), same=1 if i + 1 in yes else 0, a=a[:240], b=b[:240]))
    session.flush()
    from engine.beliefs import thresholds
    j, _ = thresholds(session)
    agree = sum(1 for i, (sim, _a, _b) in enumerate(pick) if (sim >= j) == (i + 1 in yes))
    bad = [{"a": a[:120], "b": b[:120], "sim": round(sim, 3), "judge_same": i + 1 in yes}
           for i, (sim, a, b) in enumerate(pick) if (sim >= j) != (i + 1 in yes)]
    return len(pick), agree, bad


def check_known(session, now):
    from engine.embed import embed, cos
    from engine.beliefs import thresholds
    vec = embed(session, [x for a, b, _ in KNOWN_PAIRS for x in (a, b)])
    j, _ = thresholds(session)
    n = agree = 0
    bad = []
    for a, b, same in KNOWN_PAIRS:
        if a not in vec or b not in vec:
            continue
        sim = cos(vec[a], vec[b])
        n += 1
        if (sim >= j) == same:
            agree += 1
        else:
            bad.append({"a": a[:100], "b": b[:100], "sim": round(sim, 3), "should_be_same": same})
    return n, agree, bad


def calibrated_join(session, now=None):
    """The lowest similarity at which pairs the second model calls 'same belief' are at least PRECISION of the pairs
    above it (with 10+ pairs there). None until MIN_PAIRS pairs are judged."""
    now = now or time.time()
    rows = session.query(AuditPair.sim, AuditPair.same).filter(AuditPair.ts >= now - PAIR_DAYS * 86400).all()
    if len(rows) < MIN_PAIRS:
        return None
    for t in GRID:
        above = [s for sim, s in rows if sim >= t]
        if len(above) >= 10 and sum(above) / len(above) >= PRECISION:
            return t
    return GRID[-1]


# ───────────────────────────── running and reporting ─────────────────────────────
def run(session, now=None, ask=None, force=False):
    """Once a day. Returns {kind: (n, agree)} of what ran."""
    now = now or time.time()
    last = session.query(AuditTick.ts).order_by(AuditTick.ts.desc()).first()
    if not force and last and now - last[0] < EVERY_S:
        return {}
    ask = ask or judge
    out = {}
    from engine.communities import known_check as _communities_known
    from engine.meaning import check as _meaning
    from engine.stream_model import recall_check as _stream_recall
    jobs = [("known", lambda: check_known(session, now)), ("communities", _communities_known)]
    if ask is not judge or configured():
        jobs = [("relevance", lambda: check_relevance(session, now, ask)), ("assign", lambda: check_assign(session, now, ask)),
                ("pairs", lambda: check_pairs(session, now, ask)), ("meaning", lambda: _meaning(session, now, ask)),
                ("stream", lambda: _stream_recall(session, now, ask))] + jobs
    for kind, fn in jobs:
        try:
            n, agree, bad = fn()
        except Exception as e:
            session.rollback()
            _state["last_error"] = f"{kind}: {e}"[:160]
            continue
        if n:
            session.add(AuditTick(ts=now, kind=kind, n=n, agree=agree, detail=json.dumps(bad[:10])))
            out[kind] = (n, agree)
    session.commit()
    if out:
        print("🔎 automatic checks: " + ", ".join(f"{k} {a}/{n}" for k, (n, a) in out.items()))
    return out


LABEL = {"relevance": "Posts kept as 'about the story' — second model agrees",
         "assign": "Stories matched to a narrative — second model agrees",
         "pairs": "Same-belief decisions at the current threshold — second model agrees",
         "known": "Known belief pairs with fixed answers — passed",
         "meaning": "7-dimension readings (emotions, mockery, action…) — second model within 0.2",
         "communities": "Planted test map (4 known groups) — accounts put back in their own group",
         "stream": "Bluesky food posts kept out of all food posts in the stream (estimated by the second model) — recall"}


def report(session, now=None, days=30):
    now = now or time.time()
    from engine.beliefs import thresholds
    from engine.embed import status as es
    out = {}
    for kind in LABEL:
        rows = session.query(AuditTick).filter(AuditTick.kind == kind, AuditTick.ts >= now - days * 86400).order_by(AuditTick.ts).all()
        n, a = sum(r.n for r in rows), sum(r.agree for r in rows)
        last = rows[-1] if rows else None
        out[kind] = {"check": LABEL[kind], "checked": n, "agree": a, "rate": round(a / n, 3) if n else None,
                     "by_day": [[time.strftime("%Y-%m-%d", time.gmtime(r.ts)), r.n, r.agree] for r in rows[-14:]],
                     "last_disagreements": json.loads(last.detail or "[]") if last else []}
    j, m = thresholds(session)
    n_pairs = session.query(AuditPair).filter(AuditPair.ts >= now - PAIR_DAYS * 86400).count()
    return {"checks": out, "join_threshold": j, "merge_threshold": m,
            "threshold_source": "calibrated from the second model" if calibrated_join(session, now) else
                                f"default until {MIN_PAIRS} pairs are judged ({n_pairs} so far)",
            "second_model": os.getenv("AUDIT_MODEL", "llama-3.3-70b-versatile") if configured() else "not configured (GROQ_API_KEY)",
            "embeddings": es(), "last_error": _state["last_error"],
            "note": "A second, independent AI model re-judges a daily sample of what the site decided. A falling rate says "
                    "which step to fix first. Known pairs have fixed answers and must always pass."}
