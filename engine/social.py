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


def _check(session, sid, titles, company, check=True, ask=None, pool=None, gate=None):
    """6 Dec 2026: the posts come from EVERY public Bluesky post (engine/stream), matched to the story by meaning
    (engine/stream_match) and kept only when the AI reads them as about this story (engine/relevance). No search
    words. Unchecked results are stored as UNCHECKED and nothing reads them."""
    from engine.stream_match import match_story, refresh_engagement, _eng
    rec = SocialSignal(sid=sid, ts=time.time(), source="bluesky", query="every post, matched by meaning (gate 2)")
    try:
        if gate is None and ask is not None:
            from engine.relevance import about_story
            gate = lambda texts: about_story(sid, titles[0], company, texts, ask)
        kept, status = match_story(session, sid, titles[0], company, gate=gate, pool=pool)
        if status == "UNCHECKED":
            from engine.relevance import status as rs
            rec.status, rec.error = "UNCHECKED", ("posts not checked for relevance: " + str(rs()["last_error"]))[:300]
        else:
            refresh_engagement(session, [p.uri for p in kept])
            items = [{"text": p.text[:280], "handle": p.handle or "", "likes": p.likes or 0, "reposts": p.reposts or 0,
                      "quotes": 0, "replies": p.replies or 0,
                      "url": f"https://bsky.app/profile/{p.handle or p.did}/post/{p.uri.rsplit('/', 1)[-1]}",
                      "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.ts))} for p in kept]
            out = summarize(items)
            rec.posts, rec.likes, rec.reposts, rec.replies = out["posts"], out["likes"], out["reposts"], out["replies"]
            rec.sample = json.dumps(out["sample"])
            rec.checked = 1
    except Exception as e:
        session.rollback()
        rec.status, rec.error = "ERROR", str(e)[:300]
    session.add(rec)
    session.commit()
    return rec


def watched_stories(session):
    """[(sid, headline, company, listed)] — the listed stories (their listing headline: the topic they were listed on)
    and the strongest unlisted candidates. The Bluesky checks run on these, and the stream keeps every post close in
    meaning to one of them, food-sounding or not (12 Dec 2026: a DoorDash data breach is not "food", so its talk was
    thrown away before anyone looked)."""
    out = []
    for n in session.query(Narrative).filter(Narrative.status == "LISTED").all():
        snap = json.loads(n.snapshot or "{}")
        out.append((n.sid, snap.get("listed_title") or n.title, snap.get("company") or snap.get("lead_brand"), True))
    import sqlalchemy as sa
    try:
        row = session.execute(sa.text("SELECT story_index FROM arena_readings WHERE arena = 'everyday' "
                                      "ORDER BY ts DESC LIMIT 1")).fetchone()
    except Exception:
        session.rollback()
        row = None
    if row:
        have = {x[0] for x in out}
        cands = sorted([x for x in json.loads(row[0]) or [] if not x.get("listed") and x.get("sid") not in have],
                       key=lambda x: x.get("score") or 0, reverse=True)[:CANDIDATES_PER_RUN]
        out += [(x["sid"], x["title"], x.get("company"), False) for x in cands]
    return out


def run_social_checks():
    """Listed stories every LISTED_EVERY_MIN, the strongest unlisted candidates every CANDIDATE_EVERY_MIN — from the
    stream (engine/stream). Needs no Bluesky login for the matching; the login only adds likes and reposts."""
    session = SessionLocal()
    try:
        now = time.time()
        last = {}
        for r in session.query(SocialSignal).filter(SocialSignal.source == "bluesky", SocialSignal.ts >= now - 3 * 3600).all():
            last[r.sid] = max(last.get(r.sid, 0), r.ts)
        jobs = [(sid, [title], company) for sid, title, company, listed in watched_stories(session)
                if now - last.get(sid, 0) >= (LISTED_EVERY_MIN if listed else CANDIDATE_EVERY_MIN) * 60]
        if not jobs:
            return
        from engine.stream_match import recent
        pool = recent(session, now)
        if not pool[0]:
            return                                   # the stream has nothing yet (just deployed, or not running)
        done = []
        for sid, titles, company in jobs[:MAX_SEARCHES_RUN]:   # listed stories first: they get the AI budget first
            done.append(_check(session, sid, titles, company, pool=pool))
        print(f"🦋 bluesky (stream): {len(done)} stories — " +
              ", ".join(f"{r.sid[:6]}={r.posts if r.status == 'OK' else r.status}" for r in done[:6]))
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
