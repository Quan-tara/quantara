"""
The meaning classifier of the Bluesky stream (6 Dec 2026) — taught by the AI, checked by the second model, no word lists.

Two readings on the meaning of a post (its local embedding, engine/stream):
  food     about a food, drink, grocery or restaurant company, brand, product, price, worker or safety issue — or a belief
           about the food industry. A recipe or a photo of someone's dinner is not.
  trouble  criticism, complaint, anger, ridicule or worry about one of those.

How it learns (nothing by hand):
  seeds     to start: the headlines and kept narrative/story posts we already have are "food" examples; random stream posts
            are (weak) "not food" examples — about 99 in 100 posts are not about food companies.
  AI labels every LABEL_EVERY_H the AI (Gemini, the first model) labels LABEL_BATCH sampled posts, mostly the uncertain
            ones near the threshold, where a label teaches the most (the "label" half of the samples only).
  retrain   every TRAIN_EVERY_H: logistic regression on the labels (AI labels count fully, seeds half, random a third).
  threshold the lowest score that still keeps TARGET_RECALL of the AI's food posts (5-fold, so the model is not graded on
            what it learned from), raised only if the posts kept would exceed MAX_KEEP_DAY (storage) — then it says so.

How it is checked (engine/audit, daily, "stream"):
  The second model (Groq) labels posts from the OTHER half of the samples in every score band — kept, near, low, far.
  Each band's share of food posts × the number of posts in that band (StreamHour) = how many food posts the stream had,
  and how many of them the classifier kept. That is the recall: the share of food posts we did not miss.
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

LABEL_EVERY_H = 1
LABEL_BATCH = 30
LABEL_CALLS_DAY = 40
TRAIN_EVERY_H = 6
MIN_SEEDS = 100
MIN_RANDOM = 500
TARGET_RECALL = 0.90
MAX_KEEP_DAY = 15000
AUDIT_PER_BAND = 25
W_SOURCE = {"ai": 1.0, "seed": 0.5, "random": 0.33}

_cache = {"model": None, "ts": 0.0}
_calls = {"day": None, "n": 0}


class StreamLabel(Base):
    __tablename__ = "stream_labels"

    id      = Column(Integer, primary_key=True, autoincrement=True)
    key     = Column(String(220), nullable=False, unique=True)   # uri, or "seed:<hash>"
    text    = Column(Text, nullable=False)
    vec     = Column(Text, nullable=False)
    food    = Column(Integer, nullable=False)
    trouble = Column(Integer, nullable=True)
    source  = Column(String(8), nullable=False)                  # ai | seed | random
    ts      = Column(Float, nullable=False)


class StreamModelRow(Base):
    __tablename__ = "stream_models"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    ts        = Column(Float, nullable=False, index=True)
    weights   = Column(Text, nullable=False)                     # JSON {"food": [w…, b], "trouble": [w…, b] | null}
    threshold = Column(Float, nullable=False)
    info      = Column(Text, nullable=True)                      # JSON: labels used, cross-validated recall/precision…


class Model:
    def __init__(self, row):
        import numpy as np
        w = json.loads(row.weights)
        self.food = np.asarray(w["food"], dtype=np.float32)
        self.trouble = np.asarray(w["trouble"], dtype=np.float32) if w.get("trouble") else None
        self.threshold = row.threshold
        self._info = json.loads(row.info or "{}")
        self.ts = row.ts

    @staticmethod
    def _p(head, X):
        import numpy as np
        return 1.0 / (1.0 + np.exp(-(X @ head[:-1] + head[-1])))

    def score(self, X):
        import numpy as np
        f = self._p(self.food, X)
        t = self._p(self.trouble, X) if self.trouble is not None else np.full(len(X), np.nan)
        return {"food": f, "trouble": t}

    def info(self):
        return {"trained": self.ts, "threshold": round(self.threshold, 4), **self._info}


def current(session=None):
    """The latest trained model (re-read every 10 minutes), or None before the first training."""
    if _cache["model"] is not None and time.time() - _cache["ts"] < 600:
        return _cache["model"]
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        row = session.query(StreamModelRow).order_by(StreamModelRow.ts.desc()).first()
        _cache.update(model=Model(row) if row else None, ts=time.time())
        return _cache["model"]
    except Exception:
        return _cache["model"]
    finally:
        if own:
            session.close()


def _half(uri):
    """Which half of the samples a post belongs to: 0 teaches (AI labels), 1 checks (second model). Fixed per post."""
    import hashlib
    return int(hashlib.sha1(uri.encode()).hexdigest(), 16) % 2


# ───────────────────────────── learning ─────────────────────────────
def seeds(session, now=None):
    """Food examples we already have (headlines, kept posts) and random posts as weak 'not food' examples."""
    import hashlib
    from engine import stream as ST
    now = now or time.time()
    have = {k for (k,) in session.query(StreamLabel.key).filter(StreamLabel.source.in_(["seed", "random"])).all()}
    texts = []
    try:
        from engine.beliefs import BeliefLink
        texts += [t for (t,) in session.query(BeliefLink.title).filter(BeliefLink.title.isnot(None)).limit(3000).all()]
    except Exception:
        pass
    try:
        from engine.narrative_posts import NarrativePost
        texts += [t for (t,) in session.query(NarrativePost.text).filter(NarrativePost.about == 1).limit(3000).all() if t]
    except Exception:
        pass
    try:
        from db.models import SocialSignal
        for (smp,) in session.query(SocialSignal.sample).filter(SocialSignal.checked == 1, SocialSignal.sample.isnot(None)).limit(500).all():
            texts += [x.get("text") for x in json.loads(smp or "[]") if x.get("text")]
    except Exception:
        pass
    new = [t for t in dict.fromkeys(texts) if t and "seed:" + hashlib.sha1(t.encode()).hexdigest()[:20] not in have]
    added = 0
    for i in range(0, len(new), 500):
        chunk = new[i:i + 500]
        vs = ST.encode(chunk)
        for t, v in zip(chunk, vs):
            session.add(StreamLabel(key="seed:" + hashlib.sha1(t.encode()).hexdigest()[:20], text=t[:500], vec=ST.pack(v),
                                    food=1, trouble=None, source="seed", ts=now))
            added += 1
    for smp in (session.query(ST.StreamSample).filter(ST.StreamSample.band.in_(["none", "far"]), ST.StreamSample.used.is_(None))
                .limit(2000).all()):
        if _half(smp.uri) == 0 and smp.uri not in have:
            session.add(StreamLabel(key=smp.uri, text=smp.text, vec=smp.vec, food=0, trouble=None, source="random", ts=now))
            have.add(smp.uri)
            added += 1
    session.commit()
    return added


_PROMPT = """Below are posts from Bluesky. For each, answer two questions.
food: is it about a food, drink, grocery or restaurant COMPANY or BRAND, a food PRODUCT, PRICES, WORKERS, SAFETY, or a belief
      about the food industry? Someone's own meal, a recipe or a food photo with no such angle is NOT.
trouble: does it criticise, complain about, mock, or worry about such a company, product or the industry?
{items}
Answer JSON only: {{"food": [numbers], "trouble": [numbers]}}"""


def _nums(res, key):
    out = set()
    for x in (res or {}).get(key) or []:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            pass
    return out


def label_posts(texts, ask):
    """→ list of (food, trouble) or None."""
    res = ask(_PROMPT.format(items="\n".join(f"{i + 1}. {t.replace(chr(10), ' ')[:240]}" for i, t in enumerate(texts))),
              max_tokens=200)
    if not isinstance(res, dict) or not isinstance(res.get("food"), list):
        return None
    f, t = _nums(res, "food"), _nums(res, "trouble")
    return [(1 if i + 1 in f else 0, 1 if (i + 1 in t and i + 1 in f) else 0) for i in range(len(texts))]


def label_job(session, now=None, ask=None):
    """One batch of AI labels from the teaching half: uncertain posts first, then kept ones, then a few from far below."""
    from engine import stream as ST
    now = now or time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    last = session.query(StreamLabel.ts).filter(StreamLabel.source == "ai").order_by(StreamLabel.ts.desc()).first()
    if _calls["n"] >= LABEL_CALLS_DAY or (last and now - last[0] < LABEL_EVERY_H * 3600):
        return 0
    pool = (session.query(ST.StreamSample).filter(ST.StreamSample.used.is_(None), ST.StreamSample.ts >= now - 3 * 86400)
            .order_by(ST.StreamSample.ts.desc()).limit(3000).all())
    pool = [p for p in pool if _half(p.uri) == 0]
    order = {"near": 0, "kept": 1, "low": 2, "none": 3, "far": 4}
    quota = {"near": 14, "kept": 8, "low": 5, "none": 30, "far": 3}
    pick, got = [], {}
    for p in sorted(pool, key=lambda p: order.get(p.band, 5)):
        if got.get(p.band, 0) < quota.get(p.band, 0) and len(pick) < LABEL_BATCH:
            pick.append(p)
            got[p.band] = got.get(p.band, 0) + 1
    if not pick:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    _calls["n"] += 1
    labs = label_posts([p.text for p in pick], ask)
    if labs is None:
        return 0
    for p, (f, t) in zip(pick, labs):
        p.used = "label"
        old = session.query(StreamLabel).filter(StreamLabel.key == p.uri).first()
        if old:
            old.food, old.trouble, old.source, old.ts = f, t, "ai", now
        else:
            session.add(StreamLabel(key=p.uri, text=p.text, vec=p.vec, food=f, trouble=t, source="ai", ts=now))
    session.commit()
    return len(pick)


def _fit(X, y, w, l2=1e-3, iters=400, lr=0.5):
    """Weighted logistic regression, classes balanced. → weights (d + 1)."""
    import numpy as np
    pos, neg = w[y == 1].sum(), w[y == 0].sum()
    if pos == 0 or neg == 0:
        return None
    sw = np.where(y == 1, w * (0.5 / pos), w * (0.5 / neg))
    Xb = np.hstack([X, np.ones((len(X), 1), dtype=np.float32)])
    th = np.zeros(Xb.shape[1], dtype=np.float32)
    for _ in range(iters):
        p = 1.0 / (1.0 + np.exp(-(Xb @ th)))
        g = Xb.T @ (sw * (p - y)) + l2 * np.r_[th[:-1], 0.0]
        th -= lr * g * 10
    return th


def _cv_scores(X, y, w, folds=5):
    """Out-of-fold food scores for every row."""
    import numpy as np
    idx = np.arange(len(y))
    out = np.zeros(len(y), dtype=np.float32)
    for k in range(folds):
        test = idx % folds == k
        th = _fit(X[~test], y[~test], w[~test])
        if th is None:
            return None
        out[test] = 1.0 / (1.0 + np.exp(-(X[test] @ th[:-1] + th[-1])))
    return out


def train(session, now=None, force=False):
    """Retrain both readings from the labels; pick the threshold; store. → info dict or None."""
    import numpy as np
    from engine import stream as ST
    now = now or time.time()
    last = session.query(StreamModelRow.ts).order_by(StreamModelRow.ts.desc()).first()
    if not force and last and now - last[0] < TRAIN_EVERY_H * 3600:
        return None
    rows = session.query(StreamLabel).all()
    n_ai_neg = sum(1 for r in rows if r.source == "ai" and r.food == 0)
    if n_ai_neg >= 500:
        rows = [r for r in rows if r.source != "random"]        # enough real negatives: the weak ones go
    seeds_n = sum(1 for r in rows if r.source == "seed")
    rand_n = sum(1 for r in rows if r.source == "random")
    ai = [r for r in rows if r.source == "ai"]
    if seeds_n + sum(1 for r in ai if r.food) < MIN_SEEDS or rand_n + n_ai_neg < MIN_RANDOM:
        return None
    X = np.vstack([ST.unpack(r.vec) for r in rows]).astype(np.float32)
    y = np.asarray([r.food for r in rows], dtype=np.float32)
    w = np.asarray([W_SOURCE[r.source] for r in rows], dtype=np.float32)
    food = _fit(X, y, w)
    tr = [r for r in ai if r.food == 1 and r.trouble is not None]
    trouble = None
    if sum(r.trouble for r in tr) >= 20 and sum(1 - r.trouble for r in tr) >= 20:
        Xt = np.vstack([ST.unpack(r.vec) for r in tr]).astype(np.float32)
        trouble = _fit(Xt, np.asarray([r.trouble for r in tr], dtype=np.float32), np.ones(len(tr), dtype=np.float32))
    # threshold from out-of-fold scores of the AI's labels (or of everything while there are few)
    is_ai = np.asarray([r.source == "ai" for r in rows])
    base = is_ai if (y[is_ai] == 1).sum() >= 30 else np.ones(len(rows), dtype=bool)
    oof = _cv_scores(X, y, w)
    thr, rec, prec = 0.5, None, None
    if oof is not None:
        s_pos = np.sort(oof[base & (y == 1)])
        if len(s_pos):
            thr = float(s_pos[int((1 - TARGET_RECALL) * len(s_pos))])
            sel = oof[base] >= thr
            rec = float((oof[base & (y == 1)] >= thr).mean())
            prec = float(y[base][sel].mean()) if sel.any() else None
    limited = False
    rnd = session.query(ST.StreamSample).filter(ST.StreamSample.band.in_(["none", "far", "low", "near", "kept"])).limit(4000).all()
    eng_day = _english_per_day(session, now)
    if rnd and eng_day:
        Xr = np.vstack([ST.unpack(r.vec) for r in rnd]).astype(np.float32)
        sr = 1.0 / (1.0 + np.exp(-(Xr @ food[:-1] + food[-1])))
        wts = np.asarray([_band_weight(session, r.band, now) for r in rnd])
        while thr < 0.99 and (wts * (sr >= thr)).sum() / max(wts.sum(), 1e-9) * eng_day > MAX_KEEP_DAY:
            thr += 0.01
            limited = True
    info = {"labels": {"ai": len(ai), "ai_food": sum(1 for r in ai if r.food), "seed": seeds_n, "random": rand_n},
            "cv_recall": None if rec is None else round(rec, 3), "cv_precision": None if prec is None else round(prec, 3),
            "trouble_reading": trouble is not None, "limited_by_storage": limited}
    session.add(StreamModelRow(ts=now, weights=json.dumps({"food": [float(x) for x in food],
                                                           "trouble": [float(x) for x in trouble] if trouble is not None else None}),
                               threshold=round(thr, 4), info=json.dumps(info)))
    session.query(StreamModelRow).filter(StreamModelRow.ts < now - 30 * 86400).delete()
    session.commit()
    _cache.update(model=None, ts=0.0)
    print(f"🧪 stream classifier trained: threshold {thr:.3f}, labels {info['labels']}, cv recall {info['cv_recall']}")
    return info


def _english_per_day(session, now):
    from engine.stream import StreamHour
    rows = session.query(StreamHour).filter(StreamHour.hour >= int((now - 3 * 86400) // 3600)).all()
    secs = sum(r.seconds or 0 for r in rows)
    eng = sum(r.english or 0 for r in rows)
    return eng / secs * 86400 if secs > 3600 else None


_bw = {}


def _band_weight(session, band, now):
    """How many stream posts one sample of this band stands for (band volume ÷ samples), for whole-stream estimates."""
    from engine.stream import StreamHour, StreamSample
    key = (band, int(now // 3600))
    if key not in _bw:
        vol = 0
        for (b,) in session.query(StreamHour.bands).filter(StreamHour.hour >= int((now - 3 * 86400) // 3600)).all():
            vol += json.loads(b or "{}").get(band, 0)
        n = session.query(StreamSample).filter(StreamSample.band == band, StreamSample.ts >= now - 3 * 86400).count()
        _bw[key] = vol / n if n else 0.0
    return _bw[key]


def run(session=None, now=None, ask=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {}
        if current(session) is None:
            out["seeds"] = seeds(session, now)
        else:
            out["labelled"] = label_job(session, now, ask)
        out["trained"] = bool(train(session, now))
        if out["trained"] or out.get("seeds"):
            from engine.stream import prune
            prune(session, now)
        return out
    finally:
        if own:
            session.close()


# ───────────────────────────── the second model's check ─────────────────────────────
def recall_check(session, now, ask):
    """How many food posts did the stream have, and how many did we keep? From the checking half of the samples,
    labelled by the second model, scaled by each band's volume. → (n, agree, detail) for engine/audit: n = estimated
    food posts in the stream (last 3 days), agree = estimated kept; agree / n = recall."""
    from engine import stream as ST
    if current(session) is None:
        return 0, 0, []
    est_total, est_kept, detail = 0.0, 0.0, []
    for b in ("kept", "near", "low", "far"):
        smp = [p for p in session.query(ST.StreamSample).filter(ST.StreamSample.band == b, ST.StreamSample.used.is_(None),
                                                                 ST.StreamSample.ts >= now - 3 * 86400).limit(400).all()
               if _half(p.uri) == 1][:AUDIT_PER_BAND]
        if not smp:
            continue
        labs = label_posts([p.text for p in smp], ask)
        if labs is None:
            return 0, 0, []
        for p in smp:
            p.used = "audit"
        rate = sum(f for f, _ in labs) / len(labs)
        vol = _band_weight(session, b, now) * session.query(ST.StreamSample).filter(ST.StreamSample.band == b,
                                                                                      ST.StreamSample.ts >= now - 3 * 86400).count()
        est_total += rate * vol
        if b == "kept":
            est_kept += rate * vol
        detail.append({"band": b, "checked": len(labs), "food_share": round(rate, 3), "posts_in_band": int(vol),
                       "missed_examples": [p.text[:140] for p, (f, _) in zip(smp, labs) if f][:3] if b != "kept" else []})
    session.commit()
    if est_total <= 0:
        return 0, 0, detail
    return int(round(est_total)), int(round(est_kept)), detail
