"""
Narratives over time (12 Dec 2026): a frozen life record for every narrative that was on the board, why it left, merges that
keep both histories, and beliefs that come back recognised as their past selves.

  on the board   every run, each narrative on the board (all that qualify, not only the 12 shown) has its life written down:
                 first story, last story, stories, the brands it reached in order, its busiest 3 days.
  leaving        a narrative that no longer qualifies leaves with a reason, and its record is frozen as it was the last time
                 it was on the board (regrouping later cannot rewrite it):
                   merged    it joined a narrative that is the same belief (the AI or the meaning line said so)
                   quiet     no new story for 14 days
                   one brand only one brand's story now — a narrative needs two places
                   gone      its stories went to other narratives, or turned out not to be about US food & drink
                 Quiet and one-brand leave only after OFF_GRACE_H off the board, so a regroup that moves stories for an hour
                 does not count as leaving.
  coming back    a narrative that left quiet and qualifies again is the same belief back: its earlier life stays as a spell,
                 and the count of returns goes up. New stories are matched against dormant narratives too (engine/beliefs:
                 DORMANT_DAYS), so a belief that returns after months finds its old self instead of starting over.
"""
import json
import time

from sqlalchemy import Column, Float, Integer, String, Text

from db.database import Base

OFF_GRACE_H = 6
PAST_DAYS = 60
QUIET_DAYS = 14

WHY = {"merged": "joined a bigger narrative that is the same belief",
       "quiet": "quiet for 14 days — no new story carried it",
       "one_brand": "now only one brand's story — a narrative needs two",
       "gone": "its stories moved to other narratives, or turned out not to be about US food & drink"}


class NarrativeLife(Base):
    __tablename__ = "narrative_lives"

    belief_id   = Column(Integer, primary_key=True)
    status      = Column(String(8), nullable=False)          # on | left
    name        = Column(String(200), nullable=True)         # as people saw it (the headline), else the plain name
    claim       = Column(Text, nullable=True)
    family      = Column(String(24), nullable=True)
    first_on    = Column(Float, nullable=True)               # first time on the board
    spell_on    = Column(Float, nullable=True)               # start of the current (or last) time on the board
    born        = Column(Float, nullable=True)               # first story
    last_story  = Column(Float, nullable=True)
    stories     = Column(Integer, nullable=True)
    brands      = Column(Text, nullable=True)                # JSON [[brand, first seen ts], …] in order
    peak_3d     = Column(Integer, nullable=True)             # most stories in any 3 days
    peak_ts     = Column(Float, nullable=True)
    off_since   = Column(Float, nullable=True)               # off the board since (waiting out OFF_GRACE_H)
    left_ts     = Column(Float, nullable=True)
    why         = Column(String(12), nullable=True)
    merged_into = Column(Integer, nullable=True)
    returns     = Column(Integer, nullable=True)
    back_ts     = Column(Float, nullable=True)
    spells      = Column(Text, nullable=True)                # JSON: earlier times on the board, frozen
    ts          = Column(Float, nullable=True)


def _table(session):
    try:
        NarrativeLife.__table__.create(bind=session.get_bind(), checkfirst=True)
    except Exception:
        session.rollback()


def life_stats(session, bid):
    """From the narrative's stories (and those of narratives merged into it): born, last, stories, brands in order, peak."""
    from engine import beliefs as B
    ids = B._ids_into(session, bid)
    rows = (session.query(B.BeliefLink.sid, B.BeliefLink.ts, B.BeliefLink.brand)
            .filter(B.BeliefLink.belief_id.in_(ids)).order_by(B.BeliefLink.ts).all())
    seen, ts, brands, brandless = set(), [], {}, 0
    for sid, t, br in rows:
        if sid in seen:
            continue
        seen.add(sid)
        ts.append(t)
        if not br:
            brandless += 1
        if br:
            k = B.bkey(br)
            if k and k not in brands:
                brands[k] = (br.replace("’", "'"), t)
    if not ts:
        return None
    peak, peak_ts, j = 0, ts[0], 0
    for i, t in enumerate(ts):
        while ts[j] < t - 3 * 86400:
            j += 1
        if i - j + 1 > peak:
            peak, peak_ts = i - j + 1, t
    return {"born": ts[0], "last_story": ts[-1], "stories": len(ts), "peak_3d": peak, "peak_ts": peak_ts,
            "places": len(brands) + brandless,
            "brands": [[b, t] for b, t in sorted(brands.values(), key=lambda x: x[1])]}


def _why_off(session, bid, now):
    from engine import beliefs as B
    b = session.get(B.Belief, bid)
    if b is None:
        return "gone", None
    if b.merged_into:
        r = B._resolve(session, b.id)
        return "merged", (r.id if r else b.merged_into)
    if b.retired:
        return "gone", None
    if (b.last_ts or 0) < now - QUIET_DAYS * 86400:
        return "quiet", None
    return "one_brand", None


def _spell(r):
    return {"on": r.spell_on, "left": r.left_ts, "why": r.why, "stories": r.stories, "brands": len(json.loads(r.brands or "[]")),
            "peak_3d": r.peak_3d, "born": r.born, "last_story": r.last_story}


def run(session=None, now=None):
    """Write down every narrative on the board; freeze and explain those that left; count returns. → {"on", "left", "back"}."""
    from engine import beliefs as B
    own = session is None
    if own:
        from db.database import SessionLocal
        session = SessionLocal()
    try:
        now = now or time.time()
        _table(session)
        board = B.board_live(session, now, max_n=10 ** 6)["narratives"]
        on = {n["id"]: n for n in board}
        rows = {r.belief_id: r for r in session.query(NarrativeLife).all()}
        if not rows:
            _backfill(session, on, now)
            rows = {r.belief_id: r for r in session.query(NarrativeLife).all()}
        left = back = 0
        for bid, n in on.items():
            r = rows.get(bid)
            st = life_stats(session, bid)
            if st is None:
                continue
            if r is None:
                r = NarrativeLife(belief_id=bid, status="on", first_on=now, spell_on=now, returns=0, spells="[]")
                session.add(r)
            elif r.status == "left":
                if r.why == "quiet":
                    r.returns = (r.returns or 0) + 1
                    r.back_ts = now
                    back += 1
                r.status, r.spell_on, r.left_ts, r.why, r.merged_into = "on", now, None, None, None
            r.off_since = None
            r.name = (n.get("headline") or n.get("name") or "")[:200]
            r.claim, r.family = n.get("claim"), (n.get("family_label") or "")[:24]
            r.born, r.last_story, r.stories = st["born"], st["last_story"], st["stories"]
            r.peak_3d, r.peak_ts, r.brands = st["peak_3d"], st["peak_ts"], json.dumps(st["brands"][:40])
            r.ts = now
        for bid, r in rows.items():
            if r.status != "on" or bid in on:
                continue
            why, into = _why_off(session, bid, now)
            if why in ("quiet", "one_brand"):
                r.off_since = r.off_since or now
                if now - r.off_since < OFF_GRACE_H * 3600:
                    continue
            r.status, r.left_ts, r.why, r.merged_into, r.off_since = "left", now, why, into, None
            sp = json.loads(r.spells or "[]")
            sp.append(_spell(r))
            r.spells = json.dumps(sp[-12:])
            left += 1
        session.commit()
        if left or back:
            print(f"📚 narratives: {left} left the board (life kept), {back} came back")
        return {"on": len(on), "left": left, "back": back}
    finally:
        if own:
            session.close()


def _backfill(session, on, now):
    """First run: narratives that already left before records were kept (went quiet, or were merged) and that had at least
    two places — so they were narratives on the board — are written down from their stories, with why they are gone."""
    from engine import beliefs as B
    n = 0
    for b in session.query(B.Belief).filter(B.Belief.retired.is_(None), B.Belief.last_ts >= now - PAST_DAYS * 86400).all():
        if b.id in on:
            continue
        why, into = _why_off(session, b.id, now)
        if why not in ("quiet", "merged"):
            continue
        st = life_stats(session, b.id)
        if not st or st["places"] < 2:
            continue
        r = NarrativeLife(belief_id=b.id, status="left", name=(b.name or "")[:200], claim=b.claim, family=None,
                          first_on=None, spell_on=None, born=st["born"], last_story=st["last_story"], stories=st["stories"],
                          brands=json.dumps(st["brands"][:40]), peak_3d=st["peak_3d"], peak_ts=st["peak_ts"],
                          left_ts=(b.last_ts + QUIET_DAYS * 86400) if why == "quiet" else now, why=why, merged_into=into,
                          returns=0, spells="[]", ts=now)
        r.spells = json.dumps([_spell(r)])
        session.add(r)
        n += 1
    if n:
        session.flush()
        print(f"📚 narratives: {n} that left before lives were kept written down from their stories")


def _plain(r):
    br = [b for b, _t in json.loads(r.brands or "[]")]
    days = max(1, round(((r.last_story or 0) - (r.born or 0)) / 86400) + 1) if r.born else None
    return {"id": r.belief_id, "name": r.name, "claim": r.claim, "family_label": r.family, "status": r.status,
            "born": r.born, "last_story": r.last_story, "days": days, "stories": r.stories, "brands": br[:8],
            "brand_count": len(br), "peak_3d": r.peak_3d, "left_ts": r.left_ts, "why": r.why, "why_text": WHY.get(r.why),
            "merged_into": r.merged_into, "returns": r.returns or 0, "back_ts": r.back_ts,
            "spells": json.loads(r.spells or "[]")}


def past(session, now=None, days=PAST_DAYS, limit=30):
    """Narratives that left the board in the last `days`, newest first, each with its frozen life and why it left."""
    from engine import beliefs as B
    now = now or time.time()
    _table(session)
    rows = (session.query(NarrativeLife).filter(NarrativeLife.status == "left", NarrativeLife.left_ts >= now - days * 86400)
            .order_by(NarrativeLife.left_ts.desc()).limit(limit).all())
    out = []
    for r in rows:
        x = _plain(r)
        if r.merged_into:
            t = session.get(NarrativeLife, r.merged_into)
            b = B._resolve(session, r.merged_into)
            x["merged_into_name"] = (t.name if t and t.name else (b.name if b else None))
            x["merged_into"] = b.id if b else r.merged_into
        out.append(x)
    return out


def for_belief(session, bid, asked=None):
    """The narrative page: its own life record, the narratives that joined it (their lives kept), and — when the page was
    opened from a narrative that joined this one — where the visitor came from."""
    from engine import beliefs as B
    _table(session)
    r = session.get(NarrativeLife, bid)
    ids = [i for i in B._ids_into(session, bid) if i != bid]
    joined = [_plain(x) for x in session.query(NarrativeLife).filter(NarrativeLife.belief_id.in_(ids or [-1])).all()]
    out = {"life": _plain(r) if r else None, "joined": sorted(joined, key=lambda j: -(j["left_ts"] or 0))}
    if asked and asked != bid:
        c = session.get(NarrativeLife, asked)
        b = session.get(B.Belief, asked)
        out["came_from"] = {"id": asked, "name": (c.name if c and c.name else (b.name if b else None)),
                            "left_ts": c.left_ts if c else None}
    return out
