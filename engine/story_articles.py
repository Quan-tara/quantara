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
import time

MAX_ITEMS = 60
CALLS_PER_RUN = 4            # only used while there is a backlog (the first hour after deploy)
DAILY_CALLS = 300

_PROMPT = """Each news story below was listed under its first headline. Under it are newer headlines that a word-matching
news grouping put next to it. For each newer headline: is it about the SAME story — the same incident or claim, its
follow-ups, reactions to it, the company's answer, lawsuits or numbers about it?

Be strict. NOT the same story: the same company but another event (a new product, a partnership, a sports deal, another
lawsuit); the same kind of event at another company; a general article that only shares a word or topic.

{stories}

Answer JSON only: {{"same": ["<story>.<headline>", ...]}}  — e.g. ["1.2", "2.1"]: only the headlines that ARE the same story."""

_state = {"day": None, "calls": 0, "last_error": None, "last_run": None}


def h(title):
    return hashlib.sha1((title or "").strip().lower().encode()).hexdigest()[:12]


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
            lines.append(f'Story {si}: "{anchor[:200]}"' + (f" (company: {company})" if company else ""))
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
    return {"stories": rows, "article_check": status(), "post_check": relevance.status(),
            "stream_posts_kept_for_stories_since_restart": stream._run.get("for_stories")}
