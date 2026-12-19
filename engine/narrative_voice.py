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
import re
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

V = 8                    # version of the prompt below: a higher one rewrites every narrative once (3 = quotes: US food only;
                         # 4 = a click headline from the freshest detail — read like a news outlet, dropped;
                         # 5 = 17 Dec 2026: the belief as gossip — passed on the way people tell it to each other;
                         # 6 = 17 Dec 2026: gossip + the case behind it ("…, like that $7 chalupa at Taco Bell") + a
                         #     question that invites people in;
                         # 7 = 18 Dec 2026: openings varied across the board, brand names keep their capitals, the case
                         #     never says more than its story (a franchisee is not the chain, a claim stays a claim);
                         # 8 = 18 Dec 2026: short again — the title is the belief alone (≤10 words), the case its own
                         #     small line "The latest: …", checked against its story by the second model)
                         # (2: the headline is the belief, never one brand — the brand goes in "what's new")
REDO_H = 3               # a narrative's text is rewritten at most this often (when a newer story joined it)
MAX_PER_RUN = 4
DAILY_CALLS = 45         # ~35 live narratives rewritten once for a new prompt, plus rewrites when a newer story joins
DAYS = 14                # live = a story in this many days
QUOTE_DAYS = 7
QUOTE_CANDIDATES = 6

_calls = {"day": None, "n": 0}
_state = {"last": None}
_skip = {}                 # 19 Dec 2026: a narrative whose answer broke the rules waits SKIP_H hours; the others go on
SKIP_H = 3


class NarrativeVoice(Base):
    __tablename__ = "narrative_voice"

    belief_id    = Column(Integer, primary_key=True)
    headline     = Column(String(320), nullable=True)      # what people see: the belief line + the case behind it
    belief_line  = Column(String(160), nullable=True)      # the belief as gossip — kept while the belief is the same
    case_line    = Column(String(160), nullable=True)      # the case people are talking about now — moves with the stories
    ask          = Column(String(140), nullable=True)      # the question that invites people in
    new          = Column(String(220), nullable=True)
    quote_text   = Column(Text, nullable=True)
    quote_handle = Column(String(120), nullable=True)
    quote_uri    = Column(String(200), nullable=True)
    basis        = Column(String(16), nullable=True)      # the newest story's sid when it was written
    v            = Column(Integer, nullable=True)
    ts           = Column(Float, nullable=True)


_PROMPT = """You write what people see for a narrative on a site where regular Americans follow trouble at food brands.
A narrative is a BELIEF people pass on to each other — bigger than any one company, it jumps from brand to brand. The
stories below are its evidence.

The belief (neutral wording, used inside the site): "{claim}"
Recent stories that carry it, newest first:
{stories}
{keep}{openings}
Real gossip always comes with the case that set it off. Write a short title, the case under it, and a question:
- "belief": the TITLE — the BELIEF told as GOSSIP, the way one person passes it on to another over coffee or in a group
  chat. AT MOST 10 WORDS. A hearsay frame ("Apparently…", "Word is…", "Heard that…", "Ever notice…?", "Funny how…"), a
  "they" doing something to "us"/"you", the feeling inside it. About a kind of company (fast-food chains, grocery chains,
  stores, snack makers…) — NO brand name, no numbers from one story: it must still fit when next week's stories arrive.
  NOT a news headline, NOT a report ("People believe that…"), NOT a slogan. One line, no second sentence.
- "case": the case people are talking about right now — the most striking recent story — shown under the title as
  "The latest: <case>". AT MOST 12 WORDS, it names the brand and the concrete detail (a price, a product, what was found),
  as a plain statement starting with the brand or the thing ("Chipotle is changing its grills after the backlash",
  "Taco Bell's new chalupa costs nearly $7"). Only what the story says, in its own facts: a claim or lawsuit stays one
  ("is accused of", "got sued over"), a word like "toxic" or "poison" only as people's fear ("over 'forever chemical'
  fears"), one franchisee's bankruptcy is not the chain's, selling a building over debt is not bankruptcy. Brand and place
  names keep their capitals (Wendy's, KFC, Jack in the Box, California).
- "ask": one short question (at most 9 words), starting with a capital letter, to the reader that invites them to add what THEY have seen or think
  ("Paid more for less lately? Where?", "Do you still trust the label?", "What's changed at your store?"). Not a yes/no
  quiz about the news, never leading people to attack someone.
- "new": one short sentence, at most 20 words: what happened in the newest story, naming its brand, in plain words.
Everyday words everywhere — no jargon ("surveillance pricing", "shrinkflation", "dynamic pricing", "consumers",
"narrative"). No exclamation marks, no ALL CAPS.
{quote_part}
Shown together, for example:
"Word is fast food charges more for worse food" / The latest: "Taco Bell's new chalupa costs nearly $7" / "Paid more for less lately? Where?"
"Apparently software decides what you pay now" / The latest: "Denny's got sued over its menu-pricing software" / "Noticed prices changing on you?"
"Ever notice we hear what was in the food too late?" / The latest: "The FDA flagged lead in Rio Grande cinnamon" / "Do you still trust the label?"
Answer JSON only: {{"belief": "...", "case": "...", "ask": "...", "new": "..."{quote_json}}}"""

_OPENINGS = """
Other narratives on the board already open their belief with: {used}. Start this one differently, so the board does
not sound the same line after line (another hearsay frame: "Heard that…", "Ever notice…?", "People are saying…",
"Rumor is…", "Funny how…", "They say…").
"""

_KEEP = """
The title is already written and stays the same (the belief has not changed): "{line}" — answer it again as "belief",
exactly, and write the case, ask and new for the stories now.
"""

_CHECK = """A line shown under a narrative on a news site must not say more than its story does.
The story: "{story}"
The line: "{case}"
Does the line state anything as fact that the story does not (a stronger word like "toxic", "poison", "fraud",
"bankrupt", "illegal" when the story only reports a claim or a fear; a franchisee's trouble as the whole chain's; a wrong
brand)? If it is faithful, answer {{"faithful": true}}. If not, answer {{"faithful": false, "line": "<the same line, at most
12 words, saying only what the story says, brand names with their capitals>"}}.
Answer JSON only."""


_LINKS = ("and", "but", "like", "now", "so", "as", "with", "while", "the latest:")


def _cap(x):
    return x[:1].upper() + x[1:] if x else x


def clean_belief(b):
    """A belief line never ends on a linking word or a comma ("…hike what we pay, and" → "…hike what we pay")."""
    b = " ".join((b or "").split()).strip()
    while True:
        b2 = re.sub(r"[\s,;:—–-]+$", "", b)
        low = b2.lower()
        cut = next((w for w in _LINKS if low.endswith(" " + w)), None)
        if cut:
            b2 = b2[: -len(cut)]
        if b2 == b:
            break
        b = b2
    return _cap(b)


def title(belief, case):
    """The belief line and the case behind it, as one title."""
    b, c = clean_belief(belief), re.sub(r"^[\s,;:—–-]+", "", (case or "").strip())
    if not c:
        return b
    if not b:
        return _cap(c)
    if b[-1] in "?.!":
        return f"{b} {_cap(c)}"
    return f"{b}, {c}"


def proper_names(text, names):
    """Brand names written in lower case get their capitals back ("at wendy's" → "at Wendy's")."""
    for n in sorted({x for x in names if x and any(ch.isupper() for ch in x)}, key=len, reverse=True):
        text = re.sub(r"(?<![\w'])" + re.escape(n) + r"(?![\w])", n, text, flags=re.I)
    return text


def opening(line):
    """The hearsay frame a belief line opens with ("Word is", "Apparently"…), for variety across the board."""
    words = re.sub(r"[^\w' ]+", " ", (line or "").lower()).split()
    return " ".join(words[:2]) if words[:1] in (["word"], ["heard"], ["rumor"], ["people"], ["funny"], ["ever"], ["they"]) \
        else (words[0] if words else "")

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
    old = session.get(NarrativeVoice, b.id)
    kept = old.belief_line if old is not None and (old.v or 0) == V and old.belief_line else None
    used = {}
    if not kept:
        for (bl,) in session.query(NarrativeVoice.belief_line).filter(NarrativeVoice.v == V, NarrativeVoice.belief_id != b.id,
                                                                      NarrativeVoice.belief_line.isnot(None)).all():
            o = opening(bl)
            used[o] = used.get(o, 0) + 1
    common = ", ".join(f'"{o.capitalize()}" ({n}×)' for o, n in sorted(used.items(), key=lambda t: -t[1]) if n >= 2)
    prompt = _PROMPT.format(claim=b.claim or b.name, stories=stories, keep=_KEEP.format(line=kept) if kept else "",
                            openings=_OPENINGS.format(used=common) if common else "",
                            quote_part=_QUOTE.format(posts="\n".join(f'{i + 1}. "{p["text"]}"' for i, p in enumerate(posts))) if posts else "",
                            quote_json=', "quote": 0' if posts else "")
    if ask is None:
        from engine.narratives import ask_json as ask
    _calls["n"] += 1
    try:
        res = ask(prompt, max_tokens=260)
    except Exception:
        res = None
    res = res if isinstance(res, dict) else {}
    line = kept or clean_belief(_clean(res.get("belief") or res.get("headline"), 160))   # unchanged belief: its line stays
    names = {l.brand for l in links if l.brand}
    case = _clean(res.get("case"), 160)
    case = _cap(re.sub(r"^(?:the latest:|like|and|now|so)\s+", "", proper_names(case, names), flags=re.I)) if case else case
    why = None
    if not line or not case:
        why = None if not res else "no title or no case in the answer"
    elif not kept and len(line.split()) > 14:
        why = "title too long"
    elif not kept and any(re.search(r"(?<![\w'])" + re.escape(n) + r"(?![\w])", line, re.I) for n in names if len(n) > 2):
        why = "a brand name in the title"
    if why:                                              # the AI answered, but not by the rules: this one waits, others go on
        _state["rejected"] = _state.get("rejected", 0) + 1
        _state["last_rejected"] = f"{why}: {line or case or ''}"[:160]
        return False
    if case and line:
        case = _checked(case, links, names)
        if not case:                                     # the second model found it unfaithful and gave no better line
            _state["rejected"] = _state.get("rejected", 0) + 1
            _state["last_rejected"] = "latest line not faithful to its story"
            return False
    if not line or not case:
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
    row.belief_line, row.case_line, row.ask = line, case, _cap(_clean(res.get("ask"), 140))
    row.headline, row.new = line, _clean(res.get("new"), 220)        # the title is the belief alone; the case its own line
    row.quote_text, row.quote_handle, row.quote_uri = (q["text"], q["handle"], q["uri"]) if q else (None, None, None)
    row.basis, row.v, row.ts = links[0].sid, V, now
    session.merge(row)
    session.commit()
    return row


def _checked(case, links, names, judge=None):
    """The second model reads the case line against the story it most likely comes from; a line that says more is
    replaced by its faithful version. The second model out → the line is kept (the first model was told the same rules)."""
    words = {w for w in re.findall(r"[a-z']{4,}", case.lower())}
    story = max(links[:6], key=lambda l: len(words & set(re.findall(r"[a-z']{4,}", (l.title or "").lower())))).title or ""
    if judge is None:
        try:
            from engine.audit import judge
        except Exception:
            return case
    try:
        r = judge(_CHECK.format(story=story[:300], case=case), max_tokens=60)
    except Exception:
        r = None
    _state["checked"] = _state.get("checked", 0) + 1
    if isinstance(r, dict) and r.get("faithful") is False:
        fixed = _clean(r.get("line"), 160)
        _state["rewritten"] = _state.get("rewritten", 0) + 1
        return _cap(proper_names(fixed, names)) if fixed else None
    return case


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
        have = {r.belief_id: r.v or 0 for r in session.query(NarrativeVoice.belief_id, NarrativeVoice.v).all()}
        # 18 Dec 2026: every live narrative gets its text before the shown ones are refreshed for newer stories —
        # refreshes used up the day's calls and the quieter narratives kept their flat names
        order = sorted(live, key=lambda b: (have.get(b.id, 0) >= V, b.id not in shown,
                                            shown.index(b.id) if b.id in shown else 0, -b.last_ts))
        for b in order:
            if done >= MAX_PER_RUN or _budget(now) <= 0:
                break
            if not _due(session, b, now):
                continue
            if _skip.get(b.id, 0) > now:
                continue
            try:
                got = write(session, b, now, ask)
                if got is False:                            # an answer that broke the rules: retry in a few hours
                    _skip[b.id] = now + SKIP_H * 3600
                    continue
                if got is None:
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
    # rows written before 18 Dec (belief + case in one sentence) show their belief part alone until they are rewritten
    return {r.belief_id: {"headline": r.belief_line if r.belief_line and (r.v or 0) in (6, 7) else r.headline,
                          "new": r.new, "belief_line": r.belief_line, "ask": r.ask,
                          "case": r.case_line if (r.v or 0) >= 8 else None,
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
            "last_problem": _state["last"], "answers_rejected": _state.get("rejected", 0),
            "last_rejected": _state.get("last_rejected"), "latest_lines_checked": _state.get("checked", 0),
            "latest_lines_rewritten_by_second_model": _state.get("rewritten", 0)}
