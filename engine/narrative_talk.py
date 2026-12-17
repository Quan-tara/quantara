"""
Gossip about the gossip (17 Dec 2026) — the players' side of a narrative.

A narrative is a belief people pass on. On its page players talk about it, in one thread (the card's question opens it):

  💬 a comment
  👀 "I've seen this"  — optionally where (a brand or a place). Naming a brand the narrative has NOT hit in the last 14 days
                         is a call: it turns RIGHT when a news story carrying this narrative names that brand within
                         CALL_DAYS (the same matching the narrative bets settle on), else MISSED.
  🤔 "I don't buy it"

The crowd line on the card says what the players believe: how they bet on the narrative's open bet, and how many say they
have seen it / don't buy it. Every player has a calling record — narrative bets held to the result and "seen" calls, how
many were right — and players can follow each other; the board shows the latest calls of the people you follow.

Comments, calls and follows are never an input to the index, the narratives or a bet's settlement. Stories are the
evidence inside a narrative: since 17 Dec 2026 nobody opens a new bet on a single story (held story bets can still be
sold, and settle as before).
"""
import re
import time

from sqlalchemy import BigInteger, Column, Float, Integer, String, Text

from db.database import Base

KINDS = ("SEEN", "NOPE")
CALL_DAYS = 14
TALK_DAYS = 14             # the crowd line counts what players said in this many days
MIN_BET_PLAYERS = 2        # the bets part of the crowd line shows from this many players
DAY = 86400


class NarrativeCall(Base):
    """A player's "I've seen this at <brand>" before the news put that brand into the narrative."""
    __tablename__ = "narrative_calls"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    user_id     = Column(BigInteger, nullable=False, index=True)
    belief_id   = Column(Integer, nullable=False, index=True)
    brand       = Column(String(80), nullable=False)          # normalised key
    shown       = Column(String(80), nullable=True)           # as written
    comment_id  = Column(Integer, nullable=True)
    ts          = Column(Float, nullable=False, index=True)
    status      = Column(String(8), nullable=False, default="OPEN")   # OPEN | RIGHT | MISSED
    story_sid   = Column(String(16), nullable=True)
    story_title = Column(Text, nullable=True)
    resolved_at = Column(Float, nullable=True)


class PlayerFollow(Base):
    __tablename__ = "player_follows"

    id       = Column(Integer, primary_key=True, autoincrement=True)
    follower = Column(BigInteger, nullable=False, index=True)
    followee = Column(BigInteger, nullable=False, index=True)
    ts       = Column(Float, nullable=False)


def tables(session):
    for t in (NarrativeCall.__table__, PlayerFollow.__table__):
        t.create(bind=session.get_bind(), checkfirst=True)


def sid_of(belief_id):
    """The thread id of a narrative in the comment tables (stories use their own sid)."""
    return f"b{int(belief_id)}"


def belief_of_sid(sid):
    m = re.fullmatch(r"b(\d+)", sid or "")
    return int(m.group(1)) if m else None


def _key(name):
    return re.sub(r"\s+", " ", (name or "").lower().replace("’", "'")).strip()


def _brands(session, ids, since=None, until=None):
    from engine.beliefs import BeliefLink
    q = session.query(BeliefLink.brand, BeliefLink.ts, BeliefLink.sid, BeliefLink.title).filter(BeliefLink.belief_id.in_(ids))
    if since is not None:
        q = q.filter(BeliefLink.ts >= since)
    if until is not None:
        q = q.filter(BeliefLink.ts <= until)
    return [r for r in q.all() if r.brand]


def known_brands(session):
    """Brands a "seen" report can name: the US food & drink brands we follow plus every brand a narrative has hit."""
    out = set()
    try:
        from engine.spots import us_brands
        out |= set(us_brands())
    except Exception:
        pass
    try:
        from engine.beliefs import BeliefLink
        out |= {_key(b) for (b,) in session.query(BeliefLink.brand).filter(BeliefLink.brand.isnot(None)).distinct().all()}
    except Exception:
        session.rollback()
    return {b for b in out if len(b) >= 3}


def brand_in(text, brands):
    """The longest known brand named in a free text ("the Kroger on 5th street" → "kroger"), or None."""
    t = " " + re.sub(r"[^a-z0-9&'\- ]+", " ", _key(text)) + " "
    hits = [b for b in brands if f" {b} " in t or f" {b}s " in t or f" {b}'s " in t]
    return max(hits, key=len) if hits else None


def on_post(session, comment, belief_id, now=None):
    """After a narrative comment is saved: a "seen" report naming a brand the narrative has not hit lately is a call."""
    now = now or time.time()
    if comment.kind != "SEEN" or not (comment.place or "").strip():
        return None
    from engine.beliefs import _ids_into, _resolve
    b = _resolve(session, belief_id)
    if not b:
        return None
    brand = brand_in(comment.place, known_brands(session))
    if not brand:
        return None
    ids = _ids_into(session, b.id)
    if any(_key(r.brand) == brand for r in _brands(session, ids, since=now - CALL_DAYS * DAY)):
        return None                                   # the news already has it: a report, not a call
    tables(session)
    if session.query(NarrativeCall).filter(NarrativeCall.user_id == comment.user_id, NarrativeCall.belief_id == b.id,
                                           NarrativeCall.brand == brand, NarrativeCall.status == "OPEN").first():
        return None
    c = NarrativeCall(user_id=comment.user_id, belief_id=b.id, brand=brand, shown=(comment.place or "")[:80],
                      comment_id=comment.id, ts=now, status="OPEN")
    session.add(c)
    return c


def resolve(session, now=None):
    """Open calls: RIGHT when a story carrying the narrative names the brand after the call, MISSED after CALL_DAYS."""
    from engine.beliefs import _ids_into
    now = now or time.time()
    tables(session)
    done = 0
    for c in session.query(NarrativeCall).filter(NarrativeCall.status == "OPEN").all():
        hit = next((r for r in sorted(_brands(session, _ids_into(session, c.belief_id), since=c.ts,
                                              until=c.ts + CALL_DAYS * DAY), key=lambda r: r.ts)
                    if _key(r.brand) == c.brand), None)
        if hit:
            c.status, c.story_sid, c.story_title, c.resolved_at = "RIGHT", hit.sid, (hit.title or "")[:300], hit.ts
            done += 1
        elif now > c.ts + CALL_DAYS * DAY:
            c.status, c.resolved_at = "MISSED", now
            done += 1
    session.commit()
    return done


# ───────────────────────────── what the crowd believes ─────────────────────────────
def crowd(session, belief_id, now=None):
    """{seen, nope, bet_yes, bet_players, line} for one narrative; line None when players said nothing."""
    from db.models import StoryComment, StoryPosition
    from engine.beliefs import _ids_into, _resolve
    from engine.narrative_bets import NarrativeBet, RETIRED_KINDS
    now = now or time.time()
    b = _resolve(session, belief_id)
    if not b:
        return {"seen": 0, "nope": 0, "bet_yes": None, "bet_players": 0, "line": None}
    ids = _ids_into(session, b.id)
    rows = (session.query(StoryComment.user_id, StoryComment.kind, StoryComment.ts)
            .filter(StoryComment.sid.in_([sid_of(i) for i in ids]), StoryComment.kind.in_(KINDS),
                    StoryComment.deleted.is_(False), StoryComment.ts >= now - TALK_DAYS * DAY).all())
    last = {}
    for uid, kind, ts in sorted(rows, key=lambda r: r.ts):          # each player's latest word counts once
        last[uid] = kind
    seen = sum(1 for k in last.values() if k == "SEEN")
    nope = sum(1 for k in last.values() if k == "NOPE")
    bets = [x for (x,) in session.query(NarrativeBet.id).filter(NarrativeBet.belief_id.in_(ids), NarrativeBet.status == "OPEN",
                                                                  NarrativeBet.kind.notin_(RETIRED_KINDS)).all()]
    yes_u, all_u, players = 0.0, 0.0, set()
    if bets:
        for uid, side, u in (session.query(StoryPosition.user_id, StoryPosition.side, StoryPosition.units)
                             .filter(StoryPosition.sid.in_(bets), StoryPosition.status == "OPEN", StoryPosition.units > 0).all()):
            players.add(uid)
            all_u += u
            yes_u += u if side == "GROW" else 0.0
    bet_yes = round(100 * yes_u / all_u) if all_u and len(players) >= MIN_BET_PLAYERS else None
    parts = []
    if bet_yes is not None:
        parts.append(f"{bet_yes}% of {len(players)} players bet it hits more brands")
    if seen:
        parts.append(f"{seen} say{'s' if seen == 1 else ''} they've seen it")
    if nope:
        parts.append(f"{nope} {'doesn' if nope == 1 else 'don'}'t buy it")
    return {"seen": seen, "nope": nope, "bet_yes": bet_yes, "bet_players": len(players),
            "line": " · ".join(parts) or None}


# ───────────────────────────── who calls it right ─────────────────────────────
def record(session, user_id):
    """A player's calling record: narrative bets held to the result, and "seen" calls."""
    from db.models import StoryPosition
    from engine.narrative_bets import NarrativeBet
    tables(session)
    held = (session.query(StoryPosition.sid, StoryPosition.payout).join(NarrativeBet, NarrativeBet.id == StoryPosition.sid)
            .filter(StoryPosition.user_id == user_id, StoryPosition.status == "SETTLED", StoryPosition.units > 0).all())
    by_bet = {}
    for sid, pay in held:
        by_bet[sid] = by_bet.get(sid, False) or (pay or 0) > 0
    calls = session.query(NarrativeCall).filter(NarrativeCall.user_id == user_id).all()
    c_right = sum(1 for c in calls if c.status == "RIGHT")
    c_done = sum(1 for c in calls if c.status in ("RIGHT", "MISSED"))
    b_right, b_done = sum(1 for v in by_bet.values() if v), len(by_bet)
    right, total = b_right + c_right, b_done + c_done
    return {"bets_right": b_right, "bets": b_done, "calls_right": c_right, "calls": c_done,
            "calls_open": sum(1 for c in calls if c.status == "OPEN"),
            "right": right, "total": total, "rate": round(right / total, 2) if total else None,
            "line": f"called {right} of {total} right" if total else "no calls settled yet"}


def follow(session, follower, followee, on=True, now=None):
    tables(session)
    if follower == followee:
        raise ValueError("You can't follow yourself")
    row = session.query(PlayerFollow).filter(PlayerFollow.follower == follower, PlayerFollow.followee == followee).first()
    if on and not row:
        session.add(PlayerFollow(follower=follower, followee=followee, ts=now or time.time()))
    elif not on and row:
        session.delete(row)
    session.commit()
    return on


def following(session, user_id):
    tables(session)
    return [f for (f,) in session.query(PlayerFollow.followee).filter(PlayerFollow.follower == user_id).all()]


def _headlines(session, ids):
    """{belief id: what people see as its title} — merged narratives show the one they joined."""
    from engine.beliefs import _resolve
    cur = {i: _resolve(session, i) for i in ids}
    try:
        from engine.narrative_voice import for_ids
        v = for_ids(session, [b.id for b in cur.values() if b])
    except Exception:
        session.rollback()
        v = {}
    return {i: ((v.get(b.id) or {}).get("headline") or b.name) if b else None for i, b in cur.items()}


def activity(session, user_ids, now=None, days=14, limit=20):
    """The latest words and calls of these players on narratives: [{user_id, ts, what, kind, belief_id, title, body…}]."""
    from db.models import StoryComment, StoryPosition
    from engine.narrative_bets import NarrativeBet
    now = now or time.time()
    if not user_ids:
        return []
    tables(session)
    items = []
    for c in (session.query(StoryComment).filter(StoryComment.user_id.in_(user_ids), StoryComment.sid.like("b%"),
                                                  StoryComment.deleted.is_(False), StoryComment.ts >= now - days * DAY,
                                                  StoryComment.reports < 3)
              .order_by(StoryComment.ts.desc()).limit(limit).all()):
        bid = belief_of_sid(c.sid)
        if bid is None:
            continue
        items.append({"user_id": c.user_id, "ts": c.ts, "what": {"SEEN": "has seen it", "NOPE": "doesn't buy it"}.get(c.kind, "said"),
                      "kind": c.kind or "TALK", "belief_id": bid, "body": c.body[:200], "place": c.place})
    for p, nb in (session.query(StoryPosition, NarrativeBet).join(NarrativeBet, NarrativeBet.id == StoryPosition.sid)
                  .filter(StoryPosition.user_id.in_(user_ids), StoryPosition.units > 0,
                          StoryPosition.opened_at >= now - days * DAY)
                  .order_by(StoryPosition.opened_at.desc()).limit(limit).all()):
        items.append({"user_id": p.user_id, "ts": p.opened_at, "kind": "BET", "belief_id": nb.belief_id,
                      "what": f"bets {'YES' if p.side == 'GROW' else 'NO'}", "body": nb.question,
                      "outcome": nb.outcome, "right": None if nb.outcome is None else (p.side == "GROW") == (nb.outcome == "YES")})
    for c in (session.query(NarrativeCall).filter(NarrativeCall.user_id.in_(user_ids), NarrativeCall.ts >= now - days * DAY)
              .order_by(NarrativeCall.ts.desc()).limit(limit).all()):
        items.append({"user_id": c.user_id, "ts": c.ts + 0.001, "kind": "CALL", "belief_id": c.belief_id,
                      "what": f"called it at {c.shown or c.brand}", "body": c.story_title if c.status == "RIGHT" else None,
                      "status": c.status})
    items.sort(key=lambda x: -x["ts"])
    items = items[:limit]
    heads = _headlines(session, {x["belief_id"] for x in items})
    for x in items:
        x["title"] = heads.get(x["belief_id"])
    return items


def feed(session, viewer_id, now=None, name_of=str):
    """The board's "people you follow" panel."""
    ids = following(session, viewer_id)
    out = activity(session, ids, now)
    for x in out:
        x["name"] = name_of(x["user_id"])
        x["record"] = record(session, x["user_id"])["line"]
    return {"following": len(ids), "items": out}


def player(session, user_id, viewer_id=None, name_of=str, now=None):
    tables(session)
    return {"id": user_id, "name": name_of(user_id), "record": record(session, user_id),
            "followers": session.query(PlayerFollow).filter(PlayerFollow.followee == user_id).count(),
            "following": session.query(PlayerFollow).filter(PlayerFollow.follower == user_id).count(),
            "i_follow": viewer_id is not None and user_id in following(session, viewer_id),
            "me": viewer_id == user_id,
            "activity": activity(session, [user_id], now, days=60, limit=30)}


def run(session=None, now=None):
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        return resolve(session, now)
    finally:
        if own:
            session.close()
