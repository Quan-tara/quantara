"""
Every news article, read by meaning (6 Dec 2026) — the news side of "no search words decide what we see".

Before: news came from Google News SEARCHES ("fast food customers furious OR backlash…") and from feeds filtered by long word
lists. A story told in other words was never found; a story found was kept or dropped by whether it used the right word.

Now:
  1. read everything  — Media Cloud's US National collection: every article of every outlet in it, newest first, no query
                        words (MEDIACLOUD_API_KEY); the full feeds of food trade press and US news outlets (all their
                        articles, not a search); Google News topic pages (Business, Health, U.S.: what Google lists, not
                        what we ask for). The arena's own feeds are still read too (engine/everyday); now they only add.
  2. meaning          — each headline is read by the same small local model as the Bluesky stream (engine/stream.encode)
                        and scored by the news classifier (engine/stream_model, domain "news"), taught by the AI and checked
                        by the second model. Items below the threshold are kept as numbers only (title, score, band) so the
                        recall check can count them; a stratified sample keeps its meaning too.
  3. into the arena   — the kept headlines become articles of the food & drink arena (engine/arenas): grouped into stories
                        by meaning (same_story, line calibrated from the second model's "same news event?" judgements)
                        instead of shared words, and followed over time by meaning too (engine/narrative_index).

Before the news classifier has learned enough, the old word rules still decide (stated on /api/audit), so nothing goes dark.
"""
import hashlib
import json
import random
import re
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

MC_PAGES_RUN = 3
MC_PAUSE_S = 7
FEED_TIMEOUT = 12
KEEP_DAYS = 7
SAMPLE_P = {"kept": 1.0, "near": 1.0, "low": 0.2, "far": 0.03, "none": 0.2}
DEFAULT_SAME = 0.80          # same news event, until the second model has judged SAME_MIN_PAIRS pairs
SAME_MIN_PAIRS = 40
SAME_PRECISION = 0.85
SAME_PAIRS_RUN = 30
SAME_TARGET = 150

# the full feeds of outlets (every article they publish, not a search)
OUTLET_FEEDS = [
    ("https://www.fooddive.com/feeds/news/", "US"), ("https://www.grocerydive.com/feeds/news/", "US"),
    ("https://www.restaurantdive.com/feeds/news/", "US"), ("https://www.restaurantbusinessonline.com/rss.xml", "US"),
    ("https://www.nrn.com/rss.xml", "US"), ("https://www.qsrmagazine.com/feed/", "US"),
    ("https://www.supermarketnews.com/rss.xml", "US"), ("https://www.progressivegrocer.com/rss.xml", "US"),
    ("https://www.foodbusinessnews.net/rss/articles", "US"), ("https://www.foodsafetynews.com/feed/", "US"),
    ("https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/recalls/rss.xml", "US"),
    ("https://www.eater.com/rss/index.xml", "US"), ("https://www.thetakeout.com/feed/", "US"),
    ("https://www.mashed.com/feed/", "US"), ("https://www.tastingtable.com/feed/", "US"), ("https://www.eatthis.com/feed/", "US"),
    ("https://www.dailydot.com/feed/", "US"), ("https://www.delish.com/rss/all.xml/", "US"),
    ("https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", "US"), ("https://rss.nytimes.com/services/xml/rss/nyt/DiningandWine.xml", "US"),
    ("https://feeds.washingtonpost.com/rss/business", "US"), ("https://www.cnbc.com/id/10000116/device/rss/rss.html", "US"),
    ("https://feeds.npr.org/1006/rss.xml", "US"), ("https://moxie.foxbusiness.com/google-publisher/latest.xml", "US"),
    ("https://www.cbsnews.com/latest/rss/moneywatch", "US"), ("https://abcnews.go.com/abcnews/businessheadlines", "US"),
    ("https://feeds.nbcnews.com/nbcnews/public/business", "US"), ("https://www.usatoday.com/rss/money/", "US"),
]
TOPIC_FEEDS = [
    ("https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-US&gl=US&ceid=US:en", "US"),
    ("https://news.google.com/rss/headlines/section/topic/HEALTH?hl=en-US&gl=US&ceid=US:en", "US"),
    ("https://news.google.com/rss/headlines/section/topic/NATION?hl=en-US&gl=US&ceid=US:en", "US"),
]


class NewsItem(Base):
    __tablename__ = "news_items"

    id       = Column(Integer, primary_key=True, autoincrement=True)
    uri      = Column(String(40), nullable=False, unique=True)     # sha1 of the url (or title + outlet)
    text     = Column(Text, nullable=False)                        # the headline
    source   = Column(String(160), nullable=True)
    url      = Column(Text, nullable=True)
    region   = Column(String(8), nullable=True)
    origin   = Column(String(12), nullable=True)                   # mediacloud | outlet | topic
    ts       = Column(Float, nullable=False, index=True)           # published
    seen_ts  = Column(Float, nullable=False)
    food     = Column(Float, nullable=True)                        # None = no news classifier yet
    trouble  = Column(Float, nullable=True)
    band     = Column(String(6), nullable=True, index=True)
    vec      = Column(Text, nullable=True)                         # kept and sampled items only
    used     = Column(String(8), nullable=True)


class NewsPair(Base):
    """Two headlines the second model judged: the same news event or not — sets the same-story line."""
    __tablename__ = "news_pairs"

    id   = Column(Integer, primary_key=True, autoincrement=True)
    ts   = Column(Float, nullable=False, index=True)
    sim  = Column(Float, nullable=False)
    same = Column(Integer, nullable=False)
    a    = Column(String(240), nullable=True)
    b    = Column(String(240), nullable=True)


_st = {"mc_error": None, "feeds": {}, "last": None}


def _key(url, title, source):
    base = (url or "").split("?")[0].strip().lower() or f"{(title or '').lower()}|{(source or '').lower()}"
    return hashlib.sha1(base.encode()).hexdigest()[:40]


# ───────────────────────────── reading ─────────────────────────────
def _mc_firehose(have, now, mc=None):
    """Newest articles of Media Cloud's US National collection, no query words, until known ones are reached."""
    from engine import news_history as NH
    if not NH._mc_key() and mc is None:
        return []
    mc = mc or NH._mc
    from datetime import datetime, timezone, timedelta
    end = datetime.fromtimestamp(now, timezone.utc).date()
    start = end - timedelta(days=1)
    out, token = [], None
    for page in range(MC_PAGES_RUN):
        params = {"q": "*", "start": start.isoformat(), "end": end.isoformat(), "page_size": 1000, "sort_order": "desc"}
        if token:
            params["pagination_token"] = token
        try:
            data = mc("search/story-list", params)
            _st["mc_error"] = None
        except Exception as e:
            _st["mc_error"] = str(e)[:200]
            break
        stories = data.get("stories") or []
        fresh = 0
        for x in stories:
            title = (x.get("title") or "").strip()
            if not title:
                continue
            k = _key(x.get("url"), title, x.get("media_name"))
            if k in have:
                continue
            fresh += 1
            ts = _ts(x.get("indexed_date") or x.get("publish_date")) or now
            out.append({"uri": k, "text": title[:300], "source": x.get("media_name") or x.get("media_url") or "",
                        "url": x.get("url"), "region": "US", "origin": "mediacloud", "ts": ts})
        token = data.get("pagination_token")
        if not token or not fresh:
            break                                     # reached what we already have
        if mc is NH._mc:
            time.sleep(MC_PAUSE_S)
    return out


def _ts(s):
    from datetime import datetime, timezone
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except Exception:
        return None


def _feeds(have, now, get=None):
    """All entries of the outlet feeds and topic pages (no search words)."""
    import feedparser
    import requests
    from engine import narrative_index as ni
    get = get or (lambda u: requests.get(u, timeout=FEED_TIMEOUT, headers=ni.UA))
    out = []
    for url, region in OUTLET_FEEDS + TOPIC_FEEDS:
        origin = "topic" if "news.google" in url else "outlet"
        try:
            r = get(url)
            if r.status_code != 200:
                _st["feeds"][url] = f"HTTP {r.status_code}"
                continue
            f = feedparser.parse(r.content)
            name = (f.feed.get("title") or "").strip()
            n = 0
            for e in f.entries[:100]:
                src = ""
                if e.get("source") and hasattr(e.source, "get"):
                    src = (e.source.get("title") or "").strip()
                src = ni.outlet_name(src) or name or "Unknown"
                title = ni._clean_title(e.get("title", ""), src)
                if not title:
                    continue
                k = _key(e.get("link"), title, src)
                if k in have:
                    continue
                ts = ni._entry_ts(e) or now
                if ts < now - ni.ARTICLE_WINDOW_H * 3600:
                    continue
                have.add(k)
                n += 1
                out.append({"uri": k, "text": title[:300], "source": src, "url": e.get("link"), "region": region,
                            "origin": origin, "ts": ts})
            _st["feeds"][url] = f"OK {len(f.entries)}"
        except Exception as e:
            _st["feeds"][url] = f"error {type(e).__name__}"
    return out


def collect(session, now=None, mc=None, get=None, rnd=None):
    """Read new articles, score them by meaning, store them. → {"read", "kept"}."""
    from engine import stream as ST, stream_model as SM
    now = now or time.time()
    rnd = rnd or random.Random()
    have = {u for (u,) in session.query(NewsItem.uri).filter(NewsItem.seen_ts >= now - KEEP_DAYS * 86400).all()}
    items = _mc_firehose(have, now, mc) + _feeds(have, now, get)
    seen, uniq = set(), []
    for x in items:
        if x["uri"] not in seen and x["uri"] not in have:
            seen.add(x["uri"])
            uniq.append(x)
    if not uniq:
        return {"read": 0, "kept": 0}
    vecs = ST.encode([x["text"] for x in uniq])
    m = SM.current(session, "news")
    sc = m.score(vecs) if m else None
    kept = 0
    for i, x in enumerate(uniq):
        f = float(sc["food"][i]) if sc else None
        t = float(sc["trouble"][i]) if sc is not None and sc["trouble"][i] == sc["trouble"][i] else None
        b = ST.band(f, m.threshold if m else None)
        keep_vec = b == "kept" or rnd.random() < SAMPLE_P.get(b, 0.1)
        session.add(NewsItem(uri=x["uri"], text=x["text"], source=(x["source"] or "")[:160], url=x["url"], region=x["region"],
                             origin=x["origin"], ts=x["ts"], seen_ts=now, food=None if f is None else round(f, 4),
                             trouble=None if t is None else round(t, 4), band=b, vec=ST.pack(vecs[i]) if keep_vec else None))
        kept += b == "kept"
    session.query(NewsItem).filter(NewsItem.seen_ts < now - KEEP_DAYS * 86400).delete(synchronize_session=False)
    session.commit()
    _st["last"] = {"ts": now, "read": len(uniq), "kept": kept,
                   "by_origin": {o: sum(1 for x in uniq if x["origin"] == o) for o in ("mediacloud", "outlet", "topic")}}
    print(f"📰 news (every article): {len(uniq)} new, {kept} about food & drink by meaning"
          + ("" if m else " — news classifier not trained yet, the old rules still decide"))
    return {"read": len(uniq), "kept": kept}


# ───────────────────────────── for the arena ─────────────────────────────
def ready(session=None):
    from engine import stream_model as SM
    return SM.current(session, "news") is not None


MAX_ARTICLES = 2000           # every-article headlines handed to the arena's grouping, at most


def articles(session, now=None, hours=None):
    """The kept headlines of the last ARTICLE_WINDOW_H hours as arena articles (with their meaning vector)."""
    from engine import narrative_index as ni, stream as ST
    from engine.everyday import EVERYDAY_PROFILE as pr
    from engine import stream_model as SM
    import numpy as np
    now = now or time.time()
    hours = hours or ni.ARTICLE_WINDOW_H
    m = SM.current(session, "news")
    if m is None:
        return []
    rows = session.query(NewsItem).filter(NewsItem.vec.isnot(None), NewsItem.ts >= now - hours * 3600).all()
    if not rows:
        return []
    # read again with the CURRENT model: the classifier keeps learning, so what it kept a day ago may not count now (and
    # items just below the line then, kept with their meaning, may count now)
    X = np.vstack([ST.unpack(r.vec) for r in rows])
    sc = m.score(X)
    out = []
    for r, f, t in zip(rows, sc["food"], sc["trouble"]):
        if f < m.threshold:
            continue
        text = r.text.lower()
        if ni.far_outlet(r.source or "", r.url or ""):
            continue
        out.append({"title": r.text, "source": r.source or "Unknown", "url": r.url or "", "ts": r.ts, "region": r.region or "US",
                    "tokens": pr["tokens"](r.text), "hazards": pr["kinds"](text), "categories": pr["categories"](text),
                    "severity": pr["severity"](text), "negativity": ni._negativity(text), "spread": ni._has_any(text, ni.SPREAD_TERMS),
                    "raw_title": r.text, "vec": ST.unpack(r.vec), "trouble": None if t != t else float(t), "origin": r.origin,
                    "food": float(f)})
    if len(out) > MAX_ARTICLES:                 # 12 Dec 2026: the surest food news only — grouping must finish in minutes
        out = sorted(out, key=lambda a: -a["food"])[:MAX_ARTICLES]
    return out


def meaning_gate(articles_, session=None):
    """Articles from the arena's own feeds: keep the ones the news classifier reads as about food & drink (English);
    adds their meaning vector. Non-English ones keep the old rule's verdict (the local model reads English)."""
    from engine import stream as ST, stream_model as SM
    m = SM.current(session, "news")
    if m is None or not articles_:
        return articles_
    eng = [a for a in articles_ if _english(a["title"])]
    other = [a for a in articles_ if not _english(a["title"])]
    if not eng:
        return articles_
    vecs = ST.encode([a["title"] for a in eng])
    sc = m.score(vecs)
    out = []
    for a, v, f, t in zip(eng, vecs, sc["food"], sc["trouble"]):
        if f >= m.threshold:
            a["vec"], a["trouble"] = v, (None if t != t else float(t))
            out.append(a)
    return out + other


def _english(title):
    try:
        from engine.everyday import english_only
        return english_only(title)
    except Exception:
        return True


# ───────────────────────────── same story by meaning ─────────────────────────────
def same_line(session=None):
    """The similarity at which two headlines are the same news event: the second model's line, else DEFAULT_SAME."""
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        rows = session.query(NewsPair.sim, NewsPair.same).filter(NewsPair.ts >= time.time() - 60 * 86400).all()
        if len(rows) < SAME_MIN_PAIRS:
            return DEFAULT_SAME, "default"
        best, above, same = None, 0, 0
        for x, s in sorted(rows, reverse=True):
            above += 1
            same += s
            if above >= 10 and same / above >= SAME_PRECISION:
                best = x
        return (round(best, 4), "second model") if best is not None else (DEFAULT_SAME, "default")
    finally:
        if own:
            session.close()


_line = {"v": None, "ts": 0.0}


def same_story(a, b):
    """For the arena's grouping: two articles are one story when their headlines mean the same event (and no brand clash,
    checked by the caller). Articles without a meaning vector fall back to the caller's rule (returns None)."""
    va, vb = a.get("vec"), b.get("vec")
    if va is None or vb is None:
        return None
    if _line["v"] is None or time.time() - _line["ts"] > 600:
        try:
            _line.update(v=same_line()[0], ts=time.time())
        except Exception:
            _line.update(v=DEFAULT_SAME, ts=time.time())
    import numpy as np
    return float(np.dot(np.asarray(va), np.asarray(vb))) >= _line["v"]


def story_vec(members):
    import numpy as np
    vs = [np.asarray(m["vec"]) for m in members if m.get("vec") is not None]
    if not vs:
        return None
    v = np.mean(vs, axis=0)
    return v / (np.linalg.norm(v) or 1.0)


def calibrate_same(session, now=None, ask=None):
    """The second model judges pairs of recent kept headlines (closest first, then around the line): same news event?"""
    import numpy as np
    from engine import stream as ST
    from engine.audit import configured, judge
    now = now or time.time()
    if ask is None:
        if not configured():
            return 0
        ask = judge
    if session.query(NewsPair).filter(NewsPair.ts >= now - 60 * 86400).count() >= SAME_TARGET:
        return 0
    rows = (session.query(NewsItem).filter(NewsItem.band == "kept", NewsItem.vec.isnot(None), NewsItem.ts >= now - 2 * 86400)
            .order_by(NewsItem.ts.desc()).limit(300).all())
    if len(rows) < 6:
        return 0
    X = np.vstack([ST.unpack(r.vec) for r in rows])
    S = X @ X.T
    done = {(a, b) for a, b in session.query(NewsPair.a, NewsPair.b).all()}
    pairs = sorted(((float(S[i, k]), rows[i].text, rows[k].text) for i in range(len(rows)) for k in range(i + 1, len(rows))
                    if rows[i].text != rows[k].text and (rows[i].text[:240], rows[k].text[:240]) not in done), reverse=True)
    line, _ = same_line(session)
    top = pairs[:12]
    mid = [p for p in pairs[12:] if line - 0.15 <= p[0] < line + 0.1]
    pick = top + mid[::max(1, len(mid) // 12)][:12] + pairs[12:][::max(1, len(pairs) // 6)][:6]
    pick = pick[:SAME_PAIRS_RUN]
    if not pick:
        return 0
    res = ask("For each pair of news headlines: do both report the SAME news event (the same incident, decision or announcement "
              "about the same company), not just the same topic?\n"
              + "\n".join(f'{i + 1}. "{a[:180]}" | "{b[:180]}"' for i, (_, a, b) in enumerate(pick))
              + '\nAnswer JSON only: {"same": [numbers of the pairs that are the same event]}', max_tokens=200)
    if not isinstance(res, dict):
        return 0
    yes = set()
    for x in res.get("same") or []:
        try:
            yes.add(int(x))
        except (TypeError, ValueError):
            pass
    for i, (x, a, b) in enumerate(pick):
        session.add(NewsPair(ts=now, sim=round(x, 4), same=1 if i + 1 in yes else 0, a=a[:240], b=b[:240]))
    session.commit()
    _line.update(v=None)
    return len(pick)


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        out = collect(session, now)
        try:
            out["same_pairs"] = calibrate_same(session, now)
        except Exception as e:
            session.rollback()
            print(f"⚠️ news same-story calibration: {e}")
        return out
    finally:
        if own:
            session.close()


def status(session, now=None):
    from engine import stream_model as SM
    now = now or time.time()
    m = SM.current(session, "news")
    day = session.query(NewsItem).filter(NewsItem.seen_ts >= now - 86400)
    bad = {u: v for u, v in _st["feeds"].items() if not str(v).startswith("OK")}
    line, how = same_line(session)
    return {"last_read": _st["last"], "read_24h": day.count(), "kept_24h": day.filter(NewsItem.band == "kept").count(),
            "mediacloud_error": _st["mc_error"], "feeds_not_ok": bad,
            "classifier": m.info() if m else "not trained yet — the old word rules still decide which news counts",
            "classifier_last": SM.last_attempt("news"),
            "same_story_line": line, "same_story_line_from": how,
            "same_pairs_judged": session.query(NewsPair).count()}
