"""
Social buzz recorder — Bluesky (test phase)
===========================================
How much are people POSTING about a story? For listed stories (every 30 min) and the
strongest unlisted candidates (hourly) we search Bluesky for the last 24 hours:
    query = brand + main topic word (e.g. "Starbucks drink"), English posts
and record: number of posts, likes, reposts, replies, and the most-liked posts.

Recorded only — not part of the story score yet. After a week or two we check whether
buzz runs ahead of news coverage; if it does, it can become part of the score.

Login: a free Bluesky account with an APP PASSWORD, read from the environment:
    BLUESKY_HANDLE, BLUESKY_APP_PASSWORD   (never stored in code or the database)
"""

import json
import re
import os
import time
from datetime import datetime, timezone, timedelta

import requests

from db.database import SessionLocal
from db.models import Narrative, SocialSignal

PDS = "https://bsky.social/xrpc"
LISTED_EVERY_MIN    = 30
CANDIDATE_EVERY_MIN = 60
CANDIDATES_PER_RUN  = 8
MAX_SEARCHES_RUN    = 12
PAGES               = 3        # up to 300 posts per search
BACKOFF_MIN         = 30
_state = {"jwt": None, "jwt_ts": 0.0, "blocked_until": 0.0, "warned": False}


def configured():
    return bool(os.getenv("BLUESKY_HANDLE") and os.getenv("BLUESKY_APP_PASSWORD"))


def _login(force=False):
    if _state["jwt"] and not force and time.time() - _state["jwt_ts"] < 90 * 60:
        return _state["jwt"]
    r = requests.post(f"{PDS}/com.atproto.server.createSession", timeout=20,
                      json={"identifier": os.getenv("BLUESKY_HANDLE", "").strip().lstrip("@"),
                            "password": os.getenv("BLUESKY_APP_PASSWORD", "").strip()})
    if r.status_code != 200:
        raise RuntimeError(f"login HTTP {r.status_code}: {r.text[:120]}")
    _state["jwt"], _state["jwt_ts"] = r.json()["accessJwt"], time.time()
    return _state["jwt"]


def _matches(text, words):
    t = (text or "").lower().replace("’", "'")
    return any(re.search(r"\b" + re.escape(w), t) for w in words)


def search(query, hours=24, must=None):
    """Posts in the last `hours` matching the query → summary dict.
    must = story words: only posts that also contain one of them are counted."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    posts, cursor = [], None
    for page in range(PAGES):
        params = {"q": query, "limit": 100, "sort": "latest", "since": since, "lang": "en"}
        if cursor:
            params["cursor"] = cursor
        for attempt in (1, 2):
            r = requests.get(f"{PDS}/app.bsky.feed.searchPosts", params=params, timeout=20,
                             headers={"Authorization": f"Bearer {_login(force=attempt == 2)}"})
            if r.status_code == 401 and attempt == 1:
                continue                      # token expired → log in again once
            break
        if r.status_code != 200:
            raise RuntimeError(f"search HTTP {r.status_code}: {r.text[:120]}")
        d = r.json()
        posts += d.get("posts", [])
        cursor = d.get("cursor")
        if not cursor or len(d.get("posts", [])) < 100:
            break
    brand_total = len(posts)
    if must:
        posts = [p for p in posts if _matches((p.get("record") or {}).get("text"), must)]
    items = [_item(p) for p in posts]
    out = summarize(items)
    sample = out["sample"]
    return {**out, "brand_total": brand_total, "items": items,
            "texts": [((p.get("record") or {}).get("text") or "")[:300] for p in posts],
            "handles": [((p.get("author") or {}).get("handle") or "") for p in posts],          # who posted (celebrity check)
            "engagement": [(p.get("likeCount") or 0) + 2 * ((p.get("repostCount") or 0) + (p.get("quoteCount") or 0))
                           for p in posts],
            "top_post": sample[0] if sample else None}


def _item(p):
    handle = (p.get("author") or {}).get("handle", "")
    rkey = (p.get("uri") or "").rsplit("/", 1)[-1]
    return {"text": ((p.get("record") or {}).get("text") or "")[:280], "handle": handle,
            "likes": p.get("likeCount") or 0, "reposts": p.get("repostCount") or 0,
            "quotes": p.get("quoteCount") or 0, "replies": p.get("replyCount") or 0,
            "url": f"https://bsky.app/profile/{handle}/post/{rkey}" if handle and rkey else None,
            "at": p.get("indexedAt")}


def about_posts(sid, title, company, posts, ask=None):
    """Raw Bluesky posts → only those the AI read as about this story (engine/relevance), or None when the AI
    could not check. The ONE gate every part of the site uses before a post is counted, drawn or shown
    (buzz panel, ✅ beyond the news, spread graph, bridges, who spreads it) — 1 Dec 2026."""
    from engine.relevance import about_story
    texts = [((p.get("record") or {}).get("text") or "") for p in posts]
    flags = about_story(sid, title, company, texts, ask)
    if flags is None:
        return None
    return [p for p, ok in zip(posts, flags) if ok]


def summarize(items):
    """Counts and the 5 most-liked posts, from a list of _item dicts."""
    top = sorted(items, key=lambda x: x["likes"] + 2 * x["reposts"], reverse=True)[:5]
    return {"posts": len(items), "likes": sum(x["likes"] for x in items),
            "reposts": sum(x["reposts"] + x["quotes"] for x in items), "replies": sum(x["replies"] for x in items),
            "sample": [{k: x[k] for k in ("text", "handle", "likes", "reposts", "url", "at")} for x in top]}


# words from our own Bluesky-story titles ("named in viral boycott lists online", "complaints surge") — they
# describe how we found the story, not what it is about, so they are never search words (29 Nov 2026)
_META_WORDS = set("""named lists list viral online surge surges complaints complaining normal posts post bluesky
alongside calls""".split())


def story_terms(title_list, company):
    """(company, story words) for a story that is clearly about a company, else None.
    Stories without a company, with a place as 'company', or in another language are skipped."""
    from engine.everyday import topic_words, english_only, BUZZ_GENERIC
    from engine.arenas import PLACES
    if not company or company.lower() in PLACES:
        return None
    titles = [t for t in (title_list or []) if english_only(t)]
    if not titles:
        return None
    from engine.everyday import FOOD_BRANDS
    from engine.social_first import _OTHER_NAMES
    names = {w for b in list(FOOD_BRANDS) + _OTHER_NAMES for w in b.lower().replace("'", " ").split() if len(w) > 2}
    words = topic_words(titles, company, n=3, exclude=BUZZ_GENERIC | _META_WORDS | names)
    if not words and any("boycott" in t.lower() for t in titles):
        words = ["boycott"]                      # "named in boycott lists": what people talk about is the boycott
    return (company, words) if words else None


def query_for(title_list, company):
    """Readable label of the search: '"McDonald's" + welsh/town/backlash'."""
    t = story_terms(title_list, company)
    return f'"{t[0]}" + ' + "/".join(t[1]) if t else None


def _check(session, sid, titles, company, check=True, ask=None):
    """Every found post is read by the AI (engine/relevance) and only posts about this story are counted and
    shown (1 Dec 2026). Unchecked results are stored as UNCHECKED and nothing reads them."""
    q = query_for(titles, company)
    terms = story_terms(titles, company)
    rec = SocialSignal(sid=sid, ts=time.time(), source="bluesky", query=q)
    if not terms:
        rec.status, rec.error = "ERROR", "no search words for this story"
    else:
        try:
            res = search(f'"{terms[0]}"', must=terms[1])
            items = res.get("items") or []
            if check:
                from engine.relevance import about_story, status as rs
                flags = about_story(sid, titles[0], terms[0], [x["text"] for x in items], ask)
                if flags is None:
                    rec.status, rec.error = "UNCHECKED", ("posts not checked for relevance: " + str(rs()["last_error"]))[:300]
                    items = []
                else:
                    items = [x for x, ok in zip(items, flags) if ok]
                    rec.checked = 1
            out = summarize(items)
            rec.posts, rec.likes, rec.reposts, rec.replies = out["posts"], out["likes"], out["reposts"], out["replies"]
            rec.sample = json.dumps(out["sample"])
        except Exception as e:
            rec.status, rec.error = "ERROR", str(e)[:300]
            if "HTTP 429" in str(e) or "login" in str(e):
                _state["blocked_until"] = time.time() + BACKOFF_MIN * 60
    session.add(rec)
    session.commit()
    return rec


def run_social_checks():
    if not configured():
        if not _state["warned"]:
            print("💤 Bluesky not configured (BLUESKY_HANDLE / BLUESKY_APP_PASSWORD) — social buzz skipped")
            _state["warned"] = True
        return
    if time.time() < _state["blocked_until"]:
        return
    session = SessionLocal()
    try:
        now = time.time()
        last = {}
        for r in session.query(SocialSignal).filter(SocialSignal.source == "bluesky", SocialSignal.ts >= now - 3 * 3600).all():
            last[r.sid] = max(last.get(r.sid, 0), r.ts)
        jobs = []
        for n in session.query(Narrative).filter(Narrative.status == "LISTED").all():
            if now - last.get(n.sid, 0) >= LISTED_EVERY_MIN * 60:
                snap = json.loads(n.snapshot or "{}")
                titles = [a["title"] for a in snap.get("articles", [])][:20] or [n.title]
                jobs.append((n.sid, titles, snap.get("company"), True))
        # strongest unlisted candidates of the food & drink arena
        import sqlalchemy as sa
        row = session.execute(sa.text("SELECT story_index FROM arena_readings WHERE arena = 'everyday' "
                                      "ORDER BY ts DESC LIMIT 1")).fetchone()
        if row:
            cands = sorted([x for x in json.loads(row[0]) or [] if not x.get("listed")],
                           key=lambda x: x.get("score") or 0, reverse=True)[:CANDIDATES_PER_RUN]
            for x in cands:
                if now - last.get(x["sid"], 0) >= CANDIDATE_EVERY_MIN * 60:
                    jobs.append((x["sid"], [x["title"]], x.get("company"), False))
        done = 0
        jobs = [j for j in jobs if query_for(j[1], j[2])]       # only stories with a clear company
        for sid, titles, company, listed in jobs[:MAX_SEARCHES_RUN]:
            rec = _check(session, sid, titles, company)          # listed stories first in `jobs`: they get the AI budget first
            done += 1
            if rec.status == "ERROR" and time.time() < _state["blocked_until"]:
                print(f"⏸ Bluesky paused {BACKOFF_MIN} min: {rec.error}")
                break
            time.sleep(1)
        if done:
            ok = session.query(SocialSignal).filter(SocialSignal.source == "bluesky", SocialSignal.ts >= now).all()
            print(f"🦋 bluesky: {done} stories checked — " +
                  ", ".join(f"{(r.query or '—')[:25]}={r.posts if r.status == 'OK' else 'ERR'}" for r in ok[:6]))
    finally:
        session.close()


def buzz_for(session, sid, moderator=False, hours=48):
    rows = (session.query(SocialSignal).filter(SocialSignal.sid == sid, SocialSignal.source == "bluesky",
                                               SocialSignal.ts >= time.time() - hours * 3600)
            .order_by(SocialSignal.ts).all())
    rows = [r for r in rows if r.status not in ("OLD", "UNCHECKED")]   # 1 Dec 2026: only AI-checked results are shown
    ok = [r for r in rows if r.status == "OK"]
    latest = rows[-1] if rows else None
    out = {"configured": configured(),
           "series": [[r.ts, r.posts] for r in ok],
           "latest": None}
    if latest:
        out["latest"] = {"ts": latest.ts, "query": latest.query, "status": latest.status, "error": latest.error,
                         "posts": latest.posts, "likes": latest.likes, "reposts": latest.reposts,
                         "replies": latest.replies}
        if moderator and latest.sample:
            out["latest"]["sample"] = json.loads(latest.sample)
    return out


def profiles(handles):
    """{handle: {"followers": n, "name": display name}} for up to 25 handles at a time (app.bsky.actor.getProfiles)."""
    out = {}
    hs = [h for h in dict.fromkeys(handles) if h]
    for i in range(0, len(hs), 25):
        r = requests.get(f"{PDS}/app.bsky.actor.getProfiles", params=[("actors", h) for h in hs[i:i + 25]], timeout=20,
                         headers={"Authorization": f"Bearer {_login()}"})
        if r.status_code != 200:
            raise RuntimeError(f"profiles HTTP {r.status_code}")
        for pr in r.json().get("profiles", []):
            out[pr.get("handle")] = {"followers": pr.get("followersCount") or 0, "name": pr.get("displayName") or pr.get("handle")}
    return out
