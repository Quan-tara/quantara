"""
Which articles belong to a listed story? Read by the AI, against the headline the story was listed on (12 Dec 2026).

Why: the news grouping puts articles next to each other by shared words, and a listed story took in whatever its group
held — only an article naming ANOTHER brand was turned away. So the DoorDash data-breach story collected a senator's
outbreak letter, a Seahawks article and another company's breach, counted them as outlets, and its headline moved to
one of them.

Now every article a listed story picks up is read once by the AI next to the listing headline: same event (the incident,
its follow-ups, reactions, the company's answer) → it counts; anything else → it is dropped and never comes back.
Articles not read yet wait in "pending" and count for nothing — unchecked never counts, as with posts.
The headline of a story can only move to an article that passed.

The verdicts live in the story's own record (snapshot "judged": headline hash → 1 / 0), so a restart asks nothing twice.
All listed stories are read in one AI call per run (up to MAX_ITEMS headlines), with its own daily budget.
"""
import hashlib
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

JUDGE_V = 2                  # 12 Dec 2026: 2 = no brand hint (a word-matched "Post" made the AI call a cereal recall
                             # "the same story" as a senator's outbreak letter) — older verdicts are read again once
FT_V = 3                     # the food-trouble check: 2 = delivery apps count, read on the listing headline; 3 = (17 Dec)
                             # look-backs, appliance makers, general-retail rows and trouble abroad do not count
MAX_ITEMS = 60
CALLS_PER_RUN = 4            # only used while there is a backlog (the first hour after deploy)
DAILY_CALLS = 500            # shared: listed stories, the top stories of each reading, the food-trouble check

_PROMPT = """Each news story below has its main headline. Under it are other headlines that a word-matching news grouping
put next to it. For each newer headline: is it about the SAME story — the same incident or claim, its
follow-ups, reactions to it, the company's answer, lawsuits or numbers about it?

Be strict. NOT the same story: the same company but another event (a new product, a partnership, a sports deal, another
lawsuit); the same kind of event at another company; a general article that only shares a word or topic.

{stories}

Answer JSON only: {{"same": ["<story>.<headline>", ...]}}  — e.g. ["1.2", "2.1"]: only the headlines that ARE the same story."""

_state = {"day": None, "calls": 0, "last_error": None, "last_run": None}


def h(title):
    return hashlib.sha1((title or "").strip().lower().encode()).hexdigest()[:12]


def ah(title):
    """A story's main headline as the key of its verdicts — with the prompt version, so a new prompt reads again."""
    return h(f"v{JUDGE_V}|{title or ''}")


def _budget_ok():
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if _state["day"] != day:
        _state.update(day=day, calls=0)
    return _state["calls"] < DAILY_CALLS


def anchor_of(snap, title=None):
    return snap.get("listed_title") or snap.get("short_title") or title


def judged(snap):
    j = snap.get("judged")
    return j if isinstance(j, dict) else {}


def on_topic(snap, title, anchor=None):
    """Did this headline pass? The listing headline itself always does."""
    anchor = anchor or anchor_of(snap)
    if title and anchor and h(title) == h(anchor):
        return True
    return judged(snap).get(h(title)) == 1


def unread(snap, members=()):
    """Articles of the story (and of this reading's group) not read yet, newest first, one per headline."""
    j, anchor = judged(snap), anchor_of(snap)
    out, seen = [], set()
    for a in sorted(list(snap.get("articles") or []) + list(snap.get("pending") or []) + list(members or []),
                    key=lambda a: -(a.get("ts") or 0)):
        k = h(a.get("title"))
        if k in seen or k in j or (anchor and k == h(anchor)):
            continue
        seen.add(k)
        out.append(a)
    return out


def judge(jobs, ask=None):
    """jobs: [(sid, snap, company, members)] — reads the unread headlines of all of them (one call per MAX_ITEMS),
    writes the verdicts into each snap["judged"]. → number of headlines read, or None when the AI could not read."""
    work = []
    for sid, snap, company, members in jobs:
        if snap.get("judged") and snap.get("judged_v") != JUDGE_V:
            snap["judged"] = {}                       # read with an older prompt: read again
        snap["judged_v"] = JUDGE_V
        anchor = anchor_of(snap)
        if not anchor:
            continue
        todo = unread(snap, members)
        if todo:
            work.append((snap, anchor, company, todo))
    if not work:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    read = 0
    for _ in range(CALLS_PER_RUN):
        batch, left = [], MAX_ITEMS
        for snap, anchor, company, todo in work:
            rest = [a for a in todo if h(a.get("title")) not in judged(snap)]
            if rest and left > 0:
                batch.append((snap, anchor, company, rest[:left]))
                left -= len(rest[:left])
        if not batch:
            break
        if not _budget_ok():
            _state["last_error"] = "daily AI budget used"
            return read or None
        lines = []
        for si, (snap, anchor, company, arts) in enumerate(batch, 1):
            lines.append(f'Story {si}: "{anchor[:200]}"')
            lines += [f"  {si}.{ai}  {(a.get('title') or '')[:200]}" for ai, a in enumerate(arts, 1)]
        _state["calls"] += 1
        try:
            res = ask(_PROMPT.format(stories="\n".join(lines)), max_tokens=700)
        except Exception as e:
            res, _state["last_error"] = None, str(e)[:160]
        if not isinstance(res, dict) or not isinstance(res.get("same"), list):
            _state["last_error"] = _state["last_error"] or "AI not available"
            return read or None
        yes = {str(x).strip() for x in res["same"]}
        for si, (snap, anchor, company, arts) in enumerate(batch, 1):
            j = judged(snap)
            for ai, a in enumerate(arts, 1):
                j[h(a.get("title"))] = 1 if f"{si}.{ai}" in yes else 0
            snap["judged"] = j
            read += len(arts)
        _state["last_error"] = None
    _state["last_run"] = time.time()
    return read


def apply(snap):
    """Only the articles that passed stay; unread ones wait in "pending"; outlets, regions and the score's reach are
    counted from what stays. No-op for a story with no listing headline. → number of articles dropped."""
    anchor = anchor_of(snap)
    if not anchor:
        return 0
    j = judged(snap)
    keep, pending, dropped, seen = [], [], 0, set()
    for a in sorted(list(snap.get("articles") or []) + list(snap.get("pending") or []), key=lambda a: -(a.get("ts") or 0)):
        key = (a.get("title"), a.get("source"))
        if key in seen:
            continue
        seen.add(key)
        k = h(a.get("title"))
        if k == h(anchor) or j.get(k) == 1:
            keep.append(a)
        elif j.get(k) == 0:
            dropped += 1
        else:
            pending.append(a)
    from engine.network import independent_outlets
    snap["articles"] = keep
    snap["pending"] = pending[:100]
    snap["outlet_names"] = independent_outlets(keep)
    snap["outlets"] = len(snap["outlet_names"])
    regions = sorted({a["region"] for a in keep if a.get("region")})
    if regions:
        snap["regions"] = regions
    si = snap.get("score_inputs")
    if isinstance(si, dict):
        si["outlets"] = snap["outlets"]
        if si.get("outlets_eff") is not None:
            si["outlets_eff"] = min(si["outlets_eff"], snap["outlets"])
    if snap.get("outlets_eff") is not None:
        snap["outlets_eff"] = min(snap["outlets_eff"], snap["outlets"])
    return dropped


_listing = {}                                 # sid → verdicts of a story not listed yet (asked once, also if it never lists)


def for_listing(s, company, ask=None):
    """A story about to be listed: its group's headlines read against its own headline. → {"outlets", "outlet_names",
    "judged"} from the articles that passed, or None while some are not read yet (the AI busy: it waits a run)."""
    snap = {"listed_title": s.get("title"), "articles": list(s.get("members") or []),
            "judged": dict(_listing.get(s.get("sid"), {}))}
    judge([(s.get("sid"), snap, company, [])], ask)
    _listing[s.get("sid")] = snap.get("judged") or {}
    while len(_listing) > 500:
        _listing.pop(next(iter(_listing)))
    if unread(snap):
        return None
    apply(snap)
    return {"outlets": snap["outlets"], "outlet_names": snap["outlet_names"], "judged": snap.get("judged") or {}}


# ───────────────────────────── every reading: the top stories' articles (12 Dec 2026) ─────────────────────────────
class StoryMember(Base):
    """The AI's verdict: does this headline report the same story as that main headline? (both as hashes)"""
    __tablename__ = "story_members"

    id     = Column(Integer, primary_key=True, autoincrement=True)
    anchor = Column(String(12), nullable=False, index=True)
    title  = Column(String(12), nullable=False)
    same   = Column(Integer, nullable=False)
    ts     = Column(Float, nullable=False)


class FoodCheck(Base):
    """The AI's verdict on a story before it may be listed: trouble for a US food or drink company? which one?"""
    __tablename__ = "food_checks"

    sid     = Column(String(16), primary_key=True)
    ok      = Column(Integer, nullable=False)
    company = Column(String(80), nullable=True)
    why     = Column(String(160), nullable=True)
    ts      = Column(Float, nullable=False)
    v       = Column(Integer, nullable=True)


CHECK_TOP = 12              # the biggest stories of each reading are read
GROUP_CALLS_RUN = 1
KEEP_DAYS = 10


def _tables(session):
    for t in (StoryMember.__table__, FoodCheck.__table__):
        try:
            t.create(bind=session.get_bind(), checkfirst=True)
        except Exception:
            session.rollback()


def check_groups(stories, same=None, session=None, ask=None, now=None):
    """The biggest stories of a reading: their headlines are read by the AI against the story's own headline; articles about
    something else leave the story (and stand on their own) before anything is scored. Verdicts are kept, so a headline is
    read once per story. Not read yet (AI busy) → the article stays for now. → number of articles taken out."""
    from engine import narrative_index as NI
    now = now or time.time()
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    removed = 0
    try:
        _tables(session)
        top = [x for x in sorted(stories, key=lambda x: -(x.get("outlets") or 0)) if len(x.get("_articles") or []) >= 2][:CHECK_TOP]
        if not top:
            return 0
        anchors = {ah(x["title"]) for x in top}
        known = {}
        for a, t, v in (session.query(StoryMember.anchor, StoryMember.title, StoryMember.same)
                        .filter(StoryMember.anchor.in_(list(anchors)), StoryMember.ts >= now - KEEP_DAYS * 86400).all()):
            known[(a, t)] = v
        work = []
        for x in top:
            akey = ah(x["title"]); hh = h(x["title"])
            seen, todo = set(), []
            for art in sorted(x["_articles"], key=lambda a: -(a.get("ts") or 0)):
                th = h(art.get("title"))
                if th == hh or th in seen or (akey, th) in known:
                    continue
                seen.add(th)
                todo.append(art)
            if todo:
                work.append((x, todo))
        if work and _budget_ok():
            if ask is None:
                from engine.narratives import ask_json as ask
            for _ in range(GROUP_CALLS_RUN):
                batch, left = [], MAX_ITEMS
                for x, todo in work:
                    rest = [a for a in todo if (ah(x["title"]), h(a.get("title"))) not in known]
                    if rest and left > 0:
                        batch.append((x, rest[:left]))
                        left -= len(rest[:left])
                if not batch or not _budget_ok():
                    break
                lines = []
                for si, (x, arts) in enumerate(batch, 1):
                    lines.append(f'Story {si}: "{x["title"][:200]}"')
                    lines += [f"  {si}.{ai}  {(a.get('title') or '')[:200]}" for ai, a in enumerate(arts, 1)]
                _state["calls"] += 1
                try:
                    res = ask(_PROMPT.format(stories="\n".join(lines)), max_tokens=700)
                except Exception as e:
                    res, _state["last_error"] = None, str(e)[:160]
                if not isinstance(res, dict) or not isinstance(res.get("same"), list):
                    _state["last_error"] = _state["last_error"] or "AI not available"
                    break
                yes = {str(v).strip() for v in res["same"]}
                for si, (x, arts) in enumerate(batch, 1):
                    akey = ah(x["title"]); hh = h(x["title"])
                    for ai, a in enumerate(arts, 1):
                        v = 1 if f"{si}.{ai}" in yes else 0
                        known[(akey, h(a.get("title")))] = v
                        session.add(StoryMember(anchor=akey, title=h(a.get("title")), same=v, ts=now))
                session.commit()
        loose, gone = [], set()
        for x in top:
            akey = ah(x["title"]); hh = h(x["title"])
            keep = [a for a in x["_articles"] if h(a.get("title")) == hh or known.get((akey, h(a.get("title")))) != 0]
            kid = {id(a) for a in keep}
            out = [a for a in x["_articles"] if id(a) not in kid]
            if out and keep:
                new = NI.build_story(keep, same)
                x.clear()
                x.update(new)
                loose += out
                removed += len(out)
                gone.update((akey, h(a.get("title"))) for a in out)
        if loose:
            stories += NI.group_stories(loose, same)
        if removed:
            # 14 Dec 2026: count each article once a day — the same verdicts are re-applied on every collector run, so
            # adding up the runs made 50 articles look like 1,656
            day = time.strftime("%Y-%m-%d", time.gmtime(now))
            if _state.get("out_day") != day:
                _state.update(out_day=day, out_keys=set())
            _state.setdefault("out_keys", set()).update(gone)
            _state["taken_out_today"] = len(_state["out_keys"])
            print(f"🧹 story articles: {removed} article(s) about something else taken out of the biggest stories")
        return removed
    finally:
        for x in stories:
            x.pop("_articles", None)
        NI.sort_stories(stories)
        if own:
            session.close()


# ───────────────────────────── before a story is listed: is it food & drink trouble at all? ─────────────────────────────
_FT_PROMPT = """News stories, each with its main headline and a few more of its headlines. For each: is it a story of TROUBLE for a
US FOOD OR DRINK company — a recall, contamination, a lawsuit or fine, a boycott or backlash, complaints, a price people are
angry about, closures, workers treated badly, a data breach or outage at the company? And which food or drink company is it
about? Food and drink companies include makers, restaurants, grocers and food-delivery apps (DoorDash, Uber Eats, Instacart,
Grubhub).

NOT food & drink trouble: a car, a phone, an app or social network, a train or subway system, a celebrity or crime story that
only mentions a brand; good news (analysts raise targets, sales grow, a product people like); an odd story with nobody upset;
a government or politics story with no food or drink company in it; a sports or hockey "recall" of a player.
Also NOT, even with a food name in it:
- a company that makes kitchen appliances, blenders, cookware or containers (its recalls are not food trouble);
- a look-back or round-up of past events ("the biggest recalls of 2026", "a year in review") — only NEW trouble counts;
- trouble about a big store's general business that is not its food or drinks (tariffs on all goods, its pharmacy,
  electronics, clothing) — a grocer's food, food prices, food safety, food workers and stores do count;
- trouble that happens outside the US and does not reach US customers (a worker fired in Mexico, a recall only in the UK).

{items}

Answer JSON only: {{"items": [{{"n": 1, "trouble": true, "company": "<short common name>" or null, "why": "<a few words>"}}]}}"""

FT_CALLS_RUN = 3
_ft_run = {"ts": 0.0, "n": 0}


def food_trouble(session, s, ask=None, now=None):
    """{"ok", "company", "why"} for a story about to be listed — asked once per story and kept; None while not read (the
    AI busy: it waits a run)."""
    now = now or time.time()
    _tables(session)
    row = session.get(FoodCheck, str(s.get("sid"))[:16])
    if row is not None and row.v == FT_V:
        return {"ok": bool(row.ok), "company": row.company, "why": row.why}
    if now - _ft_run["ts"] > 600:
        _ft_run.update(ts=now, n=0)
    if _ft_run["n"] >= FT_CALLS_RUN or not _budget_ok():
        return None
    heads = [s.get("title")] + [t for t in (s.get("raw_titles") or []) if t != s.get("title")][:3]
    res = _ft_ask([heads], ask)
    if not res:
        return None
    v = res[0]
    session.merge(FoodCheck(sid=str(s.get("sid"))[:16], ok=1 if v["ok"] else 0, company=v["company"], why=v["why"], ts=now, v=FT_V))
    session.commit()
    return v


INDEX_READ_N = 10            # unread counting stories read per index reading (one AI call)


def index_check(session, stories, ask=None, now=None, model_check=None):
    """13 Dec 2026: the same meaning check as before a listing, now for every story that would COUNT in the index (gold bars,
    a food bank's appeal and a blender recall were counting on words alone). stories: dicts with sid, title, raw_titles,
    strongest first. → {sid: (ok, why, how, company)} with how = "ai" (read and kept; company = the company the AI read
    the story as being about), "model" (not read yet: the news classifier's reading by meaning) or "words" (neither
    available: the word gate's verdict stands, so the index never drops on an outage); company None unless "ai". Not read
    by the AI → it counts only with a food or drink brand from our list in its words."""
    now = now or time.time()
    _tables(session)
    out, todo = {}, []
    for s in stories:
        sid = str(s.get("sid") or "")[:16]
        if not sid:
            continue
        row = session.get(FoodCheck, sid)
        if row is not None and row.v == FT_V:
            out[sid] = (bool(row.ok), row.why or "", "ai", row.company)
        else:
            todo.append((sid, s))
    if todo and _budget_ok():
        part = todo[:INDEX_READ_N]
        heads = [[s.get("title")] + [t for t in (s.get("raw_titles") or []) if t != s.get("title")][:3] for _, s in part]
        res = _ft_ask(heads, ask)
        if res:
            for (sid, _s), v in zip(part, res):
                session.merge(FoodCheck(sid=sid, ok=1 if v["ok"] else 0, company=v["company"], why=v["why"], ts=now, v=FT_V))
                out[sid] = (bool(v["ok"]), v["why"], "ai", v["company"])
            session.commit()
    left = [(sid, s) for sid, s in todo if sid not in out]
    if left:
        # 17 Dec 2026: not read by the AI yet (it was over its daily limit) — the backup reading alone let a hockey player
        # "recalled by New Jersey" count. Without the AI's reading a story also needs a food or drink brand from our list
        # in its words; one without waits for the AI.
        got = (model_check or _model_check)(session, [s.get("title") or "" for _, s in left])
        for (sid, s), ok in zip(left, got or [None] * len(left)):
            how = "words" if ok is None else "model"
            if ok is False:
                out[sid] = (False, "not food & drink trouble (by meaning)", how, None)
            elif not (s.get("company") or "").strip():
                out[sid] = (False, "no food or drink brand named — waits for the AI's reading", how, None)
            else:
                out[sid] = (True, "", how, None)
    return out


def _model_check(session, titles):
    """The news classifier's reading (food & drink AND trouble), or None when it is not trained."""
    try:
        from engine import stream as ST, stream_model as SM
        m = SM.current(session, "news")
        if m is None or m.trouble is None:
            return None
        sc = m.score(ST.encode(titles))
        return [f >= m.threshold and tr >= 0.5 for f, tr in zip(sc["food"], sc["trouble"])]
    except Exception as e:
        print(f"⚠️ index check (meaning): {e}")
        return None


def _ft_ask(head_lists, ask=None):
    """[[main headline, more…], …] → [{"ok", "company", "why"}] in order, or None when the AI gave nothing usable."""
    if ask is None:
        from engine.narratives import ask_json as ask
    items = []
    for n, hs in enumerate(head_lists, 1):
        items.append(f'{n}. "{(hs[0] or "")[:200]}"' + "".join(f'\n   · {(t or "")[:160]}' for t in hs[1:4]))
    _state["calls"] += 1
    _ft_run["n"] += 1
    try:
        res = ask(_FT_PROMPT.format(items="\n".join(items)), max_tokens=60 + 60 * len(head_lists))
    except Exception as e:
        res, _state["last_error"] = None, str(e)[:160]
    got = {}
    for x in (res or {}).get("items") or [] if isinstance(res, dict) else []:
        try:
            got[int(x.get("n"))] = x
        except (TypeError, ValueError, AttributeError):
            continue
    if len(got) < len(head_lists):
        return None
    out = []
    for n in range(1, len(head_lists) + 1):
        x = got[n]
        co = x.get("company")
        co = str(co).strip().replace("’", "'")[:80] if co and str(co).lower() not in ("null", "none") else None
        out.append({"ok": bool(x.get("trouble")) and bool(co), "company": co, "why": str(x.get("why") or "")[:160]})
    return out


def retire_not_food(session, now=None, ask=None):
    """Listed news stories read once by the same check; not trouble for a food or drink company → closed, stakes returned
    (the MTA's subway, a car crash, an analyst upgrade were listed by a brand word). → how many were closed."""
    from db.models import Narrative
    now = now or time.time()
    _tables(session)
    todo = []
    for n in session.query(Narrative).filter(Narrative.status == "LISTED").all():
        snap = json.loads(n.snapshot or "{}")
        row = session.get(FoodCheck, n.sid)
        if snap.get("origin") == "bluesky" or (row is not None and row.v == FT_V):
            continue
        # the listing headline, and only articles the AI read as this very story (never the ones about something else)
        ok_arts = [a.get("title") for a in (snap.get("articles") or []) if on_topic(snap, a.get("title")) and a.get("title")]
        heads = [snap.get("listed_title") or n.title] + [t for t in ok_arts if t != snap.get("listed_title")][:3]
        todo.append((n, heads))
    if not todo or not _budget_ok():
        return 0
    todo = todo[:15]
    res = _ft_ask([hs for _, hs in todo], ask)
    if not res:
        return 0
    closed = 0
    from engine.story_listing import _settle
    for (n, _hs), v in zip(todo, res):
        session.merge(FoodCheck(sid=n.sid, ok=1 if v["ok"] else 0, company=v["company"], why=v["why"], ts=now, v=FT_V))
        snap = json.loads(n.snapshot or "{}")
        if not v["ok"]:
            n.status, n.closed_at = "DELISTED", now
            snap["delisted"] = {"at": now, "why": "not a story of trouble for a food or drink company" +
                                                  (f" ({v['why']})" if v["why"] else "")}
            n.snapshot = json.dumps(snap)
            _settle(session, n.sid, refund=True)
            closed += 1
        elif v["company"] and (snap.get("lead_brand") or "").lower() != v["company"].lower():
            snap["lead_brand"] = snap["company"] = v["company"]
            if isinstance(snap.get("bet"), dict):
                snap["bet"]["company"] = v["company"]
            n.snapshot = json.dumps(snap)
    session.commit()
    if closed:
        print(f"🧹 {closed} listed stor{'y' if closed == 1 else 'ies'} not about food & drink trouble closed, stakes returned")
    return closed


class ListedSame(Base):
    """The AI's reading of which listed stories are one event, for one set of listed stories (12 Dec 2026)."""
    __tablename__ = "listed_same"

    key    = Column(String(16), primary_key=True)     # hash of the sorted listed sids it was asked about
    groups = Column(Text, nullable=True)              # JSON [[sid, sid…]]
    ts     = Column(Float, nullable=False)


_SAME_PROMPT = """Stories listed on a news site:
{lines}

Which of them report the SAME event — the same recall, lawsuit, outage, closure, breach or incident — even in different
words, from different outlets, or naming different brands involved in it? NOT the same: two different events at one
company, or the same kind of trouble at two companies.
Answer JSON only: {{"same": [[numbers of one event], …]}} — only groups of 2 or more; {{"same": []}} if none."""


def merge_duplicates(session, now=None, ask=None):
    """The same event listed more than once (12 Dec 2026: one biscuit recall was four bets with 1–4 outlets each, so none
    could tip). One AI call whenever the set of listed stories changes; each group is folded into the story listed
    first: it takes over the others' articles and, from then on, their news groups; their stakes are returned.
    → how many stories were folded in."""
    from db.models import Narrative
    from engine.story_listing import _settle
    now = now or time.time()
    ListedSame.__table__.create(bind=session.get_bind(), checkfirst=True)
    session.flush()                                    # stories listed in this same run count too
    rows = [n for n in session.query(Narrative).filter(Narrative.status == "LISTED").order_by(Narrative.listed_at).all()
            if not (json.loads(n.snapshot or "{}").get("bet") or {}).get("viral")][:40]
    if len(rows) < 2:
        return 0
    key = hashlib.sha1(",".join(sorted(n.sid for n in rows)).encode()).hexdigest()[:16]
    if session.get(ListedSame, key) is not None:
        return 0
    if ask is None:
        from engine.narratives import ask_json as ask
    snaps = {n.sid: json.loads(n.snapshot or "{}") for n in rows}
    lines = "\n".join(f"{i}. {(anchor_of(snaps[n.sid]) or n.title or '')[:200]}" for i, n in enumerate(rows, 1))
    try:
        res = ask(_SAME_PROMPT.format(lines=lines), max_tokens=60 + 8 * len(rows))
    except Exception:
        res = None
    if not isinstance(res, dict) or not isinstance(res.get("same"), list):
        return 0                                       # AI busy: asked again next run
    groups = []
    for g in res["same"]:
        try:
            idx = sorted({int(x) for x in g if 1 <= int(x) <= len(rows)})
        except (TypeError, ValueError):
            continue
        if len(idx) >= 2:
            groups.append([rows[i - 1] for i in idx])
    folded = 0
    for g in groups:
        keep, rest = g[0], g[1:]                       # rows are in listing order: the first listed survives
        ks = snaps[keep.sid]
        ks["also"] = sorted(set(ks.get("also") or []))
        jd = ks.setdefault("judged", {})
        have = {(a.get("title"), a.get("source")) for a in ks.get("articles") or []}
        for o in rest:
            os_ = snaps[o.sid]
            ks["also"] = sorted(set(ks["also"]) | {o.sid} | set(os_.get("also") or []))
            oanchor = anchor_of(os_) or o.title
            for a in os_.get("articles") or []:
                if a.get("title") == oanchor or on_topic(os_, a.get("title")):
                    jd[h(a.get("title"))] = 1          # the same event: what the other story kept counts here
                    if (a.get("title"), a.get("source")) not in have:
                        ks.setdefault("articles", []).append(a)
                        have.add((a.get("title"), a.get("source")))
            for a in os_.get("pending") or []:
                ks.setdefault("pending", []).append(a)
            os_["merged_into"] = keep.sid
            os_["delisted"] = {"at": now, "why": f"the same event as “{(anchor_of(ks) or keep.title)[:90]}” — "
                                                 "folded into that story, stakes returned"}
            o.snapshot = json.dumps(os_)
            o.status, o.closed_at = "MERGED", now
            o.final_score = o.last_score
            _settle(session, o.sid, refund=True)
            folded += 1
            print(f"🔗 Same event listed twice: {o.sid} folded into {keep.sid}  {(o.title or '')[:60]}")
        apply(ks)
        keep.snapshot = json.dumps(ks)
    session.add(ListedSame(key=key, groups=json.dumps([[n.sid for n in g] for g in groups]), ts=now))
    session.commit()
    return folded


def retire_inflated(session, now=None):
    """Bets listed before the articles were read (12 Dec 2026): their start — and so their target — counted articles about
    other events. Once every article of the story is read, count again what was really there at listing; if the start was
    clearly inflated (3+ outlets and more than a quarter too many), the bet is closed and every stake returned: the target
    cannot be fair. → how many were closed."""
    from db.models import Narrative
    from engine.network import independent_outlets
    from engine.story_listing import _settle
    now = now or time.time()
    closed = 0
    for n in session.query(Narrative).filter(Narrative.status == "LISTED").all():
        snap = json.loads(n.snapshot or "{}")
        b = snap.get("bet") or {}
        if b.get("kind") != "tip" or b.get("tipped") or b.get("escalated_from") or not snap.get("judged") or \
                snap.get("pending") or snap.get("judged_v") != JUDGE_V or \
                snap.get("origin") in ("social", "bluesky", "escalated"):
            continue
        start = int(b.get("start") or 0)
        at_listing = [a for a in (snap.get("articles") or []) if (a.get("ts") or 0) <= (n.listed_at or now)]
        real = len(independent_outlets(at_listing))
        if start - real >= 3 and real < 0.75 * start:
            n.status, n.closed_at = "DELISTED", now
            snap["delisted"] = {"at": now, "why": f"its start ({start} outlets) counted articles about other events — only "
                                                  f"{real} were about this story, so the target was not fair; stakes returned"}
            n.snapshot = json.dumps(snap)
            _settle(session, n.sid, refund=True)
            closed += 1
    if closed:
        session.commit()
        print(f"🧹 {closed} bet(s) set on inflated counts closed, stakes returned")
    return closed


def status():
    return {"calls_today": _state["calls"], "budget": DAILY_CALLS, "last_error": _state["last_error"],
            "last_run": _state["last_run"]}


def listed_report(session):
    """For the checks page: each listed story — its headline vs the one it was listed on, articles kept / dropped /
    waiting, outlets vs target, and the Bluesky posts about it (24 h) that make "talked about beyond the news"."""
    import json
    from db.models import Narrative, SocialSignal
    from engine import relevance, stream
    rows = []
    for n in session.query(Narrative).filter(Narrative.status == "LISTED").order_by(Narrative.listed_at.desc()).all():
        snap = json.loads(n.snapshot or "{}")
        b = snap.get("bet") or {}
        j = judged(snap)
        last = (session.query(SocialSignal).filter(SocialSignal.sid == n.sid, SocialSignal.source == "bluesky")
                .order_by(SocialSignal.ts.desc()).first())
        rows.append({"sid": n.sid, "headline": (n.title or "")[:110], "listed_on": (anchor_of(snap) or "")[:110],
                     "same_headline": h(n.title) == h(anchor_of(snap) or ""),
                     "articles_kept": len(snap.get("articles") or []), "articles_waiting": len(snap.get("pending") or []),
                     "headlines_read": len(j), "headlines_dropped": sum(1 for v in j.values() if v == 0),
                     "outlets": snap.get("outlets"), "target": b.get("target"), "talk": b.get("talk"),
                     "bluesky_posts_24h": (last.posts if last and last.status == "OK" else (last.status if last else None))})
    try:
        _tables(session)
        fc = session.query(FoodCheck).order_by(FoodCheck.ts.desc()).limit(200).all()
        food = {"read": len(fc), "turned_down": sum(1 for r in fc if not r.ok),
                "latest_turned_down": [{"sid": r.sid, "why": r.why} for r in fc if not r.ok][:8]}
    except Exception as e:
        session.rollback()
        food = {"error": str(e)[:120]}
    return {"stories": rows, "article_check": status(), "food_check": food,
            "articles_taken_out_of_top_stories_today": _state.get("taken_out_today", 0), "post_check": relevance.status(),
            "stream_posts_kept_for_stories_since_restart": stream._run.get("for_stories")}
