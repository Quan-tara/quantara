"""
Attention layer — test phase (21 Nov 2026)
==========================================
What pulls people's attention to a food brand often comes BEFORE anything we'd call pressure:
a creator's video, a brand being laughed at, a new creator brand nobody had on the list.

  brands that grow   a relevant headline (or video title) naming no known brand is asked to the AI once:
                     "which brand is this about?". A name seen in 2+ separate stories becomes an active
                     brand and is used everywhere like a listed one (gates, grouping, Bluesky, players).
  YouTube discovery  every 2 hours one search for food-drama videos of the last 48 h (≈ 1,200 of the
                     8,000 daily quota units). A big video about a brand (50k+ views) is recorded and
                     triggers a news search for it — so the story can be listed as soon as outlets cover it.
                     A video alone never lists a story or counts in the index.
  ridicule           roasts, memes and viral jokes about a brand stay OUT of the index, but are recorded.
  forward log        'attention' warnings (one per brand per week): a video with 200k+ views, a ridicule
                     story with score 15+, a new brand. The track record checks whether attention comes
                     before damage. Only then could it ever count.

6 Dec 2026: brand and kind are judged by MEANING (the AI reads each title: which US food & drink brand is it about, if any,
and are people laughing at it, reporting trouble, or neither). No word lists, no capitalised-word guessing: "need" or
"popular chain" are not brands, Netflix or Pyrex are not food brands. Learned brands are confirmed the same way (the ones
learned before are checked once; the rejected leave the brand lists).

Method start: the rules changed today, so the 'normal' level, the forward log's main numbers and the
narratives count only from METHOD_VERSION's start (stored the first time this version runs).
"""

import re
import time

from db.models import AttentionItem, BrandAsk, LearnedBrand, MethodStart, SocialSignal

DAY = 86400
METHOD_VERSION = "2026-11-21-wide"
ACTIVE_HITS = 2
YT_EVERY_S = 2 * 3600
YT_WINDOW_H = 72
VIDEO_MIN_VIEWS = 50_000
VIDEO_WARN_VIEWS = 200_000
RIDICULE_WARN_SCORE = 15.0
YT_QUERIES = [
    "found mold in food brand", "fast food exposed", "fast food price outrage", "snack brand controversy",
    "MrBeast Feastables Lunchly", "Prime drink controversy", "restaurant chain backlash", "worst fast food experience",
    "food recall viral", "fast food worker viral video", "grocery store prices viral", "drink brand lawsuit",
    # 28 Nov 2026: creator food drama (the reviews people actually talk about)
    "food reviewer exposes restaurant", "honest fast food review worst", "fast food ranked worst",
    "food influencer controversy", "tiktok food drama", "I tried the viral fast food", "restaurant review gone wrong",
    "fast food portions smaller now", "snack tastes different now", "new menu item review disgusting",
]
JUDGE_V = 2
JUDGE_BATCH = 20
JUDGE_CALLS_RUN = 2
CHECK_BATCH = 40
_method = {}


# ─────────────────────────────────────────────
# METHOD START
# ─────────────────────────────────────────────
def method_start_of(session, version):
    """The start of any named rules version (written the first time it is asked for)."""
    if version in _method:
        return _method[version]
    row = session.query(MethodStart).filter(MethodStart.version == version).first()
    if not row:
        row = MethodStart(version=version, ts=time.time())
        session.add(row)
        session.commit()
        print(f"📏 Measuring restarts with rules {version}")
    _method[version] = row.ts
    return row.ts


def method_start(session):
    if METHOD_VERSION in _method:
        return _method[METHOD_VERSION]
    row = session.query(MethodStart).filter(MethodStart.version == METHOD_VERSION).first()
    if not row:
        row = MethodStart(version=METHOD_VERSION, ts=time.time())
        session.add(row)
        session.commit()
        print(f"📏 Measuring restarts with rules {METHOD_VERSION}")
    _method[METHOD_VERSION] = row.ts
    return row.ts


# ─────────────────────────────────────────────
# BRANDS THAT GROW
# ─────────────────────────────────────────────
_JUDGE = """Headlines or video titles from US food & drink news and social media:
{items}

For each one:
- brand: the food or drink brand it is mainly about — a restaurant chain, grocer, food / drink / snack maker or delivery app
  that sells in the US — as written. null if there is none, or if the name is a publication or website, a social platform,
  a film or show, a cookware or household brand, a benefit program, a person, a place or a generic food.
- about: "ridicule" if people are laughing at or mocking the brand, "trouble" if it reports a problem, complaint or
  controversy for the brand, "other" for anything else (reviews, recipes, rankings, launches, fun).
Answer JSON only: {{"r": {{"1": {{"brand": "Wendy's", "about": "other"}}, "2": {{"brand": null, "about": "other"}}}}}}"""

_CHECK = """Is each name a food or drink brand that sells in the US (a restaurant chain, grocer, food / drink / snack maker or
delivery app)? Not a publication, website, platform, film or show, cookware or household brand, benefit program, person or place.
{items}
Answer JSON only: {{"r": {{"1": true, "2": false}}}}"""


def judge(session, titles, calls=JUDGE_CALLS_RUN):
    """{title: (brand or None, about)} by meaning — cached per title (BrandAsk v2); at most `calls` AI calls for new ones."""
    from engine.narratives import ask_json
    keys = list(dict.fromkeys(t[:300] for t in titles if t))
    out = {}
    if not keys:
        return out
    for i in range(0, len(keys), 200):
        for t, b, a in (session.query(BrandAsk.title, BrandAsk.brand, BrandAsk.about)
                        .filter(BrandAsk.title.in_(keys[i:i + 200]), BrandAsk.v == JUDGE_V).all()):
            out[t] = (b, a or "other")
    todo = [t for t in keys if t not in out]
    now = time.time()
    for k in range(calls):
        batch = todo[k * JUDGE_BATCH:(k + 1) * JUDGE_BATCH]
        if not batch:
            break
        got = ask_json(_JUDGE.format(items="\n".join(f"{i + 1}. {t.replace(chr(10), ' ')}" for i, t in enumerate(batch))),
                       60 + 30 * len(batch))
        r = (got or {}).get("r") if isinstance(got, dict) else None
        if not isinstance(r, dict):
            break                                         # AI unavailable: the rest waits for the next run
        for i, t in enumerate(batch):
            x = r.get(str(i + 1))
            if not isinstance(x, dict):
                continue
            b = (str(x.get("brand")).strip()[:60] if x.get("brand") else "") or None
            if b and _clean_name(b) == "":
                b = None
            a = x.get("about") if x.get("about") in ("ridicule", "trouble", "other") else "other"
            session.add(BrandAsk(title=t, brand=b, about=a, v=JUDGE_V, ts=now))
            out[t] = (b, a)
        session.flush()
    return out


def _known(name):
    from engine.everyday import FOOD_BRANDS, GROCERS, brand_in
    n = _clean_name(name)
    return bool(n) and (n in FOOD_BRANDS or n in GROCERS or bool(brand_in([name])))


_added = set()


def refresh(session):
    """Put the confirmed active learned brands into the brand lists the whole code uses (and take rejected ones out)."""
    from engine import everyday as E
    rows = session.query(LearnedBrand).filter(LearnedBrand.status.in_(("active", "rejected"))).all()
    added = []
    for r in rows:
        if r.status == "active" and r.checked == 1 and r.name not in E.FOOD_BRANDS and r.name not in E.GROCERS:
            E.FOOD_BRANDS.append(r.name)
            _added.add(r.name)
            added.append(r.name)
        elif r.status == "rejected" and r.name in E.FOOD_BRANDS and (r.name in _added or r.checked == -1):
            E.FOOD_BRANDS.remove(r.name)
            _added.discard(r.name)
    return added


def check_learned(session):
    """Brands learned before 6 Dec were named without the food & drink question: each is checked once by meaning;
    the ones that are not US food & drink brands are rejected (and leave the brand lists). → how many checked."""
    from engine.narratives import ask_json
    rows = session.query(LearnedBrand).filter(LearnedBrand.checked.is_(None)).limit(CHECK_BATCH).all()
    if not rows:
        return 0
    got = ask_json(_CHECK.format(items="\n".join(f"{i + 1}. {r.shown or r.name}" for i, r in enumerate(rows))), 30 + 8 * len(rows))
    res = (got or {}).get("r") if isinstance(got, dict) else None
    if not isinstance(res, dict):
        return 0
    n = 0
    for i, r in enumerate(rows):
        x = res.get(str(i + 1))
        if x is None:
            continue
        r.checked = 1 if x is True or str(x).lower() == "true" else -1
        if r.checked == -1:
            r.status = "rejected"
        n += 1
    session.commit()
    refresh(session)
    return n


def _learn(session, name, title):
    """A brand the AI named that the lists don't have: watched; active after ACTIVE_HITS separate stories."""
    from engine.everyday import NON_US_BRANDS
    n = _clean_name(name)
    if not n or n in NON_US_BRANDS or _known(name):
        return None
    now = time.time()
    b = session.query(LearnedBrand).filter(LearnedBrand.name == n).first()
    if b and b.status == "rejected":
        return None
    if not b:
        b = LearnedBrand(name=n, shown=name.strip()[:60], hits=0, first_seen=now, last_seen=now, status="watch",
                         example=title[:300], checked=1)
        session.add(b)
        session.flush()
    b.hits = (b.hits or 0) + 1
    b.last_seen = now
    if b.status != "active" and b.hits >= ACTIVE_HITS and b.checked == 1:
        b.status = "active"
        _item(session, "new brand", n, f"New brand on the list: {b.shown or n}", None, b.hits, "AI", "nb:" + n, v=JUDGE_V)
        _warn(session, n, f"new brand: {b.shown or n} — {title[:200]}", "new brand")
        return b.shown or n
    return None


def _clean_name(name):
    n = re.sub(r"\s+", " ", (name or "").strip().strip("\"'.,")).lower().replace("’", "'")
    if not (2 <= len(n) <= 40) or n in ("null", "none", "unknown"):
        return ""
    return n


def learn_from(session, judged):
    """judged: {title: (brand, about)} — brands the lists don't have are watched / activated."""
    newly = [x for x in (_learn(session, b, t) for t, (b, a) in judged.items() if b) if x]
    session.commit()
    if newly:
        refresh(session)
        print(f"🆕 New brands on the list: {', '.join(newly)}")
    return newly


# ─────────────────────────────────────────────
# RECORDING
# ─────────────────────────────────────────────
def _item(session, kind, brand, title, url, size, source, key, v=None):
    old = session.query(AttentionItem).filter(AttentionItem.key == key).first() if key else None
    if old:
        old.size = max(old.size or 0, size or 0)
        if v and old.v != v:
            old.v, old.brand = v, brand
        return old
    it = AttentionItem(ts=time.time(), kind=kind, brand=brand, title=(title or "")[:500], url=url,
                       size=size, source=(source or "")[:80], key=(key or "")[:120] or None, v=v)
    session.add(it)
    return it


def _warn(session, brand, title, label):
    """Forward log 'attention' — one per brand per week, only for brands the track record can check."""
    try:
        from db.models import ForwardLog
        from engine.reality import DEDUPE_D, _dup_key, brand_key
        b = brand_key(brand)
        if not b:
            return
        now = time.time()
        known = {_dup_key(x, t) for (x, t) in session.query(ForwardLog.brand, ForwardLog.title)
                 .filter(ForwardLog.kind == "attention", ForwardLog.ts >= now - DEDUPE_D * DAY).all()}
        if _dup_key(b, title) in known:
            return
        session.add(ForwardLog(ts=now, kind="attention", brand=b, title=(title or "")[:300], label=label))
    except Exception as e:
        print(f"⚠️ attention log error: {e}")


RIDICULE_MIN_SCORE = 8.0


def record_rows(session, rows):
    """Called each index reading with all story rows: the headlines that matter (score ≥ RIDICULE_MIN_SCORE) are read by
    meaning — which food & drink brand, and are people laughing at it. Ridicule is recorded; brands the lists don't have
    are learned. Recorded only."""
    try:
        check_learned(session)
    except Exception as e:
        session.rollback()
        print(f"⚠️ learned brands check: {e}")
    cand = sorted([r for r in rows if r.get("title") and (r.get("score") or 0) >= RIDICULE_MIN_SCORE],
                  key=lambda r: -(r.get("score") or 0))
    if not cand:
        return
    j = judge(session, [r["title"] for r in cand])
    for r in cand:
        b, about = j.get(r["title"][:300], (None, None))
        if b and about == "ridicule":
            _item(session, "ridicule", _clean_name(b), r["title"], r.get("url"), r.get("score"), r.get("source"),
                  "rd:" + r["title"][:110], v=JUDGE_V)
            if (r.get("score") or 0) >= RIDICULE_WARN_SCORE:
                _warn(session, b, r["title"], "ridicule")
    session.commit()
    learn_from(session, j)


# ─────────────────────────────────────────────
# YOUTUBE DISCOVERY
# ─────────────────────────────────────────────
_yt = {"last": 0.0, "pos": 0}


def run_youtube_discovery():
    from db.database import SessionLocal
    from engine import youtube as Y
    if not Y.configured() or time.time() < Y._state["blocked_until"] or time.time() - _yt["last"] < YT_EVERY_S:
        return
    session = SessionLocal()
    try:
        if Y._units_today(session) + Y.UNITS_PER_CHECK > Y.DAILY_UNITS:
            return
        _yt["last"] = time.time()
        q = YT_QUERIES[_yt["pos"] % len(YT_QUERIES)]
        _yt["pos"] += 1
        rec = SocialSignal(sid="ytdiscover", ts=time.time(), source="youtube", query=q[:200])
        try:
            from datetime import datetime, timedelta, timezone
            after = (datetime.now(timezone.utc) - timedelta(hours=YT_WINDOW_H)).strftime("%Y-%m-%dT%H:%M:%SZ")
            d = Y._get("search", {"part": "id", "q": q, "type": "video", "maxResults": 25, "publishedAfter": after,
                                  "relevanceLanguage": "en", "order": "relevance"})
            ids = [it["id"]["videoId"] for it in d.get("items", []) if it.get("id", {}).get("videoId")]
            vids = Y._get("videos", {"part": "snippet,statistics", "id": ",".join(ids)}).get("items", []) if ids else []
            rec.posts = len(vids)
        except Exception as e:
            rec.status, rec.error = "ERROR", str(e)[:300]
            session.add(rec)
            session.commit()
            print(f"⚠️ youtube discovery: {e}")
            return
        session.add(rec)
        n_big = 0
        from engine.everyday import english_only
        big = [v for v in vids if english_only((v.get("snippet") or {}).get("title") or "")
               and int((v.get("statistics") or {}).get("viewCount") or 0) >= VIDEO_MIN_VIEWS]
        j = judge(session, [(v.get("snippet") or {}).get("title") or "" for v in big], calls=2)
        for v in big:
            sn = v.get("snippet") or {}
            title, views = sn.get("title") or "", int((v.get("statistics") or {}).get("viewCount") or 0)
            b, about = j.get(title[:300], (None, None))
            if not b:
                continue                                  # not about a US food & drink brand
            n_big += 1
            _item(session, "video", _clean_name(b), title, f"https://www.youtube.com/watch?v={v['id']}", views,
                  sn.get("channelTitle"), "yt:" + v["id"], v=JUDGE_V)
            if views >= VIDEO_WARN_VIEWS:
                _warn(session, b, title, "video")
        session.commit()
        learn_from(session, j)
        print(f"📺 youtube discovery '{q}': {len(vids)} videos, {n_big} big ones about a food & drink brand")
    finally:
        session.close()


def news_triggers(session, hours=12, limit=2):
    """Big brand videos of the last hours → [{'brand', 'words'}] for a Google News search."""
    from engine.discovery import _topic
    rows = (session.query(AttentionItem).filter(AttentionItem.kind == "video", AttentionItem.ts >= time.time() - hours * 3600)
            .order_by(AttentionItem.size.desc()).limit(limit * 3).all())
    out, seen = [], set()
    for r in rows:
        if r.brand in seen:
            continue
        seen.add(r.brand)
        out.append({"brand": r.brand, "words": _topic([r.title] * 3, r.brand)[:2]})
        if len(out) >= limit:
            break
    return out


# ─────────────────────────────────────────────
# BOARD (moderators)
# ─────────────────────────────────────────────
def board(session, hours=72):
    since = time.time() - hours * 3600
    rejected = {n for (n,) in session.query(LearnedBrand.name).filter(LearnedBrand.status == "rejected").all()}
    items = [i for i in session.query(AttentionItem).filter(AttentionItem.ts >= since, AttentionItem.v == JUDGE_V)
             .order_by(AttentionItem.ts.desc()).all() if i.brand not in rejected]
    pick = lambda k, key: sorted([i for i in items if i.kind == k], key=key)[:8]
    row = lambda i: {"kind": i.kind, "brand": i.brand, "title": i.title, "url": i.url, "size": i.size,
                     "source": i.source, "ts": i.ts}
    watch = (session.query(LearnedBrand).filter(LearnedBrand.status != "rejected", LearnedBrand.checked == 1)
             .order_by(LearnedBrand.last_seen.desc()).limit(12).all())
    picked = pick("video", lambda i: -(i.size or 0))
    vids = [row(i) for i in picked]
    try:
        from engine.comments import for_videos
        ids = [(i.key or "")[3:] for i in picked]
        cm = for_videos(session, ids)
        for v, vid in zip(vids, ids):
            v["comments"] = cm.get(vid)
    except Exception:
        pass
    return {"videos": vids,
            "ridicule": [row(i) for i in pick("ridicule", lambda i: -(i.size or 0))],
            "new_brands": [row(i) for i in pick("new brand", lambda i: -i.ts)],
            "watch": [{"name": b.shown or b.name, "hits": b.hits, "status": b.status, "example": b.example,
                       "last_seen": b.last_seen} for b in watch],
            "method": {"version": METHOD_VERSION, "since": method_start(session)}}
