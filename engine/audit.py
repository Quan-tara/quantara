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
import sqlalchemy as sa
import os
import random
import re
import time

import requests
from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

EVERY_S = 24 * 3600
TRY_EVERY_S = 3600        # a check with nothing recorded today is tried again after this
REL_ROWS = 6
ASSIGN_N = 20
PAIRS_N = 30
PAIR_DAYS = 60
MIN_PAIRS = 40
PRECISION = 0.85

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


GROQ = "https://api.groq.com/openai/v1"
# preferred second models, best first (any that Groq offers today); else the largest general chat model it lists
_PREFER = ("llama-3.3-70b", "gpt-oss-120b", "llama-4-maverick", "kimi-k2", "qwen3-32b", "llama-4-scout", "gpt-oss-20b")
_SKIP = ("whisper", "guard", "tts", "playai", "prompt-guard", "distil", "compound", "orpheus", "safeguard")
_model = {"name": None, "ts": 0.0, "listed": [], "empty": {}}   # empty: model → when it last gave blank answers


def _pick_model(key, force=False):
    """The second model: AUDIT_MODEL if Groq offers it, else the best one Groq lists now (models get retired —
    6 Dec 2026: llama-3.3-70b-versatile answered 404). Looked up once an hour or after a 404."""
    if _model["name"] and not force and time.time() - _model["ts"] < 3600:
        return _model["name"]
    try:
        r = requests.get(f"{GROQ}/models", headers={"Authorization": f"Bearer {key}"}, timeout=20)
        ids = [m.get("id") for m in (r.json().get("data") or []) if m.get("active", True)] if r.status_code == 200 else []
    except Exception as e:
        _state["last_error"] = f"groq models: {e}"[:160]
        ids = []
    if not ids:
        return _model["name"] or os.getenv("AUDIT_MODEL", "llama-3.3-70b-versatile")
    blank = {m for m, t in _model["empty"].items() if time.time() - t < 86400}     # gave only blank answers today
    chat = [i for i in ids if i and not any(x in i.lower() for x in _SKIP) and i not in blank]
    want = os.getenv("AUDIT_MODEL", "").strip()
    name = want if want in ids and want not in blank else None
    for p in _PREFER:
        if name:
            break
        name = next((i for i in chat if p in i.lower()), None)
    name = name or (sorted(chat)[0] if chat else ids[0])
    _model.update(name=name, ts=time.time(), listed=ids)
    return name


def model_name():
    return _model["name"] or os.getenv("AUDIT_MODEL", "llama-3.3-70b-versatile")


def judge(prompt, max_tokens=400):
    """The second model → parsed JSON dict, or None."""
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        return None
    from engine.narratives import parse_json
    if _state.get("rest_until", 0) > time.time():
        return None                                  # rate-limited a moment ago: resting
    json_mode, extra, blanks, refreshed = True, 0, 0, False
    txt, m = "", None
    for attempt in range(6):
        m = _pick_model(key)
        thinks = "gpt-oss" in m or "qwen3" in m
        # reasoning models spend tokens thinking before they answer: room for both
        body = {"model": m, "temperature": 0, "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens + (1500 if thinks else 0) + extra}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            r = requests.post(f"{GROQ}/chat/completions", timeout=60, headers={"Authorization": f"Bearer {key}"}, json=body)
        except Exception as e:
            _state["last_error"] = str(e)[:120]
            return None
        low = r.text.lower()
        if r.status_code in (400, 404) and "model" in low and "json" not in low and not refreshed:
            refreshed = True
            _pick_model(key, force=True)                 # the model was retired or renamed: look it up again, once
            continue
        if r.status_code == 400 and json_mode and "json" in low:
            json_mode = False                            # Groq's JSON mode refused the answer: ask again without it
            continue
        if r.status_code == 429:                 # 12 Dec 2026: rate-limited — rest 10 minutes instead of asking again
            _state["rest_until"] = time.time() + 600
        if r.status_code != 200:
            _state["last_error"] = f"groq HTTP {r.status_code} ({m}): {r.text[:120]}"
            return None
        try:
            c = r.json()["choices"][0]
            txt, finish = c["message"].get("content") or "", c.get("finish_reason")
        except Exception:
            txt, finish = "", None
        if txt.strip():
            break
        # 6 Dec 2026: gpt-oss-120b answered with nothing — it ran out of room while thinking, or JSON mode emptied it.
        # Ask once more with more room and without JSON mode; blank again → this model is passed over today.
        blanks += 1
        if blanks == 1:
            json_mode, extra = False, 2500
            continue
        _model["empty"][m] = time.time()
        _pick_model(key, force=True)
        _state["last_error"] = f"groq ({m}): blank answers (finish: {finish}) — trying {_model['name']}"
        if _model["name"] == m:
            return None                                  # nothing else to try
        json_mode, extra, blanks = True, 0, 0
    else:
        return None
    out = parse_json(txt)
    if out is None:
        _state["last_error"] = f"groq ({m}): answer not JSON: {txt[:80]!r}"
    else:
        _state["last_error"] = None
    return out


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
                                               SocialSignal.ts >= now - 3 * 86400,
                                               # 12 Dec 2026: only readings made by the current, strict gate
                                               SocialSignal.query.like("%(gate 2)%")).all())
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
    """Judge PAIRS_N pairs of recent belief sentences, spread over the similarity range around the current line (centred
    space, engine/belief_space); store them for calibration."""
    from engine.beliefs import BeliefLink
    from engine.embed import embed
    from engine import belief_space as BS
    rows = (session.query(BeliefLink.extract).filter(BeliefLink.extract.isnot(None), BeliefLink.ts >= now - 30 * 86400)
            .order_by(BeliefLink.ts.desc()).limit(200).all())
    sents = list(dict.fromkeys(json.loads(e)["belief"] for (e,) in rows))
    if len(sents) < 4:
        return 0, 0, []
    vec = embed(session, sents)
    m = BS.mu(session)
    cv = {s: BS.centre(vec[s], m) for s in sents if s in vec}
    sents = list(cv)
    done = {(a, b) for a, b in session.query(AuditPair.a, AuditPair.b).all()}
    pairs = [(BS.sim(cv[a], cv[b]), a, b) for i, a in enumerate(sents) for b in sents[i + 1:]
             if (a[:240], b[:240]) not in done and (b[:240], a[:240]) not in done]
    if not pairs:
        return 0, 0, []
    pairs.sort(reverse=True)
    j, _, _ = BS.line(session)
    top = pairs[:int(PAIRS_N * 0.4)]                                  # the closest pairs: where same beliefs are
    rest = pairs[len(top):]
    mid = [p for p in rest if j - 0.15 <= p[0] < j + 0.15]          # around the line: where the decision is made
    low = [p for p in rest if p[0] < j - 0.15]
    pick = list(top)
    for pool, k in ((mid, int(PAIRS_N * 0.4)), (low, PAIRS_N)):
        step = max(1, len(pool) // max(1, k))
        for p in pool[::step][:k]:
            if len(pick) < PAIRS_N and p not in pick:
                pick.append(p)
    res = ask("For each pair, do the two sentences state the SAME belief (the same claim people retell, maybe in other words)?\n"
              + "\n".join(f'{i + 1}. "{a[:200]}" | "{b[:200]}"' for i, (_, a, b) in enumerate(pick))
              + '\nAnswer JSON only: {"same": [numbers of the pairs that are the same belief]}', max_tokens=300)
    if not isinstance(res, dict):
        return 0, 0, []
    yes = _ids(res, "same")
    for i, (x, a, b) in enumerate(pick):
        session.add(AuditPair(ts=now, sim=round(x, 4), same=1 if i + 1 in yes else 0, a=a[:240], b=b[:240]))
    session.flush()
    agree = sum(1 for i, (x, _a, _b) in enumerate(pick) if (x >= j) == (i + 1 in yes))
    bad = [{"a": a[:120], "b": b[:120], "sim": round(x, 3), "judge_same": i + 1 in yes}
           for i, (x, a, b) in enumerate(pick) if (x >= j) != (i + 1 in yes)]
    return len(pick), agree, bad


def check_known(session, now):
    """The known pairs in the current space against the current line. While the line comes from the known pairs
    themselves, only the same-belief pairs are a real test (the different ones sit below it by construction)."""
    from engine import belief_space as BS
    j, _, how = BS.line(session)
    n = agree = 0
    bad = []
    for a, b, x, same in BS.known_sims(session, with_text=True):     # (text kept with its number: a pair not embedded
                                                                     # never shifts the others)
        n += 1
        if (x >= j) == same:
            agree += 1
        else:
            bad.append({"a": a[:100], "b": b[:100], "sim": round(x, 3), "should_be_same": same, "line": j, "line_from": how})
    return n, agree, bad


def calibrated_join(session, now=None):
    """The lowest similarity at which pairs the second model calls 'same belief' are at least PRECISION of the pairs
    above it (with 10+ pairs there), in the CURRENT space: similarities are measured again from the sentences, so a new
    space never mixes with old numbers. None until MIN_PAIRS pairs are judged."""
    from engine.embed import embed
    from engine import belief_space as BS
    now = now or time.time()
    rows = session.query(AuditPair.a, AuditPair.b, AuditPair.same).filter(AuditPair.ts >= now - PAIR_DAYS * 86400).all()
    if len(rows) < MIN_PAIRS:
        return None
    key = (len(rows), BS.row(session).version)
    if _cal.get("key") == key:
        return _cal["j"]
    vec = embed(session, list({x for a, b, _ in rows for x in (a, b)}))
    m = BS.mu(session)
    pts = sorted(((BS.sim(BS.centre(vec[a], m), BS.centre(vec[b], m)), s) for a, b, s in rows if a in vec and b in vec),
                 reverse=True)
    best = None
    above, same = 0, 0
    for x, s in pts:                                   # walk down from the top: the lowest line that keeps precision
        above += 1
        same += s
        if above >= 10 and same / above >= PRECISION:
            best = x
    _cal.update(key=key, j=None if best is None else round(best, 4))
    return _cal["j"]


_cal = {}


# ───────────────────────────── running and reporting ─────────────────────────────
def run(session, now=None, ask=None, force=False):
    """Each check once a day. Returns {kind: (n, agree)} of what ran.
    6 Dec 2026: a check that got no answers (the second model down or blank) recorded nothing but still blocked the
    whole day. Now each check keeps its own day: one that has nothing recorded for 24 h is tried again every hour."""
    now = now or time.time()
    if not force and now - _state.get("last_try", 0) < TRY_EVERY_S:
        return {}
    _state["last_try"] = now
    done = dict(session.query(AuditTick.kind, sa.func.max(AuditTick.ts)).group_by(AuditTick.kind).all())
    ask = ask or judge
    out = {}
    from engine.communities import known_check as _communities_known
    from engine.meaning import check as _meaning
    from engine.stream_model import recall_check as _stream_recall
    from engine.tags import check as _tags
    from engine.impact import responses_check as _responses
    from engine.loss import switching_check as _switching
    jobs = [("known", lambda: check_known(session, now)), ("communities", _communities_known)]
    if ask is not judge or configured():
        jobs = [("relevance", lambda: check_relevance(session, now, ask)), ("assign", lambda: check_assign(session, now, ask)),
                ("pairs", lambda: check_pairs(session, now, ask)), ("meaning", lambda: _meaning(session, now, ask)),
                ("stream", lambda: _stream_recall(session, now, ask)),
                ("news", lambda: _stream_recall(session, now, ask, "news")),
                ("tags", lambda: _tags(session, now, ask)),
                ("responses", lambda: _responses(session, now, ask)),
                ("switching", lambda: _switching(session, now, ask))] + jobs
    for kind, fn in jobs:
        if not force and now - (done.get(kind) or 0) < EVERY_S:
            continue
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
         "stream": "Bluesky food posts kept out of all food posts in the stream (estimated by the second model) — recall",
         "news": "Food & drink news kept out of all such articles read (estimated by the second model) — recall",
         "tags": "Story tags (severity, kind of trouble, category) — second model agrees",
         "responses": "Company responses and corrections (and the response type) — second model agrees",
         "switching": "How easily customers can leave each brand (low / medium / high) — second model agrees"}


def _space(session, now):
    try:
        from engine.belief_space import status
        return status(session, now)
    except Exception as e:
        return {"error": str(e)[:120]}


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
                                f"just above every known-different pair until {MIN_PAIRS} pairs are judged ({n_pairs} so far)",
            "narratives": _space(session, now),
            "second_model": _pick_model(os.getenv("GROQ_API_KEY", "").strip()) if configured() else "not configured (GROQ_API_KEY)",
            "embeddings": es(), "last_error": _state["last_error"],
            "note": "A second, independent AI model re-judges a daily sample of what the site decided. A falling rate says "
                    "which step to fix first. Known pairs have fixed answers and must always pass."}
