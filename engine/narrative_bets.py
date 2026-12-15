"""
Bets on narratives (framework step 2, 6 Dec 2026) — the game moves from single stories to the beliefs they carry.

One question per narrative (6 Dec 2026), a YES/NO market traded with the same credits, positions and trade history as
the story bets (engine/story_market: the bet id is the market's sid, side GROW = YES, FADE = NO, 100 per winning unit):

  newbrands "Will the same complaint — <narrative> — hit N more brands within 3 days?" (14 Dec 2026)

14 Dec 2026: "another brand within 3 days?" (newbrand) came true 7 times out of 7 — a question whose answer is always yes is
not a bet. The line N is now set from the narrative's own pace (new brands per 3 days, in each of its last four 3-day
windows), as the smallest N whose chance is at most LINE_MAX, so each question is a real call either way. Old newbrand
bets run to their close; new ones are newbrands, with their own price history.

The earlier kinds (next: a named brand, spread: more stories, cross: a new community) are no longer opened; their open
bets were refunded once (RETIRED_KINDS), and their settled ones still show in players' histories.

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
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

DAYS = 7
RETIRED_KINDS = ("spread", "cross", "next")   # 6 Dec 2026: no longer opened; open ones are refunded once
KIND_DAYS = {"newbrand": 3, "newbrands": 3}
LINE_MAX = 0.55               # the line N: the smallest number of new brands whose chance is at most this
LINE_TOP = 12                 # the highest line asked
MAX_OPEN = 36                 # all narrative bets open at once
MIN_STORIES = 4               # a narrative needs this many stories in 14 days to get bets
MIN_HISTORY = 20
GRACE = 2 * 86400            # the second model down at the close: wait this long, then the first model's matching stands
DEFAULT_YES = 0.35              # "another brand within a week" before any bet has settled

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
    if kind == "newbrands":
        many = "another brand" if (base or 1) <= 1 else f"{base} more brands"
        return f"Will the same complaint — “{name}” — hit {many} within {_days((span_s or 3 * 86400) / 86400)}?"
    return QUESTION[kind].format(name=name, brand=brand or "", base=base if base is not None else 0,
                                 days=_days((span_s or KIND_DAYS.get(kind, DAYS) * 86400) / 86400))


class NarrativeBet(Base):
    __tablename__ = "narrative_bets"

    id          = Column(String(16), primary_key=True)        # also the market sid (story_market tables)
    belief_id   = Column(Integer, nullable=False, index=True)
    kind        = Column(String(10), nullable=False)          # newbrands (since 14 Dec) | newbrand | next | spread | cross
    brand       = Column(String(80), nullable=True)           # next: the brand
    question    = Column(String(240), nullable=False)
    opened_at   = Column(Float, nullable=False)
    closes_at   = Column(Float, nullable=False, index=True)
    status      = Column(String(10), nullable=False, default="OPEN")   # OPEN | SETTLED | VOID
    outcome     = Column(String(3), nullable=True)            # YES | NO
    chance      = Column(Float, nullable=False)               # model chance of YES (0–1) at opening, kept current
    chance_open = Column(Float, nullable=True)                # the chance at opening, never changed (engine/predict_test)
    base        = Column(Integer, nullable=True)              # newbrands: the line N · spread: stories in the 7 days before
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


# ───────────────────────────── prices ─────────────────────────────
def _history(session, kind):
    rows = session.query(NarrativeBet.outcome).filter(NarrativeBet.kind == kind, NarrativeBet.status == "SETTLED").all()
    if len(rows) < MIN_HISTORY:
        return None
    return sum(1 for (o,) in rows if o == "YES") / len(rows)


def model_chance(session, kind, summary, days=None):
    """Chance of YES ("another brand within the days left") from the narrative's recent pace of new brands and its
    growth (reliable only for narratives old enough, engine/beliefs.epidemic), blended 50/50 with the history of settled
    bets of the same kind."""
    days = KIND_DAYS.get(kind, DAYS) if days is None else max(0.0, days)
    growth = (summary.get("epidemic") or {}).get("growth_per_day") or 0.0
    g = max(-0.5, min(0.5, growth))
    trend = max(0.3, min(3.0, (1 + g) ** (3.5 + days / 2)))     # from the middle of last week to the middle of what is left
    # brands hit for the first time in the last 14 days → expected new brands in the days left
    m = 1 - math.exp(-max(0.1 / 7, (summary.get("new_brands_14d") or 0) / 14) * days * min(trend, 2.0))
    h = _history(session, kind)
    p = 0.5 * m + 0.5 * (h if h is not None else DEFAULT_YES) * (days / DAYS)
    # (the default is per week: a 3-day bet starts from 3/7 of it until its own history exists)
    return max(0.03, min(0.9, p)), h is None

def _poisson_ge(lam, k):
    """P(X ≥ k) for X ~ Poisson(lam)."""
    if k <= 0:
        return 1.0
    term, cdf = math.exp(-lam), 0.0
    for i in range(k):
        cdf += term
        term *= lam / (i + 1)
    return max(0.0, 1.0 - cdf)


def pace(summary, days=3):
    """Expected new brands in `days` from the narrative's last four 3-day windows (mean), with its growth (capped)."""
    w = summary.get("new_brand_windows") or [0, 0, 0, 0]
    growth = max(-0.5, min(0.5, (summary.get("epidemic") or {}).get("growth_per_day") or 0.0))
    trend = max(0.5, min(1.5, (1 + growth) ** 3))
    return max(0.05, sum(w) / len(w)) * trend * days / 3


def line_and_chance(session, summary, days=3):
    """The line N (smallest number of new brands with a chance ≤ LINE_MAX) and its chance, blended 50/50 with how often
    settled newbrands bets came true once MIN_HISTORY of them exist."""
    lam = pace(summary, days)
    n = 1
    while n < LINE_TOP and _poisson_ge(lam, n) > LINE_MAX:
        n += 1
    p = _poisson_ge(lam, n)
    h = _history(session, "newbrands")
    if h is not None:
        p = 0.5 * p + 0.5 * h
    return n, max(0.03, min(0.9, p)), h is None


def reprice(session, now=None):
    """Keeps each open bet's model chance current: the days left, what has happened since it opened, and the narrative's
    pace now. Positions are untouched; only the model's reference price moves."""
    now = now or time.time()
    n = 0
    for nb in session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN", NarrativeBet.kind.notin_(RETIRED_KINDS)).all():
        from engine.beliefs import Belief as _B
        own = session.get(_B, nb.belief_id)
        if own is not None and own.merged_into:       # refunded by check()
            continue
        from engine.beliefs import _resolve
        b = _resolve(session, nb.belief_id)
        if b is None or b.retired:
            continue
        x = _summary_plus(session, b, now)
        left = (nb.closes_at - now) / 86400
        if nb.kind == "newbrands":
            got = len((json.loads(nb.evidence or "{}") or {}).get("confirmed") or [])
            ch = max(0.03, min(0.97, _poisson_ge(pace(x, max(0.0, left)), (nb.base or 1) - got)))
        else:
            ch, _ = model_chance(session, nb.kind, x, days=left)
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
    # 14 Dec 2026: new brands in each of the last four 3-day windows (oldest first) — the pace the line N is set from
    x["new_brand_windows"] = [sum(1 for t in first.values() if now - (k + 1) * 3 * 86400 <= t < now - k * 3 * 86400)
                              for k in (3, 2, 1, 0)]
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
        # 6 Dec 2026: one question per narrative — does the same complaint reach another brand? (story counts, communities
        # and named brands are no longer separate bets; they stay on the narrative's page as information)
        # 14 Dec 2026: how MANY more brands, with the line set from its own pace (see the top of this file)
        if any(k in ("newbrand", "newbrands") for k, _ in have):
            continue
        plan = [("newbrands", None)]
        for kind, brand in plan:
            if open_n + made >= MAX_OPEN:
                continue
            line, ch, _early = line_and_chance(session, x)
            q = question(kind, b.name, brand, line)
            session.add(NarrativeBet(id=_id(b.id, kind, brand, now), belief_id=b.id, kind=kind, brand=brand, question=q[:240],
                                     base=line,
                                     opened_at=now, closes_at=now + KIND_DAYS.get(kind, DAYS) * 86400, status="OPEN", chance=round(ch, 4),
                                     chance_open=round(ch, 4),
                                     known=json.dumps(x["all_brands"])))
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
    for nb in session.query(NarrativeBet).filter(NarrativeBet.status == "OPEN").all():
        if nb.kind in RETIRED_KINDS:                    # 6 Dec 2026: one question per narrative
            _settle(session, nb, None, {"why": "narrative bets were simplified to one question — will the same complaint hit "
                                               "another brand — stakes returned"}, now, refund=True)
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
        known = set(json.loads(nb.known or "[]"))
        rejected = json.loads(nb.rejected or "[]")
        seen = {r.get("sid") for r in rejected}
        if nb.kind == "newbrands":
            done += _check_many(session, nb, b, links, known, rejected, seen, judge, now)
            continue
        hit, waiting = None, False
        for l in links:
            brand = _brand_of(l)
            if l.sid in seen or not brand or _norm(brand) in known:
                continue
            ok = _confirm(b, l, brand, judge)
            if ok is None:
                waiting = True                         # second model unavailable: try again next run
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
            _settle(session, nb, "NO", {"why": "no story carrying it named a new brand before the close",
                                        "turned_down": len(rejected)}, now)
            done += 1
    session.commit()                                   # also keeps brands confirmed so far on open bets
    if done:
        print(f"🎯 narrative bets: {done} settled")
    return done


def _check_many(session, nb, b, links, known, rejected, seen, judge, now):
    """newbrands: each new brand is confirmed by the second model (as for newbrand); YES once the line is reached, NO at
    the close. Confirmed brands are kept while the bet is open, so the second model reads each story once."""
    conf = (json.loads(nb.evidence or "{}") or {}).get("confirmed") or []
    have = {_norm(c["brand"]) for c in conf} | {_norm(k) for k in known}
    waiting = False
    for l in links:
        brand = _brand_of(l)
        if len(conf) >= (nb.base or 1):
            break
        if l.sid in seen or not brand or _norm(brand) in have:
            continue
        ok = _confirm(b, l, brand, judge)
        if ok is None:
            waiting = True
            break
        if ok:
            conf.append({"sid": l.sid, "title": l.title, "brand": brand, "ts": l.ts})
            have.add(_norm(brand))
        else:
            rejected.append({"sid": l.sid, "title": l.title, "brand": brand})
            seen.add(l.sid)
    nb.rejected = json.dumps(rejected[-20:]) if rejected else None
    by = "second model" if judge else "matching only"
    if len(conf) >= (nb.base or 1):
        _settle(session, nb, "YES", {"brands": conf, "line": nb.base, "confirmed_by": by}, now)
        return 1
    if now >= nb.closes_at and (not waiting or now >= nb.closes_at + GRACE):
        _settle(session, nb, "NO", {"why": f"{len(conf)} new brand{'s' if len(conf) != 1 else ''} before the close, "
                                           f"{nb.base} needed", "brands": conf, "line": nb.base,
                                    "turned_down": len(rejected)}, now)
        return 1
    nb.evidence = json.dumps({"confirmed": conf})
    return 0


def void(session, bet_id, why, now=None):
    """A moderator cancels a bet: every position gets its cost back."""
    nb = session.get(NarrativeBet, bet_id)
    if not nb or nb.status != "OPEN":
        raise LookupError("no open bet with that id")
    _settle(session, nb, None, {"why": "voided by a moderator: " + (why or "no reason given")[:200]}, now or time.time(), refund=True)
    session.commit()
    return {"id": nb.id, "status": nb.status}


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
        self.status = "LISTED" if nb.status == "OPEN" and nb.kind not in RETIRED_KINDS else "CLOSED"   # retired: no new trades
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
             "newbrands": (f"Another brand hit within {days}?" if (nb.base or 1) <= 1 else f"{nb.base} more brands within {days}?"),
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
                                               NarrativeBet.opened_at >= now - days * 86400, NarrativeBet.status != "VOID",
                                               ~((NarrativeBet.status == "OPEN") & NarrativeBet.kind.in_(RETIRED_KINDS)))
            .order_by(NarrativeBet.status != "OPEN", NarrativeBet.closes_at).all())
    return [view(session, nb, user_id, now) for nb in rows]


def open_for(session, belief_ids, now=None):
    """{belief id: [open bets]} for the board cards (no user data)."""
    now = now or time.time()
    out = {}
    if not belief_ids:
        return out
    for nb in session.query(NarrativeBet).filter(NarrativeBet.belief_id.in_(list(belief_ids)), NarrativeBet.status == "OPEN",
                                                 NarrativeBet.kind.notin_(RETIRED_KINDS)).all():
        out.setdefault(nb.belief_id, []).append(view(session, nb, None, now))
    return out
