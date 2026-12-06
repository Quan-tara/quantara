"""
Bets on narratives (framework step 2, 6 Dec 2026) — the game moves from single stories to the beliefs they carry.

Three bets, each a YES/NO market over 7 days, traded with the same credits, positions and trade history as the story
bets (engine/story_market: the bet id is the market's sid, side GROW = YES, FADE = NO, 100 per winning unit):

  next      "Will <narrative> hit <brand> within 7 days?"  — one per brand the narrative is exposed to
  newbrand  "Will <narrative> reach a brand it hasn't hit yet within 7 days?"
  spread    "Will <narrative> have more new stories in the next 7 days than in the last 7?"
  cross     "Will <narrative> reach a new community within 7 days?"  (engine/communities; step 3)

Settled from news only (stories matched to the narrative by meaning, engine/beliefs), never from social posts, so
players cannot make a bet win by posting. Before a YES is paid, the second AI model (engine/audit) confirms that the
deciding story carries the narrative and names the brand; when the two disagree the bet stays open, and at the close
an unconfirmed YES becomes NO. Every settled bet keeps the evidence that decided it.

Prices start from a simple model of the narrative's recent pace, blended with how often bets of the same kind won
before (DEFAULT_YES until MIN_HISTORY bets are settled), and are marked as early estimates until then.
"""
import hashlib
import json
import math
import re
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

DAYS = 7
KIND_DAYS = {"newbrand": 3}      # 6 Dec 2026: "another brand hit by the same complaint" settles in 3 days, not a week
MAX_OPEN = 36                 # all narrative bets open at once
NEXT_PER_NARRATIVE = 3
MIN_STORIES = 4               # a narrative needs this many stories in 14 days to get bets
MIN_HISTORY = 20
GRACE = 2 * 86400            # the second model down at the close: wait this long, then the first model's matching stands
DEFAULT_YES = {"next": 0.15, "newbrand": 0.35, "spread": 0.40, "cross": 0.25}
CROSS_MIN_AUTHORS = 10        # mapped people carrying it in 14 days before a cross-over bet opens

QUESTION = {"next": "Will “{name}” hit {brand} within {days}?",
            "newbrand": "Will the same complaint — “{name}” — hit another brand within {days}?",
            "spread": "Will “{name}” have more than {base} new stories in the next {days}?",
            "cross": "Will “{name}” reach a new community within {days}?"}


def _days(n):
    n = max(1, round(n))
    return f"{n} day{'s' if n != 1 else ''}"


def question(kind, name, brand=None, base=None, span_s=None):
    """The question, worded from the narrative's CURRENT name and the bet's own length (a narrative renamed after the bet
    opened, or a bet opened before the length changed, still reads right)."""
    return QUESTION[kind].format(name=name, brand=brand or "", base=base if base is not None else 0,
                                 days=_days((span_s or KIND_DAYS.get(kind, DAYS) * 86400) / 86400))


class NarrativeBet(Base):
    __tablename__ = "narrative_bets"

    id          = Column(String(16), primary_key=True)        # also the market sid (story_market tables)
    belief_id   = Column(Integer, nullable=False, index=True)
    kind        = Column(String(10), nullable=False)          # next | newbrand | spread | cross
    brand       = Column(String(80), nullable=True)           # next: the brand
    question    = Column(String(240), nullable=False)
    opened_at   = Column(Float, nullable=False)
    closes_at   = Column(Float, nullable=False, index=True)
    status      = Column(String(10), nullable=False, default="OPEN")   # OPEN | SETTLED | VOID
    outcome     = Column(String(3), nullable=True)            # YES | NO
    chance      = Column(Float, nullable=False)               # model chance of YES (0–1) at opening, kept current
    base        = Column(Integer, nullable=True)              # spread: stories in the 7 days before opening
    known       = Column(Text, nullable=True)                 # newbrand: JSON list of brands already hit
    evidence    = Column(Text, nullable=True)                 # JSON: what decided it (story, count, judge)
    rejected    = Column(Text, nullable=True)                 # JSON: candidate evidence the second model turned down
    settled_at  = Column(Float, nullable=True)


def _id(belief_id, kind, brand, now):
    return "nb" + hashlib.sha1(f"{belief_id}|{kind}|{brand or ''}|{int(now)}".encode()).hexdigest()[:14]


def _norm(b):
    return (b or "").lower().replace("’", "'").strip()


_SOCIAL = ("social", "bluesky", "escalated")


def _social_sids(session, sids):
    """Stories that were born on social media (Narrative snapshot origin) — they never decide a bet."""
    from db.models import Narrative
    out = set()
    if not sids:
        return out
    for sid, snap in session.query(Narrative.sid, Narrative.snapshot).filter(Narrative.sid.in_(list(sids))).all():
        try:
            if (json.loads(snap or "{}") or {}).get("origin") in _SOCIAL:
                out.add(sid)
        except Exception:
            pass
    return out


def _links(session, belief_id, since, until):
    """News stories carrying the narrative first seen in [since, until), oldest first. A headline seen before `since`
    (a reprint or re-listing of an older story) is not new."""
    from engine.beliefs import BeliefLink, _ids_into, _resolve, _dedupe
    b = _resolve(session, belief_id)
    if not b:
        return [], None
    rows = (session.query(BeliefLink.sid, BeliefLink.ts, BeliefLink.brand, BeliefLink.title, BeliefLink.variant, BeliefLink.weight)
            .filter(BeliefLink.belief_id.in_(_ids_into(session, b.id)), BeliefLink.ts < until).all())
    rows = [l for l in _dedupe(rows) if l.ts >= since]
    social = _social_sids(session, {l.sid for l in rows})
    return sorted((l for l in rows if l.sid not in social), key=lambda l: l.ts), b


def _brand_of(l):
    if l.brand:
        return l.brand
    try:
        from engine.everyday import brand_in
        return brand_in([l.title or ""])
    except Exception:
        return None


def _names(l, brand):
    """Does this story name the brand (its brand field or its headline)?"""
    k = _norm(brand)
    return bool(k) and (_norm(_brand_of(l)) == k or
                        re.search(r"(?<![\w])" + re.escape(k) + r"(?![\w])", _norm(l.title)) is not None)


# ───────────────────────────── prices ─────────────────────────────
def _poisson_above(k, lam):
    """P(X > k) for X ~ Poisson(lam)."""
    lam = max(lam, 1e-6)
    term, cdf = math.exp(-lam), 0.0
    for i in range(int(k) + 1):
        cdf += term
        term *= lam / (i + 1)
    return max(0.0, 1.0 - cdf)


def _history(session, kind):
    rows = session.query(NarrativeBet.outcome).filter(NarrativeBet.kind == kind, NarrativeBet.status == "SETTLED").all()
    if len(rows) < MIN_HISTORY:
        return None
    return sum(1 for (o,) in rows if o == "YES") / len(rows)


def model_chance(session, kind, summary, n_exposed=1, share=None, days=None, done=0, base=None):
    """Chance of YES over the `days` left (default: a whole bet), from the narrative's recent pace and its growth (reliable
    only for narratives old enough, engine/beliefs.epidemic), blended 50/50 with the history of the same kind of bet.
    spread: `done` stories already counted towards beating `base`."""
    days = KIND_DAYS.get(kind, DAYS) if days is None else max(0.0, days)
    per = summary.get("per_day_14d") or [0] * 14
    last7 = sum(per[-7:])
    growth = (summary.get("epidemic") or {}).get("growth_per_day") or 0.0
    g = max(-0.5, min(0.5, growth))
    trend = max(0.3, min(3.0, (1 + g) ** (3.5 + days / 2)))     # from the middle of last week to the middle of what is left
    if kind == "spread":
        need = (last7 if base is None else base) - done
        m = 1.0 if need < 0 else _poisson_above(need, max(0.05, last7 / 7 * days * trend))
    elif kind == "cross":
        m = 1 - math.exp(-max(0.1, (summary.get("crossings_14d") or 0) / 14) * days * min(trend, 2.0))
    else:
        # brands hit for the first time in the last 14 days → expected new brands in the days left
        m = 1 - math.exp(-max(0.1 / 7, (summary.get("new_brands_14d") or 0) / 14) * days * min(trend, 2.0))
        if kind == "next":                       # the new brand has to be this one: its share of the exposure by meaning
            m = m * (share if share is not None else 1 / max(1, n_exposed)) * 0.8
    h = _history(session, kind)
    p = 0.5 * m + 0.5 * (h if h is not None else DEFAULT_YES[kind]) * (days / DAYS if kind != "spread" else 1)
    # (the default for a kind is per week: a 3-day bet starts from 3/7 of it until its own history exists)
    return max(0.03, min(0.9, p)), h is None


def reprice(session, now=None):
    """Keeps each open bet's model chance current: the days left, what has happened since it opened, and the narrative's
    pace now. Positions are untouched; only the model's reference price moves."""
    from engine.beliefs import exposed_by_meaning
    now = now or time.time()
    n = 0
    for nb in session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN").all():
        from engine.beliefs import Belief as _B
        own = session.get(_B, nb.belief_id)
        if own is not None and own.merged_into:       # 6 Dec 2026: the narrative joined another one, which has its own bets
            _settle(session, nb, None, {"why": "this narrative was joined with a closely matching one, which has its own bets "
                                               "— stakes returned"}, now, refund=True)
            done += 1
            continue
        links, b = _links(session, nb.belief_id, nb.opened_at, min(now, nb.closes_at))
        if b is None or b.retired:
            continue
        x = _summary_plus(session, b, now)
        left = (nb.closes_at - now) / 86400
        share = None
        if nb.kind == "next":
            exp = list(dict.fromkeys([nb.brand] + list(x.get("exposed") or [])))
            sc = {_norm(k): v for k, v in exposed_by_meaning(session, b, x["brands"], now)}
            tot = sum(sc.get(_norm(e), 0.0) for e in exp)
            share = sc.get(_norm(nb.brand), 0.0) / tot if tot > 0 else 1 / max(1, len(exp))
        if nb.kind == "cross":
            cx = _cross_state(session, b.id, now)
            x["crossings_14d"] = (cx or {}).get("crossings_14d") or 0
        ch, _ = model_chance(session, nb.kind, x, n_exposed=len(x.get("exposed") or []) or 1, share=share, days=left,
                             done=len(links), base=nb.base)
        if abs(ch - nb.chance) >= 0.005:
            nb.chance = round(ch, 4)
            n += 1
    if n:
        session.commit()
    return n


# ───────────────────────────── opening, checking, closing ─────────────────────────────
def _summary_plus(session, b, now):
    from engine.beliefs import _summary
    x = _summary(session, b, now)
    links, _ = _links(session, b.id, 0, now + 1)
    first = {}
    for l in links:
        k = _norm(_brand_of(l))
        if k and k not in first:
            first[k] = l.ts
    x["new_brands_14d"] = sum(1 for t in first.values() if t >= now - 14 * 86400)
    x["all_brands"] = sorted(first)
    return x


def open_bets(session, now=None):
    """Opens bets for the narratives on the board that have none of that kind open. Returns how many were opened."""
    from engine.beliefs import board_live, Belief
    now = now or time.time()
    open_n = session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN").count()
    made = 0
    for n in board_live(session, now)["narratives"]:
        if n["stories"] < MIN_STORIES or open_n + made >= MAX_OPEN:
            continue
        have = {(k, _norm(br)) for k, br in session.query(NarrativeBet.kind, NarrativeBet.brand)
                .filter(NarrativeBet.belief_id == n["id"], NarrativeBet.status == "OPEN").all()}
        b = session.get(Belief, n["id"])
        x = _summary_plus(session, b, now)
        last7 = sum((x.get("per_day_14d") or [0] * 14)[-7:])
        exposed = [e for e in (n.get("exposed") or []) if _norm(e) not in x["all_brands"]][:NEXT_PER_NARRATIVE]
        plan = [("spread", None), ("newbrand", None)] + [("next", e) for e in exposed]
        shares = {}
        if exposed:
            try:                                  # how exposed each brand is: similar beliefs reached it before (engine/beliefs)
                from engine.beliefs import exposed_by_meaning
                sc = {_norm(k): v for k, v in exposed_by_meaning(session, b, x["brands"], now)}
                tot = sum(sc.get(_norm(e), 0.0) for e in exposed)
                if tot > 0:
                    shares = {_norm(e): sc.get(_norm(e), 0.0) / tot for e in exposed}
            except Exception as e:
                print(f"⚠️ narrative bets exposure: {e}")
        cx = _cross_state(session, b.id, now)
        if cx and cx["authors"] >= CROSS_MIN_AUTHORS:
            plan.append(("cross", None))
            x["crossings_14d"] = cx["crossings_14d"]
        for kind, brand in plan:
            if (kind, _norm(brand)) in have or open_n + made >= MAX_OPEN:
                continue
            ch, _early = model_chance(session, kind, x, n_exposed=len(exposed) or 1, share=shares.get(_norm(brand)) if brand else None)
            q = question(kind, b.name, brand, last7)
            session.add(NarrativeBet(id=_id(b.id, kind, brand, now), belief_id=b.id, kind=kind, brand=brand, question=q[:240],
                                     opened_at=now, closes_at=now + KIND_DAYS.get(kind, DAYS) * 86400, status="OPEN", chance=round(ch, 4),
                                     base=last7 if kind == "spread" else None,
                                     known=json.dumps(x["all_brands"] if kind == "newbrand" else cx["known"]) if kind in ("newbrand", "cross") else None))
            made += 1
    if made:
        session.commit()
        print(f"🎯 narrative bets: {made} opened")
    return made


def _confirm(b, l, brand, judge):
    """The second model: does this headline carry the narrative and name the brand? True / False / None (unavailable)."""
    if judge is None:
        return True                                   # no second model configured: the first model's match stands
    if brand:
        res = judge(f'Narrative (a belief people retell): "{b.claim}"\nHeadline: "{l.title}"\n'
                    f'1. Does the headline carry this belief? 2. Is the headline about {brand}?\n'
                    'Answer JSON only: {"carries": true|false, "about_brand": true|false}', max_tokens=40)
    else:
        res = judge(f'Narrative (a belief people retell): "{b.claim}"\nHeadline: "{l.title}"\n'
                    'Does the headline carry this belief?\nAnswer JSON only: {"carries": true|false}', max_tokens=30)
        if isinstance(res, dict):
            res.setdefault("about_brand", True)
    if not isinstance(res, dict):
        return None
    return bool(res.get("carries")) and bool(res.get("about_brand"))


def _settle(session, nb, outcome, evidence, now, refund=False):
    from engine.story_market import pay_all_or_nothing
    pay_all_or_nothing(session, nb.id, outcome == "YES", refund=refund)
    nb.status = "VOID" if refund else "SETTLED"
    nb.outcome = None if refund else outcome
    nb.evidence, nb.settled_at = json.dumps(evidence), now


def check(session, now=None, judge="default"):
    """Settles what can be settled: an early YES once confirmed, every bet at its close. Returns how many settled."""
    now = now or time.time()
    if judge == "default":
        from engine.audit import judge as _j, configured
        judge = _j if configured() else None
    done = 0
    from engine.beliefs import exposure_proven
    proven = exposure_proven(session, now)
    for nb in session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN").all():
        if nb.kind == "next" and not proven:          # "recorded before trusted": the brand guess has not proven itself
            _settle(session, nb, None, {"why": "bets on a named brand are paused until our guess of which brands come next has "
                                               "proven itself against what really happened — stakes returned"}, now, refund=True)
            done += 1
            continue
        from engine.beliefs import Belief as _B
        own = session.get(_B, nb.belief_id)
        if own is not None and own.merged_into:       # 6 Dec 2026: the narrative joined another one, which has its own bets
            _settle(session, nb, None, {"why": "this narrative was joined with a closely matching one, which has its own bets "
                                               "— stakes returned"}, now, refund=True)
            done += 1
            continue
        links, b = _links(session, nb.belief_id, nb.opened_at, min(now, nb.closes_at))
        if b is None or b.retired:
            _settle(session, nb, None, {"why": "narrative removed" if b is None else
                                        "the narrative was regrouped (its stories now belong to other narratives) — stakes returned"},
                    now, refund=True)
            done += 1
            continue
        if nb.kind in ("next", "newbrand"):
            known = set(json.loads(nb.known or "[]"))
            rejected = json.loads(nb.rejected or "[]")
            seen = {r.get("sid") for r in rejected}
            hit, waiting = None, False
            for l in links:
                if l.sid in seen:
                    continue
                brand = nb.brand if nb.kind == "next" else _brand_of(l)
                if nb.kind == "next" and not _names(l, nb.brand):
                    continue
                if nb.kind == "newbrand" and (not brand or _norm(brand) in known):
                    continue
                ok = _confirm(b, l, brand, judge)
                if ok is None:
                    waiting = True                     # second model unavailable: try again next run
                    break
                if ok:
                    hit = (l, brand)
                    break
                rejected.append({"sid": l.sid, "title": l.title, "brand": brand})
            nb.rejected = json.dumps(rejected[-20:]) if rejected else None
            if hit:
                l, brand = hit
                _settle(session, nb, "YES", {"sid": l.sid, "title": l.title, "brand": brand, "ts": l.ts,
                                             "confirmed_by": "second model" if judge else "matching only"}, now)
                done += 1
            elif now >= nb.closes_at and (not waiting or now >= nb.closes_at + GRACE):
                _settle(session, nb, "NO", {"why": "no story carrying it named " + (nb.brand or "a new brand") + " before the close",
                                            "turned_down": len(rejected)}, now)
                done += 1
        elif nb.kind == "cross":
            res = _check_cross(session, nb, b, now, judge)
            if res == "wait":
                continue
            if res:
                _settle(session, nb, "YES", res, now)
                done += 1
            elif now >= nb.closes_at:
                _settle(session, nb, "NO", {"why": "no new community reached before the close",
                                            "turned_down": len(json.loads(nb.rejected or "[]"))}, now)
                done += 1
        elif now >= nb.closes_at:                       # spread: count the new stories the second model agrees carry it
            kept, out, waiting = [], [], False
            for l in links:
                ok = _confirm(b, l, None, judge)
                if ok is None:
                    waiting = True
                    break
                (kept if ok else out).append(l)
            if waiting and now < nb.closes_at + GRACE:
                continue
            if waiting:                                 # grace over: the first model's matching stands
                kept, out = links, []
            _settle(session, nb, "YES" if len(kept) > (nb.base or 0) else "NO",
                    {"stories": len(kept), "before": nb.base, "titles": [l.title for l in kept[:8]],
                     "turned_down": [l.title for l in out[:8]]}, now)
            done += 1
    if done:
        session.commit()
        print(f"🎯 narrative bets: {done} settled")
    return done


def void(session, bet_id, why, now=None):
    """A moderator cancels a bet: every position gets its cost back."""
    nb = session.get(NarrativeBet, bet_id)
    if not nb or nb.status != "OPEN":
        raise LookupError("no open bet with that id")
    _settle(session, nb, None, {"why": "voided by a moderator: " + (why or "no reason given")[:200]}, now or time.time(), refund=True)
    session.commit()
    return {"id": nb.id, "status": nb.status}


def _cross_state(session, belief_id, now):
    """Mapped people carrying the narrative in 14 days, the communities it has reached in 30, and how many in 14."""
    try:
        from engine import communities as C
        from engine.narrative_posts import posts as gated
        from engine.beliefs import _ids_into
    except Exception:
        return None
    if not session.query(C.CommunityRun.id).first():
        return None
    ids = _ids_into(session, belief_id)
    ps = gated(session, ids, now - 30 * 86400, now + 1)
    acc = C.placements(session, {p.did for p in ps})
    r = C.reached(ps, acc)
    recent = {p.did for p in ps if p.ts >= now - 14 * 86400 and p.did in acc and acc[p.did].community is not None}
    return {"known": sorted(r), "authors": len(recent), "crossings_14d": sum(1 for t in r.values() if t >= now - 14 * 86400)}


def _check_cross(session, nb, b, now, judge):
    """A community not reached at opening gets MIN_AUTHORS of its members (placed before the opening) carrying the
    narrative; the second model must agree each of their posts carries it. → evidence dict, None, or "wait"."""
    from engine import communities as C
    from engine.narrative_posts import posts as gated
    from engine.beliefs import _ids_into
    known = set(json.loads(nb.known or "[]"))
    rejected = json.loads(nb.rejected or "[]")
    bad = {r.get("uri") for r in rejected}
    ps = [p for p in gated(session, _ids_into(session, b.id), nb.opened_at, min(now, nb.closes_at)) if p.uri not in bad]
    acc = C.placements(session, {p.did for p in ps})
    by = {}
    for p in ps:
        a = acc.get(p.did)
        if not a or a.community is None or a.community in known or (a.placed_ts or 0) >= nb.opened_at:
            continue
        by.setdefault(a.community, {}).setdefault(p.did, p)
    for c, people in sorted(by.items(), key=lambda x: -len(x[1])):
        if len(people) < C.MIN_AUTHORS:
            continue
        first = sorted(people.values(), key=lambda p: p.ts)[:C.MIN_AUTHORS + 2]
        ok_posts = []
        for p in first:
            if judge is None:
                ok_posts.append(p)
                continue
            v = judge(f'Belief people retell: "{b.claim}"\nPost: "{(p.text or "")[:280]}"\n'
                      'Does the post express, share or react to this belief?\nAnswer JSON only: {"carries": true|false}', max_tokens=20)
            if not isinstance(v, dict):
                if now < nb.closes_at + GRACE:
                    return "wait"
                v = {"carries": True}                  # grace over: the first model's gate stands
            if v.get("carries"):
                ok_posts.append(p)
            else:
                rejected.append({"uri": p.uri, "community": c})
            if len(ok_posts) >= C.MIN_AUTHORS:
                break
        nb.rejected = json.dumps(rejected[-40:]) if rejected else None
        if len(ok_posts) >= C.MIN_AUTHORS:
            cm = session.get(C.Community, c)
            return {"community": C.name(cm), "community_id": c, "people": len(people), "ts": ok_posts[-1].ts,
                    "posts": [(p.text or "")[:200] for p in ok_posts if (acc[p.did].followers or 0) >= C.BIG][:3],
                    "confirmed_by": "second model" if judge else "matching only"}
    return None


def why_none(session, stories):
    """In plain words, why a narrative has no open bet."""
    if stories < MIN_STORIES:
        return f"Bets open once a narrative has {MIN_STORIES} stories in 14 days — this one has {stories}."
    if session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN").count() >= MAX_OPEN:
        return f"All {MAX_OPEN} bet places are taken right now; new bets open as others close."
    return "Its bets open at the next reading (within 15 minutes)."


def run(session, now=None):
    now = now or time.time()
    s = check(session, now)
    o = open_bets(session, now)
    try:
        rp = reprice(session, now)
    except Exception as e:
        session.rollback()
        rp = f"error: {e}"[:120]
        print(f"⚠️ narrative bets reprice: {e}")
    return {"settled": s, "opened": o, "repriced": rp}


# ───────────────────────────── for the market and the pages ─────────────────────────────
class _Subject:
    """What engine/story_market needs to trade a narrative bet like a listed story."""
    nbet = True

    def __init__(self, nb):
        self.sid, self.title, self.chance = nb.id, nb.question, nb.chance
        self.status = "LISTED" if nb.status == "OPEN" else "CLOSED"
        self.closes_at, self.listed_at = nb.closes_at, nb.opened_at
        self.last_score = self.final_score = None


def subject(session, sid):
    nb = session.get(NarrativeBet, sid) if sid and sid.startswith("nb") else None
    return _Subject(nb) if nb else None


def view(session, nb, user_id=None, now=None):
    from engine.story_market import market, grow_price, TRADING_STOP_H
    from db.models import StoryPosition
    now = now or time.time()
    m = market(session, nb.id)
    price = grow_price(100 * nb.chance, m.crowd_offset)
    span = nb.closes_at - nb.opened_at               # the bet's own length: bets opened before a change keep theirs
    days = _days(span / 86400)
    short = {"next": f"Hits {nb.brand} next?", "newbrand": f"Another brand hit within {days}?",
             "spread": f"More than {nb.base} new stories in {days}?", "cross": "Reaches a new community?"}[nb.kind]
    try:
        from engine.beliefs import _resolve
        cur = _resolve(session, nb.belief_id)
        q = question(nb.kind, cur.name, nb.brand, nb.base, span) if cur else nb.question
    except Exception:
        q = nb.question
    out = {"id": nb.id, "belief_id": nb.belief_id, "kind": nb.kind, "brand": nb.brand, "question": q, "short": short,
           "opened_at": nb.opened_at, "closes_at": nb.closes_at, "status": nb.status, "outcome": nb.outcome,
           "price": round(price, 1), "model": round(100 * nb.chance, 1), "early_estimate": _history(session, nb.kind) is None,
           "trading_open": nb.status == "OPEN" and now < nb.closes_at - TRADING_STOP_H * 3600,
           "evidence": json.loads(nb.evidence or "null"), "turned_down": len(json.loads(nb.rejected or "[]"))}
    if user_id:
        out["mine"] = [{"side": "YES" if p.side == "GROW" else "NO", "units": p.units, "cost": round(p.cost, 2)}
                       for p in session.query(StoryPosition).filter(StoryPosition.user_id == user_id, StoryPosition.sid == nb.id,
                                                                    StoryPosition.status == "OPEN").all()]
    return out


def for_belief(session, belief_id, user_id=None, days=21, now=None):
    from engine.beliefs import _resolve, _ids_into
    now = now or time.time()
    b = _resolve(session, belief_id)
    if not b:
        return []
    rows = (session.query(NarrativeBet).filter(NarrativeBet.belief_id.in_(_ids_into(session, b.id)),
                                               NarrativeBet.opened_at >= now - days * 86400, NarrativeBet.status != "VOID")
            .order_by(NarrativeBet.status != "OPEN", NarrativeBet.closes_at).all())
    return [view(session, nb, user_id, now) for nb in rows]


def cancelled(session, belief_id, days=21, now=None):
    """How many bets on this narrative were cancelled with stakes returned (shown as one line, not listed)."""
    from engine.beliefs import _resolve, _ids_into
    now = now or time.time()
    b = _resolve(session, belief_id)
    if not b:
        return 0
    return (session.query(NarrativeBet).filter(NarrativeBet.belief_id.in_(_ids_into(session, b.id)),
                                               NarrativeBet.opened_at >= now - days * 86400, NarrativeBet.status == "VOID").count())


def open_for(session, belief_ids, now=None):
    """{belief id: [open bets]} for the board cards (no user data)."""
    now = now or time.time()
    out = {}
    if not belief_ids:
        return out
    for nb in session.query(NarrativeBet).filter(NarrativeBet.belief_id.in_(list(belief_ids)), NarrativeBet.status == "OPEN").all():
        out.setdefault(nb.belief_id, []).append(view(session, nb, None, now))
    return out
