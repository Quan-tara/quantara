"""
What people SEE of a narrative (6 Dec 2026).

A narrative is grouped and matched by a neutral belief sentence ("Stores use your data to raise prices"): no brand, no
emotion, so stories about different brands meet in one place. That sentence is right for matching and wrong for people:
it reads like a report. This module writes, for every live narrative, what a regular person sees on the board:

  headline  the belief as people would say it to a friend — about a kind of company, never one brand, plain words
  new       what happened most recently, naming its brand ("The FTC is now investigating Walmart and United")
  quote     one real Bluesky post that carries it (chosen by the AI from the posts the gate kept), or none

Only facts from the story headlines are used; a suspicion stays a suspicion ("fans think…"). The neutral sentence keeps
doing the grouping and is still shown, small, on the narrative's own page. Rewritten when a newer story joins the
narrative (at most every REDO_H hours), within its own daily share of AI calls.
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

V = 4                    # version of the prompt below: a higher one rewrites every narrative once (3 = quotes: US food only;
                         # 4 = 17 Dec 2026: a headline people want to click — the freshest concrete detail plus a twist)
                         # (2: the headline is the belief, never one brand — the brand goes in "what's new")
REDO_H = 3               # a narrative's text is rewritten at most this often (when a newer story joined it)
MAX_PER_RUN = 4
DAILY_CALLS = 45         # ~35 live narratives rewritten once for a new prompt, plus rewrites when a newer story joins
DAYS = 14                # live = a story in this many days
QUOTE_DAYS = 7
QUOTE_CANDIDATES = 6

_calls = {"day": None, "n": 0}
_state = {"last": None}


class NarrativeVoice(Base):
    __tablename__ = "narrative_voice"

    belief_id    = Column(Integer, primary_key=True)
    headline     = Column(String(140), nullable=True)
    new          = Column(String(220), nullable=True)
    quote_text   = Column(Text, nullable=True)
    quote_handle = Column(String(120), nullable=True)
    quote_uri    = Column(String(200), nullable=True)
    basis        = Column(String(16), nullable=True)      # the newest story's sid when it was written
    v            = Column(Integer, nullable=True)
    ts           = Column(Float, nullable=True)


_PROMPT = """You write what people see for a narrative on a site where regular Americans follow trouble at food brands.
A narrative is a belief people retell that is BIGGER than any one company — it jumps from brand to brand. The stories
below are its evidence. The headline decides whether anyone clicks: a busy parent, a teenager, a retiree must get it in
two seconds AND want to know more.

The belief (neutral wording, used inside the site): "{claim}"
Recent stories that carry it, newest first:
{stories}

Write:
- "headline": at most 14 words, about a kind of company (stores, fast-food chains, snack makers...) — NO brand name.
  Build it from the most striking CONCRETE detail in the stories — a number, a price, a product, a moment ("nearly $7 for
  a chalupa", "metal flakes in bread", "1,000 jobs cut before Christmas") — and give it a twist people feel: a contrast
  ("The tariffs got refunded. Your prices didn't come down."), what it means for you ("check your pantry"), or an open
  question ("your go-to spot might be next"). Use "you" or "your" where it fits.
  ONLY facts the stories state: never say more than they do. A claim, a lawsuit or a suspicion stays one ("may", "people
  say", "sued for"); do not say a company hid, lied or knew unless a story says so.
  Everyday words — no jargon (not "surveillance pricing", "shrinkflation", "dynamic pricing", "consumers", "narrative").
  No exclamation marks, no ALL CAPS, no "you won't believe", no "shocking".
- "new": one short sentence, at most 20 words: what happened in the newest story, naming its brand, in plain words.
  Only what the story says: if it is a suspicion or a claim, keep it one ("fans think...", "people say...").
{quote_part}
Flat headlines (too general — do NOT write like this):
"Big stores pocket the cash they owe you"
"Fast food chains are charging you more for worse food than ever"
Good headlines (from other narratives):
"The tariffs got refunded. Your prices didn't come down."
"Nearly $7 for a chalupa, and people are done paying it"
"Metal flakes in bread, lead in canned peaches: check your pantry"
"1,000 jobs cut right before Christmas, while your grocery bill keeps climbing"
Answer JSON only: {{"headline": "...", "new": "..."{quote_json}}}"""

_QUOTE = """- "quote": the number of the ONE post below that best says this belief in a real person's words - clear on its own,
  on topic, about FOOD OR DRINK in the UNITED STATES (not medicine or devices, not another country), no insults at a private
  person, no slurs, no swearing at someone. 0 if none fits.
Posts:
{posts}
"""


def _budget(now):
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if _calls["day"] != day:
        _calls.update(day=day, n=0)
    return DAILY_CALLS - _calls["n"]


def _clean(x, n):
    x = " ".join(str(x or "").split()).strip().strip('"').strip()
    return x[:n] or None


def _posts(session, ids, now):
    try:
        from engine.narrative_posts import NarrativePost as P
    except Exception:
        return []
    rows = (session.query(P.text, P.handle, P.uri, P.eng).filter(P.belief_id.in_(ids), P.about == 1, P.ts >= now - QUOTE_DAYS * 86400,
                                                                 P.text.isnot(None))
            .order_by(P.eng.desc().nullslast(), P.ts.desc()).limit(40).all())
    out, seen = [], set()
    for t, h, u, e in rows:
        t = " ".join((t or "").split())
        if not (25 <= len(t) <= 300) or t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append({"text": t, "handle": h, "uri": u})
        if len(out) >= QUOTE_CANDIDATES:
            break
    return out


def post_url(handle, uri):
    """at://did/app.bsky.feed.post/rkey → the bsky.app page of that post."""
    try:
        did, _, rkey = (uri or "").replace("at://", "").split("/", 2)
        return f"https://bsky.app/profile/{handle or did}/post/{rkey}"
    except Exception:
        return None


def write(session, b, now, ask=None):
    """One narrative's headline, what's new and quote → the stored row (or None when the AI gave nothing usable)."""
    from engine.beliefs import BeliefLink, _ids_into, _dedupe
    ids = _ids_into(session, b.id)
    links = _dedupe(session.query(BeliefLink.sid, BeliefLink.ts, BeliefLink.brand, BeliefLink.title, BeliefLink.variant,
                                  BeliefLink.weight).filter(BeliefLink.belief_id.in_(ids)).order_by(BeliefLink.ts.desc()).all())
    if not links:
        return None
    stories = "\n".join(f'- {time.strftime("%d %b", time.gmtime(l.ts))} [{l.brand or "?"}] {(l.title or "")[:200]}' for l in links[:6])
    posts = _posts(session, ids, now)
    prompt = _PROMPT.format(claim=b.claim or b.name, stories=stories,
                            quote_part=_QUOTE.format(posts="\n".join(f'{i + 1}. "{p["text"]}"' for i, p in enumerate(posts))) if posts else "",
                            quote_json=', "quote": 0' if posts else "")
    if ask is None:
        from engine.narratives import ask_json as ask
    _calls["n"] += 1
    try:
        res = ask(prompt, max_tokens=260)
    except Exception:
        res = None
    head = _clean((res or {}).get("headline"), 140)
    if not head:
        try:
            from engine.narratives import _ask_state
            _state["last"] = f"the AI gave no usable answer ({_ask_state.get('last_error') or '?'}) — tried again next run"
        except Exception:
            _state["last"] = "the AI gave no usable answer"
        return None
    _state["last"] = None
    q = None
    try:
        k = int((res or {}).get("quote") or 0)
        q = posts[k - 1] if 1 <= k <= len(posts) else None
    except (TypeError, ValueError):
        q = None
    row = session.get(NarrativeVoice, b.id) or NarrativeVoice(belief_id=b.id)
    row.headline, row.new = head, _clean((res or {}).get("new"), 220)
    row.quote_text, row.quote_handle, row.quote_uri = (q["text"], q["handle"], q["uri"]) if q else (None, None, None)
    row.basis, row.v, row.ts = links[0].sid, V, now
    session.merge(row)
    session.commit()
    return row


def _live(session, now):
    from engine.beliefs import Belief
    return (session.query(Belief).filter(Belief.merged_into.is_(None), Belief.retired.is_(None), Belief.last_ts >= now - DAYS * 86400)
            .order_by(Belief.last_ts.desc()).all())


def _due(session, b, now):
    """No text yet, an older prompt, or a newer story joined it (and the last text is REDO_H old)."""
    from engine.beliefs import BeliefLink, _ids_into
    row = session.get(NarrativeVoice, b.id)
    if row is None or (row.v or 0) < V:
        return True
    newest = (session.query(BeliefLink.sid).filter(BeliefLink.belief_id.in_(_ids_into(session, b.id)))
              .order_by(BeliefLink.ts.desc()).first())
    return bool(newest) and newest[0] != row.basis and now - (row.ts or 0) >= REDO_H * 3600


def run(session=None, now=None, ask=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        NarrativeVoice.__table__.create(bind=session.get_bind(), checkfirst=True)
        done = 0
        # the narratives people can see first: ones carrying a story on the board, then the busiest
        try:
            from engine.beliefs import board_live
            shown = [n["id"] for n in board_live(session, now)["narratives"]]
        except Exception:
            shown = []
        live = _live(session, now)
        order = sorted(live, key=lambda b: (b.id not in shown, shown.index(b.id) if b.id in shown else 0, -b.last_ts))
        for b in order:
            if done >= MAX_PER_RUN or _budget(now) <= 0:
                break
            if not _due(session, b, now):
                continue
            try:
                if write(session, b, now, ask) is None:
                    break                                   # the AI is not answering: try again next run
            except Exception as e:
                session.rollback()
                _state["last"] = f"{type(e).__name__}: {e}"[:160]
                break
            done += 1
        if done:
            print(f"🗣 narrative headlines written: {done}")
        return done
    finally:
        if own:
            session.close()


def for_ids(session, ids):
    """{belief_id: {headline, new, quote}} for the ids given (rows not written yet are left out)."""
    if not ids:
        return {}
    try:
        rows = session.query(NarrativeVoice).filter(NarrativeVoice.belief_id.in_(list(ids))).all()
    except Exception:
        session.rollback()
        return {}
    return {r.belief_id: {"headline": r.headline, "new": r.new,
                          "quote": {"text": r.quote_text, "handle": r.quote_handle, "url": post_url(r.quote_handle, r.quote_uri)}
                          if r.quote_text else None} for r in rows}


def status(session, now=None):
    now = now or time.time()
    try:
        live = _live(session, now)
        have = {r.belief_id for r in session.query(NarrativeVoice.belief_id).filter(NarrativeVoice.v >= V).all()}
    except Exception:
        session.rollback()
        return {"error": "not set up yet"}
    return {"live": len(live), "written": sum(1 for b in live if b.id in have),
            "calls_today": _calls["n"] if _calls["day"] == time.strftime("%Y-%m-%d", time.gmtime(now)) else 0,
            "last_problem": _state["last"]}
