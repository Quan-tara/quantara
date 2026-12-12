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
  threshold the score that keeps TARGET_RECALL of the AI's food posts (5-fold, so the model is not graded on what it learned
            from), never above 0.5, raised only if the posts kept would exceed MAX_KEEP_DAY (storage) — then it says so.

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
TARGET_RECALL = 0.95
MAX_KEEP_DAY = 15000
MAX_NEWS_DAY = 1000         # 12 Dec 2026: news kept per day at most. With 42 food examples the 95%-recall line fell to 0.196
                            # and kept almost every headline (precision 6.5%) — 12,288 articles stalled the collector
AUDIT_PER_BAND = 25
W_SOURCE = {"ai": 1.0, "seed": 0.5, "random": 0.33}

_cache = {}                      # domain → {"model", "ts"}
_calls = {}                      # domain → {"day", "n"}
_last = {}                       # domain → what the last labelling / training attempt did (shown on /api/audit)

# Two domains share this machinery (6 Dec 2026): "post" = Bluesky posts (engine/stream), "news" = news headlines
# (engine/news_feed). Each has its own labels, model, threshold and recall check.
DOMAINS = ("post", "news")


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
    domain  = Column(String(8), nullable=True, index=True)       # post (None = post, rows before 6 Dec) | news


class StreamModelRow(Base):
    __tablename__ = "stream_models"

    id        = Column(Integer, primary_key=True, autoincrement=True)
    ts        = Column(Float, nullable=False, index=True)
    weights   = Column(Text, nullable=False)                     # JSON {"food": [w…, b], "trouble": [w…, b] | null}
    threshold = Column(Float, nullable=False)
    info      = Column(Text, nullable=True)                      # JSON: labels used, cross-validated recall/precision…
    domain    = Column(String(8), nullable=True, index=True)     # post (None = post) | news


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


def _dom(q, col, domain):
    return q.filter(col.is_(None)) if domain == "post" else q.filter(col == domain)


def current(session=None, domain="post"):
    """The latest trained model of a domain (re-read every 10 minutes), or None before the first training."""
    c = _cache.setdefault(domain, {"model": None, "ts": 0.0})
    if c["model"] is not None and time.time() - c["ts"] < 600:
        return c["model"]
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        row = _dom(session.query(StreamModelRow), StreamModelRow.domain, domain).order_by(StreamModelRow.ts.desc()).first()
        c.update(model=Model(row) if row else None, ts=time.time())
        return c["model"]
    except Exception:
        return c["model"]
    finally:
        if own:
            session.close()


def forget(domain):
    _cache.pop(domain, None)


def _half(uri):
    """Which half of the samples a post belongs to: 0 teaches (AI labels), 1 checks (second model). Fixed per post."""
    import hashlib
    return int(hashlib.sha1(uri.encode()).hexdigest(), 16) % 2


# ───────────────────────────── where each domain's posts are ─────────────────────────────
def _pool_model(domain):
    """The table holding the domain's scored items: rows with uri, text, vec, band, used, ts."""
    if domain == "news":
        from engine.news_feed import NewsItem
        return NewsItem
    from engine.stream import StreamSample
    return StreamSample


def _pool(session, domain, now, bands=None, unused=True, limit=3000):
    T = _pool_model(domain)
    q = session.query(T).filter(T.ts >= now - 3 * 86400, T.vec.isnot(None))
    if bands:
        q = q.filter(T.band.in_(bands))
    if unused:
        q = q.filter(T.used.is_(None))
    return q.order_by(T.ts.desc()).limit(limit).all()


def _volume(session, domain, band, now):
    """How many items of the domain were in this band over the last 3 days (all of them, not only the sampled ones)."""
    if domain == "news":
        from engine.news_feed import NewsItem
        return session.query(NewsItem).filter(NewsItem.ts >= now - 3 * 86400, NewsItem.band == band).count()
    from engine.stream import StreamHour
    vol = 0
    for (b,) in session.query(StreamHour.bands).filter(StreamHour.hour >= int((now - 3 * 86400) // 3600)).all():
        vol += json.loads(b or "{}").get(band, 0)
    return vol


def _per_day(session, domain, now):
    if domain == "news":
        from engine.news_feed import NewsItem
        n = session.query(NewsItem).filter(NewsItem.ts >= now - 3 * 86400).count()
        return n / 3.0 if n else None
    from engine.stream import StreamHour
    rows = session.query(StreamHour).filter(StreamHour.hour >= int((now - 3 * 86400) // 3600)).all()
    secs = sum(r.seconds or 0 for r in rows)
    eng = sum(r.english or 0 for r in rows)
    return eng / secs * 86400 if secs > 3600 else None


def _seed_texts(session, domain):
    texts = []
    try:
        from engine.beliefs import BeliefLink
        texts += [t for (t,) in session.query(BeliefLink.title).filter(BeliefLink.title.isnot(None)).limit(3000).all()]
    except Exception:
        pass
    if domain == "news":
        try:
            from db.models import Narrative
            texts += [t for (t,) in session.query(Narrative.title).limit(3000).all() if t]
        except Exception:
            pass
        return texts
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
    return texts


# ───────────────────────────── learning ─────────────────────────────
def seeds(session, now=None, domain="post"):
    """Food examples we already have (headlines, kept posts) and random items as weak 'not food' examples."""
    import hashlib
    from engine import stream as ST
    now = now or time.time()
    have = {k for (k,) in _dom(session.query(StreamLabel.key), StreamLabel.domain, domain)
            .filter(StreamLabel.source.in_(["seed", "random"])).all()}
    pre = "seed:" if domain == "post" else "nseed:"
    new = [t for t in dict.fromkeys(_seed_texts(session, domain)) if t and pre + hashlib.sha1(t.encode()).hexdigest()[:20] not in have]
    added = 0
    for i in range(0, len(new), 500):
        chunk = new[i:i + 500]
        vs = ST.encode(chunk)
        for t, v in zip(chunk, vs):
            session.add(StreamLabel(key=pre + hashlib.sha1(t.encode()).hexdigest()[:20], text=t[:500], vec=ST.pack(v),
                                    food=1, trouble=None, source="seed", ts=now, domain=None if domain == "post" else domain))
            added += 1
    for smp in _pool(session, domain, now, bands=["none", "far"], limit=2000):
        if _half(smp.uri) == 0 and smp.uri not in have:
            session.add(StreamLabel(key=smp.uri, text=smp.text, vec=smp.vec, food=0, trouble=None, source="random", ts=now,
                                    domain=None if domain == "post" else domain))
            have.add(smp.uri)
            added += 1
    session.commit()
    return added


_PROMPT = {"post": """Below are posts from Bluesky. For each, answer two questions.
food: is it about a food, drink, grocery or restaurant COMPANY or BRAND, a food PRODUCT, PRICES, WORKERS, SAFETY, or a belief
      about the food industry? Someone's own meal, a recipe or a food photo with no such angle is NOT.
trouble: does it criticise, complain about, mock, or worry about such a company, product or the industry?
{items}
Answer JSON only: {{"food": [numbers], "trouble": [numbers]}}""",
           "news": """Below are news headlines. For each, answer two questions.
food: is it news about a food, drink, grocery or restaurant COMPANY or BRAND, a food PRODUCT, PRICES, WORKERS, SAFETY (recalls,
      outbreaks), REGULATION of food, or how people feel about the food industry? Recipes, restaurant reviews, cooking tips and
      shopping deals are NOT.
trouble: is it bad news for such a company or the industry — criticism, backlash, complaints, lawsuits, safety problems, price anger?
{items}
Answer JSON only: {{"food": [numbers], "trouble": [numbers]}}"""}


def _nums(res, key):
    out = set()
    for x in (res or {}).get(key) or []:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            pass
    return out


def _note(domain, now, msg):
    _last[domain] = {"ts": now, "what": msg}


def last_attempt(domain):
    return _last.get(domain)


def label_posts(texts, ask, domain="post"):
    """→ list of (food, trouble) or None."""
    res = ask(_PROMPT[domain].format(items="\n".join(f"{i + 1}. {t.replace(chr(10), ' ')[:240]}" for i, t in enumerate(texts))),
              max_tokens=200)
    if not isinstance(res, dict) or not isinstance(res.get("food"), list):
        return None
    f, t = _nums(res, "food"), _nums(res, "trouble")
    return [(1 if i + 1 in f else 0, 1 if (i + 1 in t and i + 1 in f) else 0) for i in range(len(texts))]


def label_job(session, now=None, ask=None, domain="post"):
    """One batch of AI labels from the teaching half: uncertain items first, then kept ones, then a few from far below."""
    now = now or time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    c = _calls.setdefault(domain, {"day": None, "n": 0})
    if c["day"] != day:
        c.update(day=day, n=0)
    last = (_dom(session.query(StreamLabel.ts), StreamLabel.domain, domain).filter(StreamLabel.source == "ai")
            .order_by(StreamLabel.ts.desc()).first())
    if c["n"] >= LABEL_CALLS_DAY or (last and now - last[0] < LABEL_EVERY_H * 3600):
        _note(domain, now, "labels: waiting (once an hour, at most %d a day)" % LABEL_CALLS_DAY)
        return 0
    pool = [p for p in _pool(session, domain, now) if _half(p.uri) == 0]
    order = {"near": 0, "kept": 1, "low": 2, "none": 3, "far": 4}
    quota = {"near": 14, "kept": 8, "low": 5, "none": 30, "far": 3}
    pick, got = [], {}
    for p in sorted(pool, key=lambda p: order.get(p.band, 5)):
        if got.get(p.band, 0) < quota.get(p.band, 0) and len(pick) < LABEL_BATCH:
            pick.append(p)
            got[p.band] = got.get(p.band, 0) + 1
    if not pick:
        _note(domain, now, "labels: nothing in the teaching half to label yet")
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    c["n"] += 1
    labs = label_posts([p.text for p in pick], ask, domain)
    if labs is None:
        try:
            from engine.narratives import _ask_state
            why = _ask_state.get("last_error") or "no usable answer"
        except Exception:
            why = "no usable answer"
        _note(domain, now, f"labels: the AI gave no answer ({why})")
        return 0
    _note(domain, now, f"labels: {len(pick)} labelled")
    for p, (f, t) in zip(pick, labs):
        p.used = "label"
        old = session.query(StreamLabel).filter(StreamLabel.key == p.uri).first()
        if old:
            old.food, old.trouble, old.source, old.ts = f, t, "ai", now
        else:
            session.add(StreamLabel(key=p.uri, text=p.text, vec=p.vec, food=f, trouble=t, source="ai", ts=now,
                                    domain=None if domain == "post" else domain))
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


def train(session, now=None, force=False, domain="post"):
    """Retrain both readings from the labels; pick the threshold; store. → info dict or None."""
    import numpy as np
    from engine import stream as ST
    now = now or time.time()
    last = _dom(session.query(StreamModelRow.ts, StreamModelRow.info), StreamModelRow.domain, domain) \
        .order_by(StreamModelRow.ts.desc()).first()
    # a news model trained before the daily ceiling existed is trained again at once (12 Dec 2026)
    stale = domain == "news" and last is not None and "news_ceiling" not in (last[1] or "")
    if not force and not stale and last and now - last[0] < TRAIN_EVERY_H * 3600:
        return None
    rows = _dom(session.query(StreamLabel), StreamLabel.domain, domain).all()
    n_ai_neg = sum(1 for r in rows if r.source == "ai" and r.food == 0)
    if n_ai_neg >= 500:
        rows = [r for r in rows if r.source != "random"]        # enough real negatives: the weak ones go
    seeds_n = sum(1 for r in rows if r.source == "seed")
    rand_n = sum(1 for r in rows if r.source == "random")
    ai = [r for r in rows if r.source == "ai"]
    min_random = MIN_RANDOM if domain == "post" else MIN_RANDOM // 2
    if seeds_n + sum(1 for r in ai if r.food) < MIN_SEEDS or rand_n + n_ai_neg < min_random:
        _note(domain, now, f"training: waiting for examples — food {seeds_n + sum(1 for r in ai if r.food)}/{MIN_SEEDS}, "
                           f"not food {rand_n + n_ai_neg}/{min_random}")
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
    is_ai = np.asarray([r.source == "ai" for r in rows])
    base = is_ai if (y[is_ai] == 1).sum() >= 30 else np.ones(len(rows), dtype=bool)
    oof = _cv_scores(X, y, w)
    thr, rec, prec = 0.5, None, None
    if oof is not None:
        s_pos = np.sort(oof[base & (y == 1)])
        if len(s_pos):
            # never above 0.5: whatever the model thinks is more likely food than not is kept (missing is the worse error;
            # what is kept still goes through the AI gates downstream)
            thr = min(0.5, float(s_pos[int((1 - TARGET_RECALL) * len(s_pos))]))
            sel = oof[base] >= thr
            rec = float((oof[base & (y == 1)] >= thr).mean())
            prec = float(y[base][sel].mean()) if sel.any() else None
    limited = False
    if domain == "post":                        # storage only limits the stream (headlines are few)
        rnd = _pool(session, domain, now, unused=False, limit=4000)
        per_day = _per_day(session, domain, now)
        if rnd and per_day:
            Xr = np.vstack([ST.unpack(r.vec) for r in rnd]).astype(np.float32)
            sr = 1.0 / (1.0 + np.exp(-(Xr @ food[:-1] + food[-1])))
            wts = np.asarray([_weight(session, domain, r.band, now) for r in rnd])
            while thr < 0.99 and (wts * (sr >= thr)).sum() / max(wts.sum(), 1e-9) * per_day > MAX_KEEP_DAY:
                thr += 0.01
                limited = True
    if domain == "news":                        # the same ceiling for headlines: never more than MAX_NEWS_DAY a day
        try:
            from engine.news_feed import NewsItem
            rows_n = (session.query(NewsItem.vec).filter(NewsItem.vec.isnot(None), NewsItem.ts >= now - 3 * 86400)
                      .order_by(NewsItem.ts.desc()).limit(9000).all())
            if rows_n:
                Xn = np.vstack([ST.unpack(r[0]) for r in rows_n]).astype(np.float32)
                sn = 1.0 / (1.0 + np.exp(-(Xn @ food[:-1] + food[-1])))
                while thr < 0.99 and (sn >= thr).sum() / 3.0 > MAX_NEWS_DAY:
                    thr += 0.01
                    limited = True
                if limited and oof is not None:
                    sel = oof[base] >= thr
                    rec = float((oof[base & (y == 1)] >= thr).mean())
                    prec = float(y[base][sel].mean()) if sel.any() else None
        except Exception as e:
            session.rollback()
            print(f"⚠️ news ceiling: {e}")
    info = {"labels": {"ai": len(ai), "ai_food": sum(1 for r in ai if r.food), "seed": seeds_n, "random": rand_n},
            "cv_recall": None if rec is None else round(rec, 3), "cv_precision": None if prec is None else round(prec, 3),
            "trouble_reading": trouble is not None, "limited_by_storage": limited}
    if domain == "news":
        info["news_ceiling"] = MAX_NEWS_DAY
    session.add(StreamModelRow(ts=now, weights=json.dumps({"food": [float(x) for x in food],
                                                           "trouble": [float(x) for x in trouble] if trouble is not None else None}),
                               threshold=round(thr, 4), info=json.dumps(info), domain=None if domain == "post" else domain))
    _dom(session.query(StreamModelRow), StreamModelRow.domain, domain).filter(StreamModelRow.ts < now - 30 * 86400).delete(
        synchronize_session=False)
    session.commit()
    forget(domain)
    print(f"🧪 {domain} classifier trained: threshold {thr:.3f}, labels {info['labels']}, cv recall {info['cv_recall']}")
    return info


_bw = {}


def _weight(session, domain, band, now):
    """How many items one sampled item of this band stands for (band volume ÷ sampled items in it)."""
    key = (domain, band, int(now // 3600))
    if key not in _bw:
        T = _pool_model(domain)
        n = session.query(T).filter(T.band == band, T.ts >= now - 3 * 86400, T.vec.isnot(None)).count()
        _bw[key] = _volume(session, domain, band, now) / n if n else 0.0
    return _bw[key]


def run(session=None, now=None, ask=None):
    """Both domains: seed until a first model exists, then AI labels; retrain when due."""
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = {}
        for d in DOMAINS:                          # each domain on its own: one failing never stops the other
            o = {}
            try:
                if current(session, d) is None:
                    o["seeds"] = seeds(session, now, d)
                else:
                    o["labelled"] = label_job(session, now, ask, d)
                o["trained"] = bool(train(session, now, domain=d))
            except Exception as e:
                session.rollback()
                o["error"] = str(e)[:160]
                _note(d, now, f"error: {e}"[:200])
                print(f"⚠️ classifier ({d}): {e}")
            out[d] = o
        from engine.stream import prune
        prune(session, now)
        return out
    finally:
        if own:
            session.close()


# ───────────────────────────── the second model's check ─────────────────────────────
def recall_check(session, now, ask, domain="post"):
    """How many food items did the domain have, and how many did we keep? From the checking half of the samples,
    labelled by the second model, scaled by each band's volume. → (n, agree, detail) for engine/audit: n = estimated
    food items (last 3 days), agree = estimated kept; agree / n = recall."""
    if current(session, domain) is None:
        return 0, 0, []
    est_total, est_kept, detail = 0.0, 0.0, []
    for b in ("kept", "near", "low", "far"):
        smp = [p for p in _pool(session, domain, now, bands=[b], limit=400) if _half(p.uri) == 1][:AUDIT_PER_BAND]
        if not smp:
            continue
        labs = label_posts([p.text for p in smp], ask, domain)
        if labs is None:
            return 0, 0, []
        for p in smp:
            p.used = "audit"
        rate = sum(f for f, _ in labs) / len(labs)
        vol = _volume(session, domain, b, now)
        est_total += rate * vol
        if b == "kept":
            est_kept += rate * vol
        detail.append({"band": b, "checked": len(labs), "food_share": round(rate, 3), "items_in_band": int(vol),
                       "missed_examples": [p.text[:140] for p, (f, _) in zip(smp, labs) if f][:3] if b != "kept" else []})
    session.commit()
    if est_total <= 0:
        return 0, 0, detail
    return int(round(est_total)), int(round(est_kept)), detail
